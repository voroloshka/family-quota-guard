#!/usr/bin/env python3
"""Unified client sync engine & silent Antigravity Language Server telemetry (v4.0).

Zero CMD window flashes on Windows:
- Never launches pythonw.exe -> agy.cmd!
- Discovers local Antigravity Language Server silently via env -> cache -> daemon/hub_*.json
  -> hidden PowerShell Get-CimInstance + ctypes GetExtendedTcpTable (Windows) or /proc (Linux).
- Queries RetrieveUserQuotaSummary + GetUserStatus directly over loopback HTTP/HTTPS.
- Primary + 1 Backup server failover + automatic redirectServerUrl migration.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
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
    BUCKETS,
    WINDOW_5H_SEC,
    WINDOWS,
    classify_bucket,
    clean_reset_iso,
    evaluate_policy,
    is_cycle_expired,
    parse_iso_ts,
    utc_iso,
)

def _read_plugin_version() -> str:
    try:
        obj = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        if isinstance(obj, dict) and str(obj.get("version") or "").strip():
            return str(obj["version"]).strip().lstrip("vV")
    except Exception:
        pass
    return "4.1.0"


PLUGIN_VERSION = _read_plugin_version()
DEFAULT_PRIMARY_URL = "https://family-quota-guard.bc1aude4mee.workers.dev"
DEFAULT_BACKUP_URL = "https://family-quota-guard.b14meequota.workers.dev"

_UNVERIFIED_SSL = ssl._create_unverified_context()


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
    if ".gemini" in str(PLUGIN_ROOT.resolve()).lower():
        std_plugin_data = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "family-quota-guard"
        if (std_plugin_data / "client-config.json").is_file() or std_plugin_data.is_dir():
            std_plugin_data.mkdir(parents=True, exist_ok=True)
            return std_plugin_data
    p = PLUGIN_ROOT / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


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
        std_plugin_data = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "family-quota-guard"
        try:
            d_res = data_dir.resolve()
            root_data = (PLUGIN_ROOT / "data").resolve()
            if d_res == std_plugin_data.resolve() or d_res == root_data:
                root_cfg = PLUGIN_ROOT / "data" / "client-config.json"
                if root_cfg.resolve() != paths[0].resolve():
                    paths.append(root_cfg)
        except OSError:
            pass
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
    *,
    insecure_loopback: bool = False,
) -> tuple[int, dict[str, Any]]:
    body = None
    req_headers = {"Content-Type": "application/json", "User-Agent": f"FamilyQuotaGuard/{PLUGIN_VERSION}"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    ctx = _UNVERIFIED_SSL if (insecure_loopback and url.startswith("https://")) else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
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


def get_server_endpoints(cfg: dict[str, Any]) -> list[str]:
    """Return ordered unique endpoints: primary first, then 1 backup server."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        u = str(raw or "").strip().rstrip("/")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)

    _add(cfg.get("serverUrl"))
    _add(cfg.get("backupServerUrl"))
    raw_fb = cfg.get("fallbackServers")
    if isinstance(raw_fb, list):
        for item in raw_fb:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                _add(item.get("serverUrl"))
    return urls[:2]


def _is_failover_response(code: int, resp: dict[str, Any]) -> bool:
    if code == 0 or code >= 500 or code in (403, 429):
        return True
    err = str(resp.get("error") or "").lower()
    if code == 404 and err.startswith("not found:"):
        return True
    return any(m in err for m in ("d1_error", "daily row read", "exceeded", "sqlite_", "unavailable"))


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

    healthy = [u for u in endpoints if u not in cooldowns]
    cooling = [u for u in endpoints if u in cooldowns]
    ordered = healthy + cooling
    rel_path = path if path.startswith("/") else f"/{path}"
    acc_tok = str(cfg.get("accountToken") or "").strip()
    adm_tok = (admin_override or str(cfg.get("adminToken") or "")).strip()

    last_code = 0
    last_resp: dict[str, Any] = {"error": "Сервер недоступен"}
    last_url = ordered[0]
    cd_dirty = False

    for url in ordered:
        headers: dict[str, str] = {}
        if auth_mode == "account":
            if not acc_tok:
                return 0, {"error": "Требуется вход (логин и пароль)"}, url
            headers["X-Account-Token"] = acc_tok
        elif auth_mode == "admin" and adm_tok:
            headers["X-Admin-Token"] = adm_tok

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


