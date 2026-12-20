#!/usr/bin/env python3
"""Unified client sync engine, file locking, atomic state, device ID, and Antigravity LS telemetry."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.quota_core import (  # noqa: E402
    WINDOW_5H_SEC,
    classify_bucket,
    evaluate_policy,
    parse_iso_ts,
    scan_transcripts_incremental,
    utc_iso,
)

PLUGIN_VERSION = "3.0.0"


def resolve_data_dir(argv: list[str] | None = None) -> Path:
    args = argv if argv is not None else sys.argv
    for arg in args[1:]:
        if arg.startswith("--data-dir="):
            val = arg.split("=", 1)[1].strip()
            if val and "${" not in val:
                p = Path(val)
                p.mkdir(parents=True, exist_ok=True)
                return p
    env_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_data and "${" not in env_data:
        p = Path(env_data)
        p.mkdir(parents=True, exist_ok=True)
        return p
    # Also check standard Antigravity plugin_data path when running from installed plugin without PLUGIN_DATA
    if ".gemini" in str(PLUGIN_ROOT.resolve()).lower():
        std_plugin_data = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "family-quota-guard"
        if (std_plugin_data / "client-config.json").is_file() or std_plugin_data.is_dir():
            std_plugin_data.mkdir(parents=True, exist_ok=True)
            return std_plugin_data
    p = PLUGIN_ROOT / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


class FileLock:
    """Cross-process advisory file lock with short timeout so hooks never stall."""

    def __init__(self, lock_path: Path, timeout: float = 2.0) -> None:
        self.lock_path = lock_path
        self.timeout = timeout
        self._fh: Any = None

    def __enter__(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        try:
            if not self.lock_path.exists() or self.lock_path.stat().st_size == 0:
                self.lock_path.write_bytes(b"0")
            self._fh = self.lock_path.open("r+b")
        except OSError:
            self._fh = None
            return self

        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.03)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _config_paths(data_dir: Path) -> list[Path]:
    paths = [data_dir / "client-config.json"]
    if ".gemini" in str(PLUGIN_ROOT.resolve()).lower():
        root_cfg = PLUGIN_ROOT / "data" / "client-config.json"
        if root_cfg.resolve() != paths[0].resolve():
            paths.append(root_cfg)
    return paths


def load_client_config(data_dir: Path) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    for p in _config_paths(data_dir):
        obj = load_json(p, None)
        if isinstance(obj, dict):
            candidates.append(obj)
    if not candidates:
        return {}
    if len(candidates) == 1:
        return candidates[0]
    # Prefer the config that has a non-empty accountToken and newer updatedAt
    def _score(c: dict[str, Any]) -> tuple[int, float, int]:
        has_tok = 1 if str(c.get("accountToken") or "").strip() else 0
        has_adm = 1 if str(c.get("adminToken") or "").strip() else 0
        upd = float(c.get("updatedAtTs") or 0.0)
        return (has_tok, upd, has_adm)

    return max(candidates, key=_score)


def save_client_config(data_dir: Path, cfg: dict[str, Any]) -> None:
    out = dict(cfg)
    out["updatedAtTs"] = time.time()
    for p in _config_paths(data_dir):
        atomic_write_json(p, out)


def get_or_create_device_info(data_dir: Path, cfg: dict[str, Any] | None = None) -> dict[str, str]:
    dev_path = data_dir / "device-id.json"
    info = load_json(dev_path, None)
    hostname = socket.gethostname()
    if not isinstance(info, dict) or not str(info.get("deviceId") or "").strip():
        info = {
            "deviceId": "dev_" + secrets.token_hex(8),
            "hostname": hostname,
            "platform": sys.platform,
            "createdAt": utc_iso(),
        }
        atomic_write_json(dev_path, info)
    elif info.get("hostname") != hostname:
        info["hostname"] = hostname
        atomic_write_json(dev_path, info)

    custom_name = str((cfg or {}).get("deviceName") or "").strip()
    return {
        "deviceId": str(info["deviceId"]),
        "deviceName": custom_name or hostname,
        "hostname": hostname,
        "platform": sys.platform,
    }


def http_req(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    body = None
    req_headers = {"Content-Type": "application/json", "User-Agent": f"FamilyQuotaGuard/{PLUGIN_VERSION}"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            return resp.status, (data if isinstance(data, dict) else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {"error": str(exc)}
        except Exception:
            data = {"error": str(exc)}
        return exc.code, data
    except Exception as exc:
        return 0, {"error": str(exc)}


def get_server_endpoints(cfg: dict[str, Any]) -> list[dict[str, str]]:
    """Build ordered list of unique server endpoints: primary first, then fallbacks."""
    default_acc = str(cfg.get("accountToken") or "").strip()
    default_adm = str(cfg.get("adminToken") or "").strip()
    endpoints: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(url_raw: Any, acc_tok: str = "", adm_tok: str = "") -> None:
        url = str(url_raw or "").strip().rstrip("/")
        if not url or url in seen:
            return
        seen.add(url)
        endpoints.append(
            {
                "serverUrl": url,
                "accountToken": (acc_tok or default_acc).strip(),
                "adminToken": (adm_tok or default_adm).strip(),
            }
        )

    _add(cfg.get("serverUrl"))
    raw_fallbacks = cfg.get("fallbackServers")
    if isinstance(raw_fallbacks, list):
        for item in raw_fallbacks:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                _add(
                    item.get("serverUrl"),
                    str(item.get("accountToken") or ""),
                    str(item.get("adminToken") or ""),
                )
    return endpoints


def _is_failover_response(code: int, resp: dict[str, Any]) -> bool:
    """Return True when the response indicates server/DB outage or quota exhaustion."""
    if code == 0 or code >= 500 or code in (403, 429):
        return True
    err = str(resp.get("error") or "").lower()
    return any(marker in err for marker in ("d1_error", "daily row read", "exceeded", "sqlite_", "unavailable"))


def http_req_failover(
    cfg: dict[str, Any],
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    auth_mode: str = "account",
    admin_override: str = "",
    timeout: float = 5.0,
    data_dir: Path | None = None,
    cooldown_sec: float = 60.0,
) -> tuple[int, dict[str, Any], str]:
    """Send request to primary server and automatically fail over on outage or D1 limits."""
    endpoints = get_server_endpoints(cfg)
    if not endpoints:
        return 0, {"error": "Не настроен serverUrl"}, ""

    cd_path: Path | None = None
    cooldowns: dict[str, float] = {}
    if cooldown_sec > 0:
        eff_dir = data_dir or resolve_data_dir()
        cd_path = eff_dir / "server-cooldowns.json"
        raw_cd = load_json(cd_path, {})
        if isinstance(raw_cd, dict):
            now_cd = time.time()
            cooldowns = {
                str(k): float(v)
                for k, v in raw_cd.items()
                if isinstance(v, (int, float)) and (now_cd - float(v)) < cooldown_sec
            }

    if cooldowns:
        healthy = [ep for ep in endpoints if ep["serverUrl"] not in cooldowns]
        cooling = [ep for ep in endpoints if ep["serverUrl"] in cooldowns]
        ordered_endpoints = healthy + cooling
    else:
        ordered_endpoints = endpoints

    rel_path = path if path.startswith("/") else f"/{path}"
    last_code = 0
    last_resp: dict[str, Any] = {"error": "Сервер недоступен"}
    last_url = ordered_endpoints[0]["serverUrl"]
    cd_dirty = False

    for ep in ordered_endpoints:
        url = ep["serverUrl"]
        headers: dict[str, str] = {}
        if auth_mode == "account":
            tok = ep["accountToken"]
            if not tok:
                continue
            headers["X-Account-Token"] = tok
        elif auth_mode == "admin":
            tok = (admin_override or ep["adminToken"]).strip()
            if tok:
                headers["X-Admin-Token"] = tok

        code, resp = http_req(method, f"{url}{rel_path}", payload, headers=headers, timeout=timeout)
        last_code, last_resp, last_url = code, resp, url
        if not _is_failover_response(code, resp):
            if url in cooldowns:
                cooldowns.pop(url, None)
                cd_dirty = True
            if cd_dirty and cd_path is not None:
                atomic_write_json(cd_path, cooldowns)
            return code, resp, url
        if cooldown_sec > 0:
            cooldowns[url] = time.time()
            cd_dirty = True

    if cd_dirty and cd_path is not None:
        atomic_write_json(cd_path, cooldowns)
    return last_code, last_resp, last_url


def _format_reset_ru(reset_iso: str) -> str:
    if not reset_iso:
        return ""
    try:
        from datetime import datetime, timezone

        target = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        rem_sec = max(0, int((target - datetime.now(timezone.utc)).total_seconds()))
        days, rem = divmod(rem_sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"{days}д {hours}ч"
        if hours > 0:
            return f"{hours}ч {mins}м"
        return f"{max(1, mins)}м"
    except Exception:
        return ""


def _get_endpoint_admin_token(cfg: dict[str, Any], target_url: str) -> str:
    for ep in get_server_endpoints(cfg):
        if ep["serverUrl"] == target_url:
            return ep["adminToken"]
    return ""


def _backup_family_state(
    data_dir: Path,
    cfg: dict[str, Any],
    active_url: str,
    *,
    min_interval_sec: float = 900.0,
    timeout: float = 3.5,
) -> bool:
    """Persist latest snapshot of all family accounts & subscription locally for failover restore."""
    admin_tok = _get_endpoint_admin_token(cfg, active_url)
    if not admin_tok or not active_url:
        return False
    backup_path = data_dir / "family-backup-state.json"
    existing = load_json(backup_path, {})
    now = time.time()
    if (
        isinstance(existing, dict)
        and existing.get("sourceServerUrl") == active_url
        and (now - float(existing.get("savedAtTs") or 0.0)) < min_interval_sec
    ):
        return False

    code, resp = http_req(
        "GET",
        f"{active_url}/api/v1/admin/overview",
        headers={"X-Admin-Token": admin_tok},
        timeout=timeout,
    )
    if code != 200 or not resp.get("ok"):
        return False
    ov = resp.get("overview")
    if not isinstance(ov, dict):
        return False

    sub = ov.get("subscription") or {}
    accounts_out: list[dict[str, Any]] = []
    for acc in ov.get("accounts") or []:
        if not isinstance(acc, dict) or not acc.get("id"):
            continue
        accounts_out.append(
            {
                "id": acc.get("id"),
                "displayName": acc.get("displayName", ""),
                "email": acc.get("email", ""),
                "enabled": bool(acc.get("enabled", True)),
                "enforcementMode": acc.get("enforcementMode", "warn_only"),
                "warnPct1": acc.get("warnPct1", 80),
                "warnPct2": acc.get("warnPct2", 95),
                "blockHeavySubagents": bool(acc.get("blockHeavySubagents", False)),
                "gemini5hPct": acc.get("gemini5hPct", 50),
                "gemini7dPct": acc.get("gemini7dPct", 50),
                "claude5hPct": acc.get("claude5hPct", 50),
                "claude7dPct": acc.get("claude7dPct", 50),
                "bonusGemini5h": acc.get("bonusGemini5h", 0),
                "bonusGemini7d": acc.get("bonusGemini7d", 0),
                "bonusClaude5h": acc.get("bonusClaude5h", 0),
                "bonusClaude7d": acc.get("bonusClaude7d", 0),
                "usageSnapshot": {
                    "gemini5h": ((acc.get("gemini") or {}).get("session5h") or {}).get("personalPct"),
                    "gemini7d": ((acc.get("gemini") or {}).get("weekly7d") or {}).get("personalPct"),
                    "claude5h": ((acc.get("claudeGpt") or {}).get("session5h") or {}).get("personalPct"),
                    "claude7d": ((acc.get("claudeGpt") or {}).get("weekly7d") or {}).get("personalPct"),
                },
            }
        )

    atomic_write_json(
        backup_path,
        {
            "savedAtTs": now,
            "savedAtIso": utc_iso(),
            "sourceServerUrl": active_url,
            "subscription": {
                "plan": sub.get("plan", "ultra_5x"),
                "autoCalibrateOnExhausted": bool(sub.get("autoCalibrateOnExhausted", True)),
                "lastCalibratedAt": sub.get("lastCalibratedAt"),
            },
            "accounts": accounts_out,
        },
    )
    return True


def _restore_family_state(
    data_dir: Path,
    cfg: dict[str, Any],
    target_url: str,
    timeout: float = 4.0,
) -> int:
    """Restore saved settings of all family accounts & subscription onto the failover server."""
    admin_tok = _get_endpoint_admin_token(cfg, target_url)
    if not admin_tok or not target_url:
        return 0
    backup = load_json(data_dir / "family-backup-state.json", {})
    if not isinstance(backup, dict) or not backup.get("accounts"):
        return 0

    headers = {"X-Admin-Token": admin_tok}
    sub = backup.get("subscription")
    if isinstance(sub, dict):
        sub_payload = {
            k: sub[k]
            for k in ("plan", "autoCalibrateOnExhausted")
            if k in sub and sub[k] is not None
        }
        if sub_payload:
            http_req("PATCH", f"{target_url}/api/v1/admin/subscription", sub_payload, headers=headers, timeout=timeout)

    restored = 0
    for acc in backup.get("accounts") or []:
        if not isinstance(acc, dict) or not acc.get("id"):
            continue
        acc_id = str(acc["id"])
        patch_payload = {
            k: acc[k]
            for k in (
                "displayName",
                "email",
                "enabled",
                "enforcementMode",
                "warnPct1",
                "warnPct2",
                "blockHeavySubagents",
                "gemini5hPct",
                "gemini7dPct",
                "claude5hPct",
                "claude7dPct",
                "bonusGemini5h",
                "bonusGemini7d",
                "bonusClaude5h",
                "bonusClaude7d",
            )
            if k in acc and acc[k] is not None
        }
        code, resp = http_req(
            "PATCH",
            f"{target_url}/api/v1/admin/accounts/{acc_id}",
            patch_payload,
            headers=headers,
            timeout=timeout,
        )
        if code == 200 and resp.get("ok"):
            restored += 1
    return restored


def _auto_calibrate_on_failover(
    cfg: dict[str, Any],
    target_url: str,
    ls_snapshot: dict[str, Any],
    timeout: float = 4.0,
) -> bool:
    """Push current LS quota snapshot to a newly activated failover server.

    Supports both v3.0.0 servers (lsSnapshot) and legacy v1.0.0 servers (bucket/remainingPct).
    """
    admin_tok = _get_endpoint_admin_token(cfg, target_url)
    if not admin_tok or not target_url or not ls_snapshot:
        return False

    headers = {"X-Admin-Token": admin_tok}
    code, resp = http_req(
        "POST",
        f"{target_url}/api/v1/admin/calibrate",
        {"lsSnapshot": ls_snapshot},
        headers=headers,
        timeout=timeout,
    )
    if code == 200 and resp.get("ok"):
        sub = ((resp.get("overview") or {}).get("subscription") or resp.get("subscription") or {})
        if sub.get("lastCalibrationResult"):
            return True

    # Fallback for older v1.0.0 Worker that ignores lsSnapshot
    buckets = ls_snapshot.get("buckets") or {}
    ok_any = False
    for b_key in ("gemini", "claudeGpt"):
        b_info = buckets.get(b_key) or {}
        payload: dict[str, Any] = {"bucket": b_key}
        w5 = b_info.get("5h") or b_info
        if w5.get("remainingFraction") is not None:
            payload["remaining5hPct"] = round(float(w5["remainingFraction"]) * 100.0, 1)
            r5 = _format_reset_ru(str(w5.get("resetTime") or ""))
            if r5:
                payload["reset5hText"] = r5
        w7 = b_info.get("7d") or {}
        if w7.get("remainingFraction") is not None:
            payload["remaining7dPct"] = round(float(w7["remainingFraction"]) * 100.0, 1)
            r7 = _format_reset_ru(str(w7.get("resetTime") or ""))
            if r7:
                payload["reset7dText"] = r7
        if len(payload) > 1:
            c2, r2 = http_req(
                "POST",
                f"{target_url}/api/v1/admin/calibrate",
                payload,
                headers=headers,
                timeout=timeout,
            )
            if c2 == 200 and r2.get("ok"):
                ok_any = True
    return ok_any


def _save_ls_endpoint(data_dir: Path, addr: str, tok: str) -> None:
    atomic_write_json(
        data_dir / "ls-endpoint.json",
        {"address": addr, "csrfToken": tok, "updatedAt": time.time()},
    )


def _load_ls_endpoint(data_dir: Path) -> tuple[str, str]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    tok = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if addr and tok:
        _save_ls_endpoint(data_dir, addr, tok)
        return addr, tok
    saved = load_json(data_dir / "ls-endpoint.json", {})
    if isinstance(saved, dict):
        s_addr = str(saved.get("address") or "").strip()
        s_tok = str(saved.get("csrfToken") or "").strip()
        # Expire cached LS endpoint after 12 hours to avoid stale ports
        if s_addr and s_tok and (time.time() - float(saved.get("updatedAt") or 0.0)) < 43200:
            return s_addr, s_tok
    return "", ""


def _find_agy_binary() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidates: list[Path] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / ".local" / "bin" / "agy.exe")
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "agy",
            Path.home() / ".agy" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ])
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def parse_agy_usage_output(raw_stdout: str) -> dict[str, dict[str, dict[str, Any]]] | None:
    """Parse JSON or TSV output from `agy usage --json` or `agy -p '/usage' --output-format json`."""
    if not raw_stdout or not raw_stdout.strip():
        return None
    try:
        obj = json.loads(raw_stdout.strip())
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None

    groups = (
        (obj.get("command") or {}).get("data", {}).get("groups")
        if isinstance(obj.get("command"), dict) and isinstance((obj.get("command") or {}).get("data"), dict)
        else None
    )
    if not isinstance(groups, list) and isinstance(obj.get("data"), dict):
        groups = obj["data"].get("groups")
    if not isinstance(groups, list):
        groups = obj.get("groups")

    out: dict[str, dict[str, dict[str, Any]]] = {}
    if isinstance(groups, list):
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "").lower()
            bkey = "claudeGpt" if any(k in gname for k in ("claude", "gpt", "3p", "anthropic", "openai")) else "gemini"
            buckets = grp.get("buckets")
            if not isinstance(buckets, list):
                continue
            for b in buckets:
                if not isinstance(b, dict):
                    continue
                bid = str(b.get("id") or "").lower()
                bwin = str(b.get("window") or "").lower()
                bname = str(b.get("name") or "").lower()
                if "3p" in bid:
                    bkey_row = "claudeGpt"
                elif "gemini" in bid:
                    bkey_row = "gemini"
                else:
                    bkey_row = bkey
                if bwin == "weekly" or "weekly" in bid or "weekly" in bname:
                    wkey = "7d"
                elif bwin == "5h" or "5h" in bid or "five hour" in bname:
                    wkey = "5h"
                else:
                    continue
                rf = b.get("remaining_fraction")
                rem_frac = max(0.0, min(1.0, float(rf) if rf is not None else 1.0))
                rt = str(b.get("reset_time") or "").strip()
                out.setdefault(bkey_row, {})[wkey] = {
                    "remainingFraction": rem_frac,
                    "resetTime": rt,
                    "source": "agy_cli",
                }
        return out or None

    # TSV fallback on obj["response"]
    resp_text = str(obj.get("response") or "")
    for ln in resp_text.splitlines():
        parts = [p.strip() for p in ln.split("\t")]
        if len(parts) < 4:
            continue
        g_low, w_low, pct_s, rt = parts[0].lower(), parts[1].lower(), parts[2], parts[3]
        bkey_row = "claudeGpt" if any(k in g_low for k in ("claude", "gpt", "3p")) else "gemini"
        wkey = "7d" if "weekly" in w_low else ("5h" if ("five" in w_low or "5h" in w_low) else "")
        if not wkey or not pct_s.endswith("%"):
            continue
        try:
            rem_frac = max(0.0, min(1.0, float(pct_s[:-1].strip()) / 100.0))
        except ValueError:
            continue
        out.setdefault(bkey_row, {})[wkey] = {
            "remainingFraction": rem_frac,
            "resetTime": rt,
            "source": "agy_cli",
        }
    return out or None


def _win_hidden_subprocess_kwargs(*, detached: bool = False) -> dict[str, Any]:
    if os.name != "nt":
        return {"start_new_session": True} if detached else {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    flags = 0x08000000  # CREATE_NO_WINDOW
    if detached:
        flags |= 0x00000200  # CREATE_NEW_PROCESS_GROUP
    return {"creationflags": flags, "startupinfo": si}


def _probe_agy_cli_usage(data_dir: Path, timeout: float = 9.0) -> dict[str, dict[str, dict[str, Any]]] | None:
    agy_bin = _find_agy_binary()
    if not agy_bin:
        return None
    env = dict(os.environ)
    env["FQG_INTERNAL_PROBE"] = "1"
    win_kw = _win_hidden_subprocess_kwargs(detached=False)

    try:
        st = Path(agy_bin).stat()
        bin_sig = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        bin_sig = ""

    caps_path = data_dir / "agy-cli-caps.json"
    caps = load_json(caps_path, {})
    try_usage_sub = True
    if isinstance(caps, dict) and caps.get("sig") == bin_sig and caps.get("usageSubcmd") is False:
        try_usage_sub = False

    if try_usage_sub:
        try:
            p1 = subprocess.run(
                [agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout,
                **win_kw,
            )
            if p1.returncode == 0:
                parsed = parse_agy_usage_output(p1.stdout)
                if parsed:
                    atomic_write_json(caps_path, {"sig": bin_sig, "usageSubcmd": True})
                    return parsed
        except Exception:
            pass
        atomic_write_json(caps_path, {"sig": bin_sig, "usageSubcmd": False})

    try:
        p2 = subprocess.run(
            [agy_bin, "-p", "/usage", "--output-format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            **win_kw,
        )
        if p2.returncode == 0:
            return parse_agy_usage_output(p2.stdout)
    except Exception:
        pass
    return None


def spawn_background_ls_sync(data_dir: Path, cooldown_sec: float = 45.0) -> bool:
    bg_path = data_dir / "bg-ls-sync.json"
    bg = load_json(bg_path, {})
    now = time.time()
    if isinstance(bg, dict) and (now - float(bg.get("lastTs") or 0.0)) < cooldown_sec:
        return False
    script_path = PLUGIN_ROOT / "scripts" / "sync_ls_quota.py"
    if not script_path.is_file():
        return False
    atomic_write_json(bg_path, {"lastTs": now})
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        **_win_hidden_subprocess_kwargs(detached=True),
    }
    py_exe = sys.executable
    if os.name == "nt":
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if pyw.is_file():
            py_exe = str(pyw)
    try:
        subprocess.Popen([py_exe, str(script_path), f"--data-dir={data_dir}"], **kwargs)
        return True
    except Exception:
        return False


def _is_window_usable(w_info: Any, now: float) -> bool:
    if not isinstance(w_info, dict):
        return False
    rt = str(w_info.get("resetTime") or "").strip()
    if not rt or rt.startswith("1970-"):
        return True
    ts = parse_iso_ts(rt)
    return ts <= 0.0 or ts > now


def _snapshot_has_expired_window(snap: Any, now: float) -> bool:
    if not isinstance(snap, dict) or not isinstance(snap.get("buckets"), dict):
        return False
    for b_info in snap["buckets"].values():
        if not isinstance(b_info, dict):
            continue
        for k in ("5h", "7d"):
            w = b_info.get(k)
            if isinstance(w, dict):
                rt = str(w.get("resetTime") or "").strip()
                if rt and not rt.startswith("1970-"):
                    ts = parse_iso_ts(rt)
                    if 0.0 < ts <= now:
                        return True
        rt_top = str(b_info.get("resetTime") or "").strip()
        if rt_top and not rt_top.startswith("1970-"):
            ts_top = parse_iso_ts(rt_top)
            if 0.0 < ts_top <= now:
                return True
    return False


def probe_antigravity_ls(
    data_dir: Path,
    force: bool = False,
    max_age_sec: float = 25.0,
    include_weekly: str = "cached",
    allow_cli_without_ls: bool = False,
) -> dict[str, Any] | None:
    """Query local Antigravity Language Server & official agy CLI for live 5h + 7d Google quota."""
    if os.environ.get("FQG_INTERNAL_PROBE") == "1" or os.environ.get("FQG_DISABLE_LS") == "1":
        return None

    now = time.time()
    snap_path = data_dir / "ls-snapshot.json"
    weekly_cache_path = data_dir / "ls-weekly-cache.json"
    cached = load_json(snap_path, None)
    cached_valid = isinstance(cached, dict) and isinstance(cached.get("buckets"), dict)
    expired = _snapshot_has_expired_window(cached, now) if cached_valid else False
    captured_ts = float(cached.get("capturedTs") or 0.0) if cached_valid else 0.0

    wcache = load_json(weekly_cache_path, None)
    wcache_valid = isinstance(wcache, dict) and isinstance(wcache.get("buckets"), dict)
    weekly_ts = max(
        float(cached.get("weeklyCapturedTs") or 0.0) if cached_valid else 0.0,
        float(wcache.get("weeklyCapturedTs") or 0.0) if wcache_valid else 0.0,
    )
    missing_7d = (
        (
            not cached_valid
            or not isinstance(cached["buckets"].get("gemini"), dict)
            or "7d" not in cached["buckets"].get("gemini", {})
            or not isinstance(cached["buckets"].get("claudeGpt"), dict)
            or "7d" not in cached["buckets"].get("claudeGpt", {})
        )
        and (
            not wcache_valid
            or (now - float(wcache.get("weeklyCapturedTs") or 0.0)) >= 1800.0
            or not isinstance(wcache["buckets"].get("gemini"), dict)
            or "7d" not in wcache["buckets"].get("gemini", {})
        )
    )

    addr, tok = _load_ls_endpoint(data_dir)
    cli_disabled = os.environ.get("FQG_DISABLE_WEEKLY_CLI") == "1" or tok == "mock-csrf"

    if not force and not expired and cached_valid and (now - captured_ts) < max_age_sec:
        if not cli_disabled and include_weekly == "sync" and ((now - weekly_ts) >= max_age_sec or missing_7d):
            pass
        else:
            if not cli_disabled:
                if include_weekly == "background" and ((now - captured_ts) >= 45.0 or (now - weekly_ts) >= 90.0 or missing_7d):
                    spawn_background_ls_sync(data_dir, cooldown_sec=25.0)
                elif include_weekly == "cached" and ((now - captured_ts) >= 60.0 or (now - weekly_ts) >= 120.0 or missing_7d):
                    spawn_background_ls_sync(data_dir, cooldown_sec=25.0)
            return cached

    email = str(cached.get("googleEmail") or "").strip() if cached_valid else ""
    tier_id = str(cached.get("userTierId") or "").strip() if cached_valid else ""
    tier_name = str(cached.get("userTierName") or "").strip() if cached_valid else ""
    buckets: dict[str, dict[str, Any]] = {}

    if cached_valid and (now - float(cached.get("capturedTs") or 0.0)) < 1800.0:
        for bkey in ("gemini", "claudeGpt"):
            cb = cached["buckets"].get(bkey)
            if isinstance(cb, dict):
                dst: dict[str, Any] = {}
                for wk in ("5h", "7d"):
                    if _is_window_usable(cb.get(wk), now):
                        dst[wk] = dict(cb[wk])
                if dst:
                    buckets[bkey] = dst

    if addr and tok:
        url = f"http://{addr}/exa.language_server_pb.LanguageServerService/GetUserStatus"
        code, data = http_req(
            "POST",
            url,
            {},
            headers={
                "Connect-Protocol-Version": "1",
                "x-codeium-csrf-token": tok,
                "x-antigravity-csrf-token": tok,
            },
            timeout=1.2,
        )
        if code == 200 and isinstance(data, dict) and isinstance(data.get("userStatus"), dict):
            user_status = data["userStatus"]
            email = str(user_status.get("email") or email).strip()
            tier = user_status.get("userTier") if isinstance(user_status.get("userTier"), dict) else {}
            tier_id = str(tier.get("id") or tier_id)
            tier_name = str(tier.get("name") or tier_name)
            configs = (
                user_status.get("cascadeModelConfigData", {}).get("clientModelConfigs")
                if isinstance(user_status.get("cascadeModelConfigData"), dict)
                else []
            )
            if not isinstance(configs, list):
                configs = []

            ls_flat: dict[str, dict[str, Any]] = {}
            for cfg in configs:
                if not isinstance(cfg, dict):
                    continue
                label = str(cfg.get("label") or "")
                q = cfg.get("quotaInfo")
                if not isinstance(q, dict):
                    continue
                reset_time = str(q.get("resetTime") or "").strip()
                if not reset_time:
                    continue
                rem_frac = float(q["remainingFraction"]) if "remainingFraction" in q and q["remainingFraction"] is not None else 0.0
                rem_frac = max(0.0, min(1.0, rem_frac))
                bkey = classify_bucket(label)
                prev = ls_flat.get(bkey)
                if prev is None or rem_frac < prev["remainingFraction"]:
                    ls_flat[bkey] = {
                        "remainingFraction": rem_frac,
                        "resetTime": reset_time,
                        "sampleModel": label,
                    }

            for bkey, info in ls_flat.items():
                rt = info["resetTime"]
                rts = parse_iso_ts(rt)
                if rts > now:
                    wk = "5h" if (rts - now) <= WINDOW_5H_SEC + 300 else "7d"
                    buckets.setdefault(bkey, {})[wk] = {
                        "remainingFraction": info["remainingFraction"],
                        "resetTime": rt,
                        "sampleModel": info.get("sampleModel", ""),
                        "source": "ls_rpc",
                    }

    if wcache_valid and (now - float(wcache.get("weeklyCapturedTs") or 0.0)) < 1800.0:
        for bkey in ("gemini", "claudeGpt"):
            wb = wcache["buckets"].get(bkey)
            if isinstance(wb, dict) and _is_window_usable(wb.get("7d"), now):
                b_dst = buckets.setdefault(bkey, {})
                if "7d" not in b_dst:
                    b_dst["7d"] = dict(wb["7d"])

    need_cli = (not cli_disabled) and include_weekly == "sync" and (force or expired or (now - weekly_ts) >= max_age_sec or missing_7d)
    if need_cli:
        cli_res = _probe_agy_cli_usage(data_dir)
        if cli_res:
            weekly_ts = time.time()
            atomic_write_json(weekly_cache_path, {"weeklyCapturedTs": weekly_ts, "buckets": cli_res})
            for bkey, wins in cli_res.items():
                b_dst = buckets.setdefault(bkey, {})
                for wk, w_info in wins.items():
                    if wk == "5h":
                        cur_5h = b_dst.get("5h")
                        cur_rt = str(cur_5h.get("resetTime") or "") if isinstance(cur_5h, dict) else ""
                        cli_rt = str(w_info.get("resetTime") or "")
                        if cur_rt and not cur_rt.startswith("1970-") and cli_rt.startswith("1970-"):
                            continue
                    b_dst[wk] = dict(w_info)
    elif not cli_disabled:
        if include_weekly == "background" and (expired or (now - captured_ts) >= 45.0 or (now - weekly_ts) >= 90.0 or missing_7d):
            spawn_background_ls_sync(data_dir, cooldown_sec=25.0)
        elif include_weekly == "cached" and (not cached_valid or expired or (now - captured_ts) >= 60.0 or (now - weekly_ts) >= 120.0 or missing_7d):
            spawn_background_ls_sync(data_dir, cooldown_sec=25.0)

    for bkey in list(buckets.keys()):
        b_dst = buckets[bkey]
        primary = b_dst.get("5h") or b_dst.get("7d")
        if isinstance(primary, dict):
            b_dst["remainingFraction"] = primary["remainingFraction"]
            b_dst["resetTime"] = primary.get("resetTime", "")
        else:
            del buckets[bkey]

    if not buckets:
        return None

    snapshot = {
        "capturedAt": utc_iso(),
        "capturedTs": time.time(),
        "weeklyCapturedTs": weekly_ts,
        "googleEmail": email,
        "userTierId": tier_id,
        "userTierName": tier_name,
        "buckets": buckets,
    }
    atomic_write_json(snap_path, snapshot)
    return snapshot


def sync_with_server(
    data_dir: Path,
    model_name: str = "",
    is_subagent_heavy: bool = False,
    force_ls: bool = False,
    include_weekly: str = "cached",
    timeout: float = 3.5,
) -> dict[str, Any]:
    """Scan local transcripts, merge pending events, probe LS, and sync with server."""
    cfg = load_client_config(data_dir)
    endpoints = get_server_endpoints(cfg)
    server_url = endpoints[0]["serverUrl"] if endpoints else ""
    account_token = endpoints[0]["accountToken"] if endpoints else ""
    active_server_url = server_url
    offline_behavior = str(cfg.get("offlineBehavior") or "use_cache")
    dev = get_or_create_device_info(data_dir, cfg)

    scan_path = data_dir / "scan-state.json"
    pending_path = data_dir / "pending-events.json"
    cache_path = data_dir / "state-cache.json"
    lock_path = data_dir / ".sync.lock"

    with FileLock(lock_path, timeout=2.0):
        scan_state = load_json(scan_path, {})
        new_events, next_scan_state = scan_transcripts_incremental(scan_state)
        atomic_write_json(scan_path, next_scan_state)

        pending_raw = load_json(pending_path, [])
        if not isinstance(pending_raw, list):
            pending_raw = []

        # Deduplicate and keep newest events first so fresh usage always syncs immediately
        by_id: dict[str, dict[str, Any]] = {}
        for ev in pending_raw:
            if isinstance(ev, dict) and ev.get("event_id"):
                by_id[str(ev["event_id"])] = ev
        for ev in new_events:
            if isinstance(ev, dict) and ev.get("event_id"):
                by_id[str(ev["event_id"])] = ev

        pending = sorted(by_id.values(), key=lambda e: float(e.get("ts") or 0.0), reverse=True)
        if len(pending) > 2500:
            pending = pending[:2500]
        atomic_write_json(pending_path, pending)

    ls_snapshot = probe_antigravity_ls(data_dir, force=force_ls, include_weekly=include_weekly)

    online = False
    auth_error = False
    server_error = ""
    account_data: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None

    if server_url and account_token:
        # Send up to 2 batches of 400 events per sync cycle
        batches = [pending[:400]] if pending else [[]]
        if len(pending) > 400:
            batches.append(pending[400:800])

        sent_ids: set[str] = set()
        for idx, batch in enumerate(batches):
            payload: dict[str, Any] = {
                "events": batch,
                "modelName": model_name,
                "deviceId": dev["deviceId"],
                "deviceName": dev["deviceName"],
                "hostname": dev["hostname"],
                "platform": dev["platform"],
                "pluginVersion": PLUGIN_VERSION,
                "isSubagentHeavy": is_subagent_heavy,
            }
            if idx == 0 and ls_snapshot:
                payload["lsSnapshot"] = ls_snapshot

            code, resp, used_url = http_req_failover(
                cfg,
                "POST",
                "/api/v1/client/check",
                payload,
                auth_mode="account",
                timeout=timeout,
                data_dir=data_dir,
            )
            if used_url:
                active_server_url = used_url
            if code == 200 and resp.get("ok"):
                online = True
                account_data = resp.get("account")
                decision = resp.get("decision")
                for ev in batch:
                    if ev.get("event_id"):
                        sent_ids.add(str(ev["event_id"]))
            elif code == 401:
                auth_error = True
                server_error = "Недействительный Account Token (HTTP 401)"
                break
            else:
                server_error = str(resp.get("error") or (f"HTTP {code}" if code else "Сервер недоступен"))
                break

        if sent_ids:
            with FileLock(lock_path, timeout=2.0):
                cur_pending = load_json(pending_path, [])
                if isinstance(cur_pending, list):
                    remaining = [e for e in cur_pending if str(e.get("event_id") or "") not in sent_ids]
                    atomic_write_json(pending_path, remaining)

        if online and isinstance(account_data, dict):
            active_state_path = data_dir / "active-server.json"
            prev_state = load_json(active_state_path, {})
            prev_url = str(prev_state.get("serverUrl") or "") if isinstance(prev_state, dict) else ""
            if active_server_url and active_server_url != prev_url:
                restored_users = 0
                auto_cal_ok = False
                if prev_url:
                    restored_users = _restore_family_state(data_dir, cfg, active_server_url, timeout=4.0)
                    cal_snap = probe_antigravity_ls(
                        data_dir,
                        force=True,
                        include_weekly="sync",
                        allow_cli_without_ls=True,
                    ) or ls_snapshot
                    if cal_snap:
                        auto_cal_ok = _auto_calibrate_on_failover(cfg, active_server_url, cal_snap, timeout=4.0)
                atomic_write_json(
                    active_state_path,
                    {
                        "serverUrl": active_server_url,
                        "previousServerUrl": prev_url,
                        "switchedAt": time.time(),
                        "switchedAtIso": utc_iso(),
                        "restoredUsers": restored_users,
                        "autoCalibrated": auto_cal_ok,
                    },
                )
            _backup_family_state(data_dir, cfg, active_server_url, min_interval_sec=900.0, timeout=3.5)
            atomic_write_json(
                cache_path,
                {
                    "cachedAt": time.time(),
                    "cachedAtIso": utc_iso(),
                    "account": account_data,
                },
            )
    else:
        server_error = "Не настроен serverUrl или accountToken"

    if not online and not auth_error:
        cached = load_json(cache_path, {})
        if isinstance(cached, dict) and isinstance(cached.get("account"), dict):
            account_data = cached["account"]

    if decision is None:
        if not server_url or not account_token:
            decision = {"action": "allow"}
        elif auth_error:
            decision = {"action": "allow"}
        elif offline_behavior == "fail_closed":
            decision = {
                "action": "block",
                "reason": "⛔ Family Quota Guard: сервер контроля лимитов недоступен (режим fail_closed).",
            }
        elif offline_behavior == "fail_open":
            decision = {"action": "allow"}
        elif isinstance(account_data, dict):
            decision = evaluate_policy(account_data, model_name, is_subagent_heavy)
        else:
            decision = {"action": "allow"}

    pending_count = len(load_json(pending_path, []) or [])
    return {
        "generatedAt": utc_iso(),
        "online": online,
        "authError": auth_error,
        "configured": bool(server_url and account_token),
        "serverError": server_error,
        "decision": decision,
        "newEventsCount": len(new_events),
        "lsSnapshot": ls_snapshot,
        "lastTaskEstimate": load_json(data_dir / "last-task-estimate.json", None),
        "device": dev,
        "connection": {
            "serverUrl": active_server_url,
            "primaryServerUrl": server_url,
            "fallbackServers": [ep["serverUrl"] for ep in endpoints[1:]],
            "allServers": [ep["serverUrl"] for ep in endpoints],
            "fallbackServersCount": max(0, len(endpoints) - 1),
            "hasAccountToken": bool(account_token),
            "accountTokenPreview": (account_token[:12] + "...") if len(account_token) > 12 else ("***" if account_token else ""),
            "hasStoredAdminToken": bool(str(cfg.get("adminToken") or "").strip()),
            "offlineBehavior": offline_behavior,
            "pendingEvents": pending_count,
            "deviceId": dev["deviceId"],
            "deviceName": dev["deviceName"],
            "lsConnected": bool(ls_snapshot),
        },
        "account": account_data,
    }