def login_with_password(
    data_dir: Path,
    server_url: str,
    backup_url: str,
    login: str,
    password: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Authenticate by login + password and store session token locally."""
    cfg = load_client_config(data_dir)
    primary = (server_url or cfg.get("serverUrl") or DEFAULT_PRIMARY_URL).strip().rstrip("/")
    backup = (backup_url or cfg.get("backupServerUrl") or "").strip().rstrip("/")
    if backup == primary:
        backup = ""
    probe_cfg = {"serverUrl": primary, "backupServerUrl": backup}

    code, resp, used_url = http_req_failover(
        probe_cfg,
        "POST",
        "/api/v1/auth/login",
        {"login": login.strip().lower(), "password": password},
        auth_mode="none",
        timeout=timeout,
        data_dir=data_dir,
    )
    if code != 200 or not resp.get("ok") or not resp.get("sessionToken"):
        return {
            "ok": False,
            "error": str(resp.get("error") or (f"HTTP {code}" if code else "Сервер недоступен")),
        }

    redirect_url = str(resp.get("redirectServerUrl") or "").strip().rstrip("/")
    final_primary = primary
    final_backup = str(resp.get("backupServerUrl") or backup).strip().rstrip("/")
    if redirect_url and redirect_url.startswith(("http://", "https://")) and redirect_url != used_url:
        final_backup = used_url
        final_primary = redirect_url
    elif used_url:
        final_primary = used_url
        if primary != used_url:
            final_backup = primary

    cfg["serverUrl"] = final_primary
    if final_backup and final_backup != final_primary:
        cfg["backupServerUrl"] = final_backup
    else:
        cfg.pop("backupServerUrl", None)
    cfg.pop("fallbackServers", None)
    cfg["login"] = str(resp.get("login") or login.strip().lower())
    cfg["accountToken"] = str(resp["sessionToken"])
    cfg["isAdmin"] = bool(resp.get("isAdmin"))
    if resp.get("isAdmin"):
        cfg["adminToken"] = str(resp["sessionToken"])
    else:
        cfg.pop("adminToken", None)
    cfg.setdefault("offlineBehavior", "use_cache")
    save_client_config(data_dir, cfg)

    if isinstance(resp.get("account"), dict):
        atomic_write_json(
            data_dir / "state-cache.json",
            {"cachedAt": time.time(), "cachedAtIso": utc_iso(), "account": resp["account"]},
        )

    return {
        "ok": True,
        "login": cfg["login"],
        "isAdmin": cfg["isAdmin"],
        "serverUrl": final_primary,
        "backupServerUrl": cfg.get("backupServerUrl", ""),
        "account": resp.get("account"),
        "overview": resp.get("overview"),
    }


def logout_client(data_dir: Path) -> None:
    cfg = load_client_config(data_dir)
    for k in ("accountToken", "adminToken", "isAdmin", "login"):
        cfg.pop(k, None)
    save_client_config(data_dir, cfg)
    try:
        (data_dir / "state-cache.json").unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Silent Local Antigravity Language Server Discovery (NO agy.cmd / NO CMD flash)
# ---------------------------------------------------------------------------


def _parse_address_env(raw: str) -> tuple[str, int, bool | None]:
    s = str(raw or "").strip().rstrip("/")
    use_tls: bool | None = None
    if s.startswith("https://"):
        use_tls = True
        s = s[8:]
    elif s.startswith("http://"):
        use_tls = False
        s = s[7:]
    if "/" in s:
        s = s.split("/", 1)[0]
    if ":" not in s:
        return "127.0.0.1", 0, use_tls
    host, port_s = s.rsplit(":", 1)
    try:
        port = int(port_s)
    except ValueError:
        return "127.0.0.1", 0, use_tls
    host = host.strip("[]") or "127.0.0.1"
    if host == "localhost":
        host = "127.0.0.1"
    return host, port, use_tls


def _save_ls_endpoint(data_dir: Path, addr: str, tok: str, use_tls: bool = False) -> None:
    atomic_write_json(
        data_dir / "ls-endpoint.json",
        {"address": addr, "csrfToken": tok, "useTls": bool(use_tls), "updatedAt": time.time()},
    )


def _daemon_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_app = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_app:
        dirs.append(Path(env_app) / "daemon")
    homes = [Path.home()]
    user_prof = os.environ.get("USERPROFILE", "").strip()
    if user_prof:
        up = Path(user_prof)
        if up not in homes:
            homes.append(up)
    for h in homes:
        for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
            dirs.append(h / ".gemini" / sub / "daemon")
    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _read_hub_discovery_candidates() -> list[tuple[str, int, bool, str]]:
    """Read ~/.gemini/antigravity*/daemon/hub_*.json with zero subprocesses."""
    records: list[tuple[float, str, int, bool, str]] = []
    for ddir in _daemon_dirs():
        if not ddir.is_dir():
            continue
        try:
            files = list(ddir.glob("hub_*.json"))
        except OSError:
            continue
        for fp in files:
            try:
                st = fp.stat()
                obj = json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    continue
                csrf = str(obj.get("csrfToken") or obj.get("csrf_token") or "").strip()
                if not csrf:
                    continue
                https_port = int(obj.get("httpsPort") or obj.get("https_port") or 0)
                http_port = int(obj.get("httpPort") or obj.get("http_port") or 0)
                plain_port = int(obj.get("port") or 0)
                if https_port > 0:
                    records.append((st.st_mtime, "127.0.0.1", https_port, True, csrf))
                if http_port > 0:
                    records.append((st.st_mtime, "127.0.0.1", http_port, False, csrf))
                if plain_port > 0 and plain_port not in (https_port, http_port):
                    records.append((st.st_mtime, "127.0.0.1", plain_port, True, csrf))
                    records.append((st.st_mtime, "127.0.0.1", plain_port, False, csrf))
            except Exception:
                continue
    records.sort(key=lambda r: r[0], reverse=True)
    return [(h, p, t, c) for _, h, p, t, c in records]


def _win_listening_ports_for_pid(target_pid: int) -> list[int]:
    """Pure-Python ctypes iphlpapi.GetExtendedTcpTable lookup (zero subprocesses)."""
    if os.name != "nt" or target_pid <= 0:
        return []
    try:
        iphlpapi = ctypes.windll.iphlpapi  # type: ignore[attr-defined]
        AF_INET = 2
        TCP_TABLE_OWNER_PID_LISTENER = 3
        size = ctypes.c_ulong(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
        buf = ctypes.create_string_buffer(max(size.value, 1024))
        size.value = len(buf)
        res = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
        if res != 0:
            return []
        raw = buf.raw
        num_entries = struct.unpack_from("<I", raw, 0)[0]
        ports: list[int] = []
        offset = 4
        for _ in range(num_entries):
            if offset + 24 > len(raw):
                break
            _state, local_addr, local_port_net, _rem_addr, _rem_port, pid = struct.unpack_from("<IIIIII", raw, offset)
            offset += 24
            if pid == target_pid and local_addr in (0x0100007F, 0):
                port = socket.ntohs(local_port_net & 0xFFFF)
                if port > 0 and port not in ports:
                    ports.append(port)
        return ports
    except Exception:
        return []


def _linux_listening_ports_for_pid(target_pid: int) -> list[int]:
    """Pure-Python /proc/<pid>/fd + /proc/net/tcp lookup (zero subprocesses)."""
    if target_pid <= 0:
        return []
    inodes: set[str] = set()
    fd_dir = Path(f"/proc/{target_pid}/fd")
    try:
        for fd in fd_dir.iterdir():
            try:
                link = os.readlink(fd)
                if link.startswith("socket:[") and link.endswith("]"):
                    inodes.add(link[8:-1])
            except OSError:
                continue
    except OSError:
        return []
    if not inodes:
        return []
    ports: list[int] = []
    for tcp_file in ("/proc/net/tcp", "/proc/net/tcp6"):
        p = Path(tcp_file)
        if not p.is_file():
            continue
        try:
            for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
                cols = ln.split()
                if len(cols) < 10 or cols[3] != "0A" or cols[9] not in inodes:
                    continue
                port_hex = cols[1].rsplit(":", 1)[-1]
                port = int(port_hex, 16)
                if port > 0 and port not in ports:
                    ports.append(port)
        except Exception:
            continue
    return ports


def _discover_process_candidates() -> list[tuple[str, int, bool, str]]:
    """Silent process discovery fallback when daemon hub_*.json files are absent."""
    candidates: list[tuple[str, int, bool, str]] = []
    csrf_re = re.compile(r"--csrf[_-]token[=\s]+([^\s\"']+)")
    ext_port_re = re.compile(r"--(?:extension_server_port|hub-port)[=\s]+(\d+)")

    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        ps_cmd = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process -Filter \"Name like 'language_server%' or Name = 'agy.exe'\" "
            "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
                startupinfo=si,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            data = json.loads(proc.stdout.strip())
            rows = data if isinstance(data, list) else [data]
            for r in rows:
                if not isinstance(r, dict):
                    continue
                cmdline = str(r.get("CommandLine") or "")
                pid = int(r.get("ProcessId") or 0)
                if "antigravity" not in cmdline.lower() and "agy" not in cmdline.lower():
                    continue
                m = csrf_re.search(cmdline)
                if not m:
                    continue
                tok = m.group(1).strip()
                ports = _win_listening_ports_for_pid(pid)
                pm = ext_port_re.search(cmdline)
                if pm:
                    ep = int(pm.group(1))
                    for p in (ep, ep + 1):
                        if p not in ports:
                            ports.append(p)
                for p in ports:
                    candidates.append(("127.0.0.1", p, True, tok))
                    candidates.append(("127.0.0.1", p, False, tok))
        except Exception:
            return []
    elif sys.platform == "darwin":
        try:
            p = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=3.0)
            for ln in p.stdout.splitlines():
                if "language_server" not in ln and "agy " not in ln:
                    continue
                m = csrf_re.search(ln)
                if not m:
                    continue
                pid = int(ln.strip().split(None, 1)[0])
                tok = m.group(1).strip()
                lp = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-p", str(pid)], capture_output=True, text=True, timeout=2.0)
                for pm in re.findall(r":(\d+)\s+\(LISTEN\)", lp.stdout):
                    port = int(pm)
                    candidates.append(("127.0.0.1", port, True, tok))
                    candidates.append(("127.0.0.1", port, False, tok))
        except Exception:
            return []
    else:
        proc_dir = Path("/proc")
        if proc_dir.is_dir():
            for entry in proc_dir.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    raw = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").replace("\x00", " ")
                except OSError:
                    continue
                if "language_server" not in raw and "agy " not in raw:
                    continue
                m = csrf_re.search(raw)
                if not m:
                    continue
                tok = m.group(1).strip()
                for port in _linux_listening_ports_for_pid(int(entry.name)):
                    candidates.append(("127.0.0.1", port, False, tok))
                    candidates.append(("127.0.0.1", port, True, tok))
    return candidates


def _normalize_reset_time_iso(raw: Any) -> str:
    """Normalize ISO string or protobuf Timestamp dict {'seconds': ..., 'nanos': ...} to UTC ISO string."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        secs_raw = raw.get("seconds")
        if secs_raw is not None:
            try:
                secs = float(secs_raw) + float(raw.get("nanos") or 0.0) / 1e9
                if secs <= 0.0:
                    return ""
                return clean_reset_iso(utc_iso(secs))
            except (TypeError, ValueError):
                return ""
        return ""
    return clean_reset_iso(raw)


def _extract_summary_groups(data: dict[str, Any]) -> list[Any] | None:
    if not isinstance(data, dict):
        return None
    for path in (
        ("groups",),
        ("summary", "groups"),
        ("quotaSummary", "groups"),
        ("command", "data", "groups"),
        ("data", "groups"),
        ("response", "groups"),
    ):
        cur: Any = data
        for k in path:
            cur = cur.get(k) if isinstance(cur, dict) else None
        if isinstance(cur, list):
            return cur
    for key in ("buckets",):
        b = data.get(key)
        if isinstance(b, list):
            return [{"displayName": "", "buckets": b}]
    return None


def parse_quota_summary(data: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """Parse RetrieveUserQuotaSummary (camelCase/snake_case/protojson) into 4 canonical windows."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    groups = _extract_summary_groups(data)
    if not isinstance(groups, list):
        return out

    cur_now = time.time()
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("displayName") or grp.get("name") or "").lower()
        default_bk = "claudeGpt" if any(k in gname for k in ("claude", "gpt", "3p", "anthropic", "openai")) else "gemini"
        buckets = grp.get("buckets")
        if not isinstance(buckets, list):
            continue
        for b in buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("bucketId") or b.get("id") or "").lower()
            bwin = str(b.get("window") or "").lower()
            bname = str(b.get("displayName") or b.get("name") or "").lower()
            if any(k in bid for k in ("3p", "claude", "gpt", "anthropic", "openai")):
                bkey = "claudeGpt"
            elif "gemini" in bid:
                bkey = "gemini"
            else:
                bkey = default_bk

            rst_raw = b.get("resetTime") if b.get("resetTime") is not None else b.get("reset_time")
            rst_iso = _normalize_reset_time_iso(rst_raw)
            rst_ts = parse_iso_ts(rst_iso) if rst_iso else 0.0

            if (
                any(k in bwin for k in ("weekly", "week", "7d", "7_day"))
                or any(k in bid for k in ("weekly", "week", "7d"))
                or any(k in bname for k in ("weekly", "week", "7d", "недел", "7 д"))
            ):
                wkey = "7d"
            elif (
                any(k in bwin for k in ("5h", "five", "session"))
                or any(k in bid for k in ("5h", "five", "session"))
                or any(k in bname for k in ("5h", "five", "session", "5 ч", "сесс"))
            ):
                wkey = "5h"
            elif rst_iso and rst_ts > cur_now + WINDOW_5H_SEC + 300:
                wkey = "7d"
            elif rst_iso and rst_ts > cur_now:
                wkey = "5h"
            else:
                continue

            rf_raw = b.get("remainingFraction") if b.get("remainingFraction") is not None else b.get("remaining_fraction")
            if rf_raw is None:
                rem_frac = 0.0 if (rst_iso and rst_ts > cur_now) else 1.0
            else:
                try:
                    rem_frac = max(0.0, min(1.0, float(rf_raw)))
                except (TypeError, ValueError):
                    continue
            prev_w = out.get(bkey, {}).get(wkey)
            if prev_w is not None and rem_frac >= prev_w["remainingFraction"]:
                continue
            out.setdefault(bkey, {})[wkey] = {
                "remainingFraction": rem_frac,
                "resetTime": rst_iso,
                "source": "ls_summary",
            }
    return out


def parse_agy_usage_output(raw_stdout: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Parse JSON or TSV output from `agy usage --json`."""
    if not raw_stdout or not raw_stdout.strip():
        return {}
    try:
        obj = json.loads(raw_stdout.strip())
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    parsed = parse_quota_summary(obj)
    if parsed:
        for bobj in parsed.values():
            for wobj in bobj.values():
                if isinstance(wobj, dict):
                    wobj["source"] = "agy_cli"
        return parsed
    out: dict[str, dict[str, dict[str, Any]]] = {}
    resp_text = str(obj.get("response") or "")
    for ln in resp_text.splitlines():
        parts = [p.strip() for p in ln.split("\t")]
        if len(parts) < 4:
            continue
        g_low, w_low, pct_s, rt = parts[0].lower(), parts[1].lower(), parts[2], parts[3]
        bkey_row = "claudeGpt" if any(k in g_low for k in ("claude", "gpt", "3p")) else "gemini"
        wkey = "7d" if ("weekly" in w_low or "7d" in w_low) else ("5h" if ("five" in w_low or "5h" in w_low) else "")
        if not wkey or not pct_s.endswith("%"):
            continue
        try:
            rem_frac = max(0.0, min(1.0, float(pct_s[:-1].strip()) / 100.0))
        except ValueError:
            continue
        out.setdefault(bkey_row, {})[wkey] = {
            "remainingFraction": rem_frac,
            "resetTime": clean_reset_iso(rt),
            "source": "agy_cli",
        }
    return out


def _find_native_agy_binary() -> str | None:
    """Locate a native agy executable (never .cmd/.bat wrappers to prevent CMD flashes on Windows)."""
    found = shutil.which("agy")
    candidates: list[Path] = []
    if found:
        candidates.append(Path(found))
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
        if not c.is_file():
            continue
        if os.name == "nt" and c.suffix.lower() != ".exe":
            continue
        return str(c)
    return None


def _probe_agy_cli_weekly(data_dir: Path, timeout: float = 8.0, cache_ttl_sec: float = 300.0) -> dict[str, dict[str, dict[str, Any]]]:
    """Silent, rate-limited (5 min cache) native `agy usage --json` fallback strictly for missing 7d windows."""
    if os.environ.get("FQG_DISABLE_CLI_FALLBACK") == "1" or os.environ.get("FQG_INTERNAL_PROBE") == "1":
        return {}
    now = time.time()
    cache_path = data_dir / "ls-weekly-cli-cache.json"
    cached = load_json(cache_path, {})
    if isinstance(cached, dict) and (now - float(cached.get("ts") or 0.0)) < cache_ttl_sec:
        b = cached.get("buckets")
        return b if isinstance(b, dict) else {}

    agy_bin = _find_native_agy_binary()
    if not agy_bin:
        atomic_write_json(cache_path, {"ts": now, "buckets": {}, "error": "native_agy_not_found"})
        return {}

    env = dict(os.environ)
    env["FQG_INTERNAL_PROBE"] = "1"
    run_kw: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        run_kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        run_kw["startupinfo"] = si

    parsed: dict[str, dict[str, dict[str, Any]]] = {}
    err_text = ""
    try:
        proc = subprocess.run([agy_bin, "usage", "--json"], **run_kw)
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = parse_agy_usage_output(proc.stdout)
        else:
            err_text = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:200]
    except Exception as exc:
        err_text = str(exc)[:200]

    atomic_write_json(cache_path, {"ts": now, "buckets": parsed, "error": err_text})
    return parsed


def _snapshot_has_7d(snap: dict[str, Any] | None) -> bool:
    if not isinstance(snap, dict):
        return False
    buckets = snap.get("buckets")
    if not isinstance(buckets, dict):
        return False
    return any(isinstance(b, dict) and isinstance(b.get("7d"), dict) for b in buckets.values())


def _merge_weekly_fallback(snap: dict[str, Any], cli_buckets: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    if not cli_buckets:
        return snap
    buckets = snap.setdefault("buckets", {})
    changed = False
    for bkey in BUCKETS:
        cb = cli_buckets.get(bkey)
        if not isinstance(cb, dict):
            continue
        dst = buckets.setdefault(bkey, {})
        for wk in WINDOWS:
            wobj = cb.get(wk)
            if not isinstance(wobj, dict):
                continue
            if wk == "7d" and not isinstance(dst.get("7d"), dict):
                dst["7d"] = dict(wobj)
                changed = True
            elif wk == "5h" and not isinstance(dst.get("5h"), dict):
                dst["5h"] = dict(wobj)
                changed = True
    if changed:
        snap["has7d"] = _snapshot_has_7d(snap)
        snap["quotaSources"] = {
            bk: {wk: (w.get("source") or "") for wk, w in bv.items() if wk in WINDOWS and isinstance(w, dict)}
            for bk, bv in buckets.items()
            if isinstance(bv, dict)
        }
    return snap


def _query_ls_endpoint(host: str, port: int, use_tls: bool, csrf: str, timeout: float = 1.2) -> dict[str, Any] | None:
    if not port or not csrf:
        return None
    scheme = "https" if use_tls else "http"
    base = f"{scheme}://{host}:{port}/exa.language_server_pb.LanguageServerService"
    hdrs = {
        "Connect-Protocol-Version": "1",
        "x-codeium-csrf-token": csrf,
        "x-antigravity-csrf-token": csrf,
    }
    now = time.time()
    buckets: dict[str, dict[str, Any]] = {}
    email = ""
    tier_id = ""
    tier_name = ""
    got_any = False
    summary_code = 0
    summary_error = ""

    # 1. Fast GetUserStatus probe confirms live LS in <1.2s and fetches email/tier + 5h/per-model fallback
    c_us, d_us = http_req("POST", f"{base}/GetUserStatus", {}, headers=hdrs, timeout=timeout, insecure_loopback=True)
    us_flat_windows: dict[str, dict[str, dict[str, Any]]] = {}
    if c_us == 200 and isinstance(d_us, dict) and isinstance(d_us.get("userStatus"), dict):
        got_any = True
        us = d_us["userStatus"]
        email = str(us.get("email") or "").strip()
        tier = us.get("userTier") if isinstance(us.get("userTier"), dict) else {}
        tier_id = str(tier.get("id") or "")
        tier_name = str(tier.get("name") or "")
        configs = (us.get("cascadeModelConfigData") or {}).get("clientModelConfigs") if isinstance(us.get("cascadeModelConfigData"), dict) else []
        if isinstance(configs, list):
            ls_flat: dict[str, dict[str, Any]] = {}
            for cfg in configs:
                if not isinstance(cfg, dict):
                    continue
                q = cfg.get("quotaInfo")
                if not isinstance(q, dict):
                    continue
                rt = _normalize_reset_time_iso(q.get("resetTime") or q.get("reset_time"))
                rf_raw = q.get("remainingFraction") if q.get("remainingFraction") is not None else q.get("remaining_fraction")
                if rf_raw is None:
                    rem_frac = 0.0 if (rt and parse_iso_ts(rt) > now) else 1.0
                else:
                    try:
                        rem_frac = max(0.0, min(1.0, float(rf_raw)))
                    except (TypeError, ValueError):
                        continue
                bkey = classify_bucket(str(cfg.get("label") or ""))
                q_win = str(q.get("window") or "").lower()
                rts = parse_iso_ts(rt) if rt else 0.0
                if rt and rts <= now:
                    continue
                if any(k in q_win for k in ("weekly", "week", "7d")) or (rt and (rts - now) > WINDOW_5H_SEC + 300):
                    wk = "7d"
                else:
                    wk = "5h"
                prev = ls_flat.get(f"{bkey}:{wk}")
                if prev is None or rem_frac < prev["remainingFraction"]:
                    ls_flat[f"{bkey}:{wk}"] = {"bkey": bkey, "wk": wk, "remainingFraction": rem_frac, "resetTime": rt}
            for info in ls_flat.values():
                us_flat_windows.setdefault(info["bkey"], {})[info["wk"]] = {
                    "remainingFraction": info["remainingFraction"],
                    "resetTime": info["resetTime"],
                    "source": "ls_status",
                }

    # 2. Dual-window summary (5h + 7d exact from Google!) — allow 4.0s once LS is confirmed alive
    summary_timeout = max(timeout, 4.0) if got_any else timeout
    c_sum, d_sum = http_req("POST", f"{base}/RetrieveUserQuotaSummary", {}, headers=hdrs, timeout=summary_timeout, insecure_loopback=True)
    summary_code = c_sum
    if c_sum == 200 and isinstance(d_sum, dict):
        parsed = parse_quota_summary(d_sum)
        if parsed:
            buckets = parsed
            got_any = True
        else:
            summary_error = "empty_or_unrecognized_summary_shape"
    else:
        summary_error = str(d_sum.get("error") or (f"HTTP {c_sum}" if c_sum else "timeout_or_conn_error"))[:160]

    # Merge any missing windows from GetUserStatus
    for bkey, wmap in us_flat_windows.items():
        for wk, winfo in wmap.items():
            if wk not in buckets.get(bkey, {}):
                buckets.setdefault(bkey, {})[wk] = winfo

    if not got_any or not buckets:
        return None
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
    quota_sources = {
        bk: {wk: (w.get("source") or "") for wk, w in bv.items() if wk in WINDOWS and isinstance(w, dict)}
        for bk, bv in buckets.items()
        if isinstance(bv, dict)
    }
    return {
        "capturedAt": utc_iso(now),
        "capturedTs": now,
        "googleEmail": email,
        "userTierId": tier_id,
        "userTierName": tier_name,
        "buckets": buckets,
        "has7d": any(isinstance(b.get("7d"), dict) for b in buckets.values()),
        "summaryHttpCode": summary_code,
        "summaryError": summary_error,
        "quotaSources": quota_sources,
    }


def _candidate_list(data_dir: Path) -> list[tuple[str, int, bool, str]]:
    cands: list[tuple[str, int, bool, str]] = []
    seen: set[tuple[str, int, bool, str]] = set()

    def _add(host: str, port: int, use_tls: bool, tok: str) -> None:
        if port <= 0 or not tok:
            return
        k = (host, port, use_tls, tok)
        if k not in seen:
            seen.add(k)
            cands.append(k)

    # 1. Explicit env vars
    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_tok = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_tok:
        h, p, tls = _parse_address_env(env_addr)
        if tls is None:
            _add(h, p, False, env_tok)
            _add(h, p, True, env_tok)
        else:
            _add(h, p, tls, env_tok)

    # 2. Cached endpoint (< 6h)
    saved = load_json(data_dir / "ls-endpoint.json", {})
    if isinstance(saved, dict) and (time.time() - float(saved.get("updatedAt") or 0.0)) < 21600:
        s_addr = str(saved.get("address") or "").strip()
        s_tok = str(saved.get("csrfToken") or "").strip()
        if s_addr and s_tok:
            h, p, tls = _parse_address_env(s_addr)
            pref = bool(saved.get("useTls")) if tls is None else tls
            _add(h, p, pref, s_tok)
            _add(h, p, not pref, s_tok)

    # 3. Daemon discovery files (0 subprocesses!)
    for h, p, tls, tok in _read_hub_discovery_candidates():
        _add(h, p, tls, tok)

    return cands


def probe_antigravity_ls(
    data_dir: Path,
    force: bool = False,
    max_age_sec: float = 12.0,
    allow_cli_weekly: bool = False,
) -> dict[str, Any] | None:
    """Silently query running Antigravity Language Server for exact Google 5h + 7d quota."""
    if os.environ.get("FQG_DISABLE_LS") == "1":
        return None
    now = time.time()
    snap_path = data_dir / "ls-snapshot.json"
    cached = load_json(snap_path, None)
    if not force and isinstance(cached, dict) and isinstance(cached.get("buckets"), dict):
        if (now - float(cached.get("capturedTs") or 0.0)) < max_age_sec:
            if allow_cli_weekly and not _snapshot_has_7d(cached):
                cached = _merge_weekly_fallback(cached, _probe_agy_cli_weekly(data_dir))
                atomic_write_json(snap_path, cached)
            return cached

    for host, port, use_tls, tok in _candidate_list(data_dir):
        snap = _query_ls_endpoint(host, port, use_tls, tok, timeout=1.2)
        if snap:
            if allow_cli_weekly and not _snapshot_has_7d(snap):
                snap = _merge_weekly_fallback(snap, _probe_agy_cli_weekly(data_dir))
            _save_ls_endpoint(data_dir, f"{host}:{port}", tok, use_tls=use_tls)
            atomic_write_json(snap_path, snap)
            return snap

    # Process discovery fallback with 20s negative-cache cooldown
    miss_path = data_dir / "ls-miss.json"
    miss = load_json(miss_path, {})
    if isinstance(miss, dict) and not force and (now - float(miss.get("ts") or 0.0)) < 20.0:
        return cached if isinstance(cached, dict) else None
    if os.environ.get("FQG_DISABLE_PROC_DISCOVERY") != "1":
        for host, port, use_tls, tok in _discover_process_candidates():
            snap = _query_ls_endpoint(host, port, use_tls, tok, timeout=1.2)
            if snap:
                if allow_cli_weekly and not _snapshot_has_7d(snap):
                    snap = _merge_weekly_fallback(snap, _probe_agy_cli_weekly(data_dir))
                _save_ls_endpoint(data_dir, f"{host}:{port}", tok, use_tls=use_tls)
                atomic_write_json(snap_path, snap)
                return snap
        atomic_write_json(miss_path, {"ts": now})

    return cached if (isinstance(cached, dict) and (now - float(cached.get("capturedTs") or 0.0)) < 1800.0) else None


def compute_ls_deltas(pre_snap: dict[str, Any] | None, post_snap: dict[str, Any] | None) -> tuple[dict[str, dict[str, float]], bool]:
    """Compute exact Google % drops between pre-turn and post-turn LS snapshots."""
    if not isinstance(pre_snap, dict) or not isinstance(post_snap, dict):
        return {}, False
    pre_b = pre_snap.get("buckets") or {}
    post_b = post_snap.get("buckets") or {}
    deltas: dict[str, dict[str, float]] = {}
    any_nonzero = False

    for bkey in BUCKETS:
        b_post = post_b.get(bkey)
        b_pre = pre_b.get(bkey)
        if not isinstance(b_post, dict) or not isinstance(b_pre, dict):
            continue
        for wk in WINDOWS:
            w_post = b_post.get(wk)
            w_pre = b_pre.get(wk)
            if not isinstance(w_post, dict) or not isinstance(w_pre, dict):
                continue
            rem_new = max(0.0, min(100.0, float(w_post.get("remainingFraction", 1.0)) * 100.0))
            rem_old = max(0.0, min(100.0, float(w_pre.get("remainingFraction", 1.0)) * 100.0))
            rst_new = clean_reset_iso(w_post.get("resetTime"))
            rst_old = clean_reset_iso(w_pre.get("resetTime"))
            same_cycle = True
            if rst_old and rst_new and abs(parse_iso_ts(rst_new) - parse_iso_ts(rst_old)) > 1800.0:
                same_cycle = False
            elif rem_new > rem_old + 3.0:
                same_cycle = False
            if same_cycle:
                delta = round(max(0.0, rem_old - rem_new), 4)
            else:
                delta = round(max(0.0, 100.0 - rem_new), 4)
            deltas.setdefault(bkey, {})[wk] = delta
            if delta > 0.0:
                any_nonzero = True
    return deltas, any_nonzero


def overlay_local_ls_on_account(acc: dict[str, Any] | None, ls_snap: dict[str, Any] | None) -> dict[str, Any] | None:
    """Overlay live local Google remaining % onto cached account for instant offline enforcement."""
    if not isinstance(acc, dict) or not isinstance(ls_snap, dict):
        return acc
    buckets_in = ls_snap.get("buckets")
    if not isinstance(buckets_in, dict):
        return acc
    now = time.time()
    out = json.loads(json.dumps(acc))
    for bkey in BUCKETS:
        b_ls = buckets_in.get(bkey)
        if not isinstance(b_ls, dict):
            continue
        for wk, wprop in (("5h", "session5h"), ("7d", "weekly7d")):
            w_ls = b_ls.get(wk)
            if not isinstance(w_ls, dict):
                continue
            rst_iso = clean_reset_iso(w_ls.get("resetTime"))
            if is_cycle_expired(rst_iso, now):
                continue
            rem = round(max(0.0, min(100.0, float(w_ls.get("remainingFraction", 1.0)) * 100.0)), 1)
            wobj = out.setdefault(bkey, {}).setdefault(wprop, {})
            wobj["familyRemainingPct"] = rem
            wobj["familyPct"] = round(max(0.0, 100.0 - rem), 1)
            wobj["quotaSource"] = "google_ls"
            if rst_iso:
                wobj["resetInSec"] = max(0, int(parse_iso_ts(rst_iso) - now))
    return out


def sync_with_server(
    data_dir: Path,
    model_name: str = "",
    is_subagent_heavy: bool = False,
    force_ls: bool = False,
    is_turn_sync: bool = False,
    client_deltas: dict[str, dict[str, float]] | None = None,
    client_pre_ts: float = 0.0,
    exhausted_bucket: str = "",
    ls_snapshot: dict[str, Any] | None = None,
    timeout: float = 3.5,
    allow_cli_weekly: bool = False,
) -> dict[str, Any]:
    """Sync direct Google LS quota snapshot & delta with primary/backup server."""
    cfg = load_client_config(data_dir)
    endpoints = get_server_endpoints(cfg)
    primary_url = endpoints[0] if endpoints else ""
    backup_url = endpoints[1] if len(endpoints) > 1 else ""
    active_url = primary_url
    account_token = str(cfg.get("accountToken") or "").strip()
    offline_behavior = str(cfg.get("offlineBehavior") or "use_cache")
    dev = get_or_create_device_info(data_dir, cfg)
    cache_path = data_dir / "state-cache.json"

    if ls_snapshot is None:
        ls_snapshot = probe_antigravity_ls(data_dir, force=force_ls, allow_cli_weekly=allow_cli_weekly)

    online = False
    auth_error = False
    server_error = ""
    account_data: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None

    if primary_url and account_token:
        payload: dict[str, Any] = {
            "modelName": model_name,
            "deviceId": dev["deviceId"],
            "deviceName": dev["deviceName"],
            "hostname": dev["hostname"],
            "platform": dev["platform"],
            "pluginVersion": PLUGIN_VERSION,
            "isSubagentHeavy": is_subagent_heavy,
            "isTurnSync": is_turn_sync,
            "activeBucket": classify_bucket(model_name) if model_name else "",
        }
        if ls_snapshot:
            payload["lsSnapshot"] = ls_snapshot
        if client_deltas:
            payload["clientDeltas"] = client_deltas
        if client_pre_ts > 0.0:
            payload["clientPreTs"] = client_pre_ts
        if exhausted_bucket:
            payload["exhaustedBucket"] = exhausted_bucket

        code, resp, used_url = http_req_failover(
            cfg,
            "POST",
            "/api/v1/client/sync",
            payload,
            auth_mode="account",
            timeout=timeout,
            data_dir=data_dir,
        )
        if used_url:
            active_url = used_url
        if code == 200 and resp.get("ok"):
            online = True
            account_data = resp.get("account")
            decision = resp.get("decision")
            # Auto-jump to a new Dedicated VM when admin sets redirectServerUrl
            redir = str(resp.get("redirectServerUrl") or "").strip().rstrip("/")
            if redir and redir.startswith(("http://", "https://")) and redir != active_url:
                cfg["backupServerUrl"] = active_url
                cfg["serverUrl"] = redir
                cfg.pop("fallbackServers", None)
                save_client_config(data_dir, cfg)
                active_url = redir
                primary_url = redir
                backup_url = cfg["backupServerUrl"]
            if isinstance(resp.get("pluginUpdate"), dict):
                try:
                    from shared.updater import save_pending_update
                    save_pending_update(data_dir, resp["pluginUpdate"])
                except Exception:
                    pass
            if isinstance(account_data, dict):
                atomic_write_json(
                    cache_path,
                    {"cachedAt": time.time(), "cachedAtIso": utc_iso(), "account": account_data},
                )
            atomic_write_json(
                data_dir / "last-sync-meta.json",
                {"ts": time.time(), "serverUrl": active_url, "isTurnSync": is_turn_sync},
            )
        elif code == 401:
            auth_error = True
            server_error = "Сессия недействительна — войдите снова по логину и паролю"
        else:
            server_error = str(resp.get("error") or (f"HTTP {code}" if code else "Сервер недоступен"))
    else:
        server_error = "Войдите по логину и паролю во вкладке «Подключение»"

    if not online and not auth_error:
        cached = load_json(cache_path, {})
        if isinstance(cached, dict) and isinstance(cached.get("account"), dict):
            account_data = overlay_local_ls_on_account(cached["account"], ls_snapshot)

    if decision is None:
        if not primary_url or not account_token or auth_error:
            decision = {"action": "allow"}
        elif offline_behavior == "fail_closed":
            decision = {
                "action": "block",
                "reason": "⛔ Family Quota Guard: сервер контроля лимитов недоступен (fail_closed).",
            }
        elif offline_behavior == "fail_open":
            decision = {"action": "allow"}
        elif isinstance(account_data, dict):
            decision = evaluate_policy(account_data, model_name, is_subagent_heavy)
        else:
            decision = {"action": "allow"}

    try:
        from shared.updater import get_update_status
        update_status = get_update_status(data_dir, PLUGIN_ROOT)
    except Exception:
        update_status = {"installedVersion": PLUGIN_VERSION, "updateAvailable": False}

    return {
        "generatedAt": utc_iso(),
        "online": online,
        "authError": auth_error,
        "configured": bool(primary_url and account_token),
        "serverError": server_error,
        "decision": decision,
        "lsSnapshot": ls_snapshot,
        "device": dev,
        "updateStatus": update_status,
        "connection": {
            "serverUrl": active_url,
            "primaryServerUrl": primary_url,
            "backupServerUrl": backup_url,
            "login": str(cfg.get("login") or ""),
            "isAdmin": bool(cfg.get("isAdmin")),
            "hasAccountToken": bool(account_token),
            "hasStoredAdminToken": bool(str(cfg.get("adminToken") or "").strip()),
            "offlineBehavior": offline_behavior,
            "autoUpdate": cfg.get("autoUpdate") is not False,
            "pluginVersion": PLUGIN_VERSION,
            "deviceId": dev["deviceId"],
            "deviceName": dev["deviceName"],
            "lsConnected": bool(ls_snapshot),
        },
        "account": account_data,
    }
