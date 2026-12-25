#!/usr/bin/env python3
"""Family Quota Guard v5.0 — silent local Antigravity Language Server sensor.

Zero AI/token cost: reads local status endpoints (`127.0.0.1`) already served
by Antigravity (`GetUserStatus`, `RetrieveUserQuotaSummary`) with a 25s-cached
native `agy.exe usage --json` fallback strictly for missing 7d windows.
Preserves last valid 7d window inside an active cycle so 7d never flickers away.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from shared.common import (
    BUCKETS,
    WINDOWS,
    WINDOW_5H_SEC,
    atomic_write_json,
    classify_bucket,
    clean_reset_iso,
    http_req,
    is_cycle_expired,
    load_json,
    parse_iso_ts,
    silent_subprocess_kwargs,
    utc_iso,
)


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
        k = str(d)
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def _read_hub_discovery_candidates() -> list[tuple[str, int, bool, str]]:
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
    if os.name != "nt" or target_pid <= 0:
        return []
    try:
        iphlpapi = ctypes.windll.iphlpapi  # type: ignore[attr-defined]
        size = ctypes.c_ulong(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 3, 0)
        buf = ctypes.create_string_buffer(max(size.value, 1024))
        size.value = len(buf)
        if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 3, 0) != 0:
            return []
        raw = buf.raw
        num = struct.unpack_from("<I", raw, 0)[0]
        ports: list[int] = []
        off = 4
        for _ in range(num):
            if off + 24 > len(raw):
                break
            _st, laddr, lport_net, _raddr, _rport, pid = struct.unpack_from("<IIIIII", raw, off)
            off += 24
            if pid == target_pid and laddr in (0x0100007F, 0):
                port = socket.ntohs(lport_net & 0xFFFF)
                if port > 0 and port not in ports:
                    ports.append(port)
        return ports
    except Exception:
        return []


def _linux_listening_ports_for_pid(target_pid: int) -> list[int]:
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
                port = int(cols[1].rsplit(":", 1)[-1], 16)
                if port > 0 and port not in ports:
                    ports.append(port)
        except Exception:
            continue
    return ports


def _discover_process_candidates() -> list[tuple[str, int, bool, str]]:
    candidates: list[tuple[str, int, bool, str]] = []
    csrf_re = re.compile(r"--csrf[_-]token[=\s]+([^\s\"']+)")
    ext_port_re = re.compile(r"--(?:extension_server_port|hub-port)[=\s]+(\d+)")

    if os.name == "nt":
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
                **silent_subprocess_kwargs(),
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
    if isinstance(data.get("buckets"), list):
        return [{"displayName": "", "buckets": data["buckets"]}]
    return None


def parse_quota_summary(data: dict[str, Any], source: str = "ls_summary") -> dict[str, dict[str, dict[str, Any]]]:
    out: dict[str, dict[str, dict[str, Any]]] = {}
    groups = _extract_summary_groups(data)
    if not isinstance(groups, list):
        return out
    now = time.time()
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
            rst_iso = clean_reset_iso(b.get("resetTime") if b.get("resetTime") is not None else b.get("reset_time"))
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
            elif rst_iso and rst_ts > now + WINDOW_5H_SEC + 300:
                wkey = "7d"
            elif rst_iso and rst_ts > now:
                wkey = "5h"
            else:
                continue
            rf_raw = b.get("remainingFraction") if b.get("remainingFraction") is not None else b.get("remaining_fraction")
            if rf_raw is None:
                rem_frac = 0.0 if (rst_iso and rst_ts > now) else 1.0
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
                "source": source,
            }
    return out


def _find_native_agy_binary() -> str | None:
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


def _parse_agy_usage_output(raw_stdout: str) -> dict[str, dict[str, dict[str, Any]]]:
    if not raw_stdout or not raw_stdout.strip():
        return {}
    try:
        obj = json.loads(raw_stdout.strip())
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    parsed = parse_quota_summary(obj, source="agy_cli")
    if parsed:
        return parsed
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for ln in str(obj.get("response") or "").splitlines():
        parts = [p.strip() for p in ln.split("\t")]
        if len(parts) < 4:
            continue
        g_low, w_low, pct_s, rt = parts[0].lower(), parts[1].lower(), parts[2], parts[3]
        bkey = "claudeGpt" if any(k in g_low for k in ("claude", "gpt", "3p")) else "gemini"
        wkey = "7d" if ("weekly" in w_low or "7d" in w_low) else ("5h" if ("five" in w_low or "5h" in w_low) else "")
        if not wkey or not pct_s.endswith("%"):
            continue
        try:
            rem_frac = max(0.0, min(1.0, float(pct_s[:-1].strip()) / 100.0))
        except ValueError:
            continue
        out.setdefault(bkey, {})[wkey] = {
            "remainingFraction": rem_frac,
            "resetTime": clean_reset_iso(rt),
            "source": "agy_cli",
        }
    return out


def _probe_agy_cli_weekly(data_dir: Path, timeout: float = 8.0, cache_ttl_sec: float = 25.0) -> dict[str, dict[str, dict[str, Any]]]:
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
    parsed: dict[str, dict[str, dict[str, Any]]] = {}
    err_text = ""
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            **silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = _parse_agy_usage_output(proc.stdout)
        else:
            err_text = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:160]
    except Exception as exc:
        err_text = str(exc)[:160]
    atomic_write_json(cache_path, {"ts": now, "buckets": parsed, "error": err_text})
    return parsed


def _snapshot_has_7d(snap: dict[str, Any] | None) -> bool:
    if not isinstance(snap, dict):
        return False
    buckets = snap.get("buckets")
    return isinstance(buckets, dict) and any(
        isinstance(b, dict) and isinstance(b.get("7d"), dict) for b in buckets.values()
    )


def _merge_missing_windows(snap: dict[str, Any], fallback_buckets: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    if not fallback_buckets:
        return snap
    now = time.time()
    buckets = snap.setdefault("buckets", {})
    for bkey in BUCKETS:
        fb = fallback_buckets.get(bkey)
        if not isinstance(fb, dict):
            continue
        dst = buckets.setdefault(bkey, {})
        for wk in WINDOWS:
            if isinstance(dst.get(wk), dict):
                continue
            fw = fb.get(wk)
            if not isinstance(fw, dict):
                continue
            rt = clean_reset_iso(fw.get("resetTime"))
            if is_cycle_expired(rt, now):
                continue
            dst[wk] = dict(fw)
    snap["has7d"] = _snapshot_has_7d(snap)
    return snap


def _query_ls_endpoint(host: str, port: int, use_tls: bool, csrf: str, timeout: float = 1.5) -> dict[str, Any] | None:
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
    tier_name = ""
    got_any = False

    c_us, d_us = http_req("POST", f"{base}/GetUserStatus", {}, headers=hdrs, timeout=timeout, insecure_loopback=True)
    us_windows: dict[str, dict[str, dict[str, Any]]] = {}
    if c_us == 200 and isinstance(d_us, dict) and isinstance(d_us.get("userStatus"), dict):
        got_any = True
        us = d_us["userStatus"]
        email = str(us.get("email") or "").strip()
        tier = us.get("userTier") if isinstance(us.get("userTier"), dict) else {}
        tier_name = str(tier.get("name") or "")
        configs = (us.get("cascadeModelConfigData") or {}).get("clientModelConfigs") if isinstance(us.get("cascadeModelConfigData"), dict) else []
        if isinstance(configs, list):
            flat: dict[str, dict[str, Any]] = {}
            for cfg in configs:
                if not isinstance(cfg, dict) or not isinstance(cfg.get("quotaInfo"), dict):
                    continue
                q = cfg["quotaInfo"]
                rt = clean_reset_iso(q.get("resetTime") or q.get("reset_time"))
                rts = parse_iso_ts(rt) if rt else 0.0
                if rt and rts <= now:
                    continue
                rf_raw = q.get("remainingFraction") if q.get("remainingFraction") is not None else q.get("remaining_fraction")
                if rf_raw is None:
                    rem_frac = 0.0 if (rt and rts > now) else 1.0
                else:
                    try:
                        rem_frac = max(0.0, min(1.0, float(rf_raw)))
                    except (TypeError, ValueError):
                        continue
                bkey = classify_bucket(str(cfg.get("label") or ""))
                q_win = str(q.get("window") or "").lower()
                wk = "7d" if (any(k in q_win for k in ("weekly", "week", "7d")) or (rt and (rts - now) > WINDOW_5H_SEC + 300)) else "5h"
                prev = flat.get(f"{bkey}:{wk}")
                if prev is None or rem_frac < prev["remainingFraction"]:
                    flat[f"{bkey}:{wk}"] = {"bkey": bkey, "wk": wk, "remainingFraction": rem_frac, "resetTime": rt}
            for info in flat.values():
                us_windows.setdefault(info["bkey"], {})[info["wk"]] = {
                    "remainingFraction": info["remainingFraction"],
                    "resetTime": info["resetTime"],
                    "source": "ls_status",
                }

    summary_timeout = max(timeout, 4.0) if got_any else timeout
    c_sum, d_sum = http_req("POST", f"{base}/RetrieveUserQuotaSummary", {}, headers=hdrs, timeout=summary_timeout, insecure_loopback=True)
    summary_err = ""
    if c_sum == 200 and isinstance(d_sum, dict):
        parsed = parse_quota_summary(d_sum, source="ls_summary")
        if parsed:
            buckets = parsed
            got_any = True
        else:
            summary_err = "empty_summary"
    else:
        summary_err = str(d_sum.get("error") or f"HTTP {c_sum}")[:120]

    _merge_missing_windows({"buckets": buckets}, us_windows)
    if not got_any or not buckets:
        return None

    return {
        "capturedAt": utc_iso(now),
        "capturedTs": now,
        "googleEmail": email,
        "userTierName": tier_name,
        "buckets": buckets,
        "has7d": _snapshot_has_7d({"buckets": buckets}),
        "summaryHttpCode": c_sum,
        "summaryError": summary_err,
    }


def _candidate_list(data_dir: Path) -> list[tuple[str, int, bool, str]]:
    cands: list[tuple[str, int, bool, str]] = []
    seen: set[tuple[str, int, bool, str]] = set()

    def _add(h: str, p: int, tls: bool, tok: str) -> None:
        if p <= 0 or not tok:
            return
        k = (h, p, tls, tok)
        if k not in seen:
            seen.add(k)
            cands.append(k)

    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_tok = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_tok:
        h, p, tls = _parse_address_env(env_addr)
        if tls is None:
            _add(h, p, False, env_tok)
            _add(h, p, True, env_tok)
        else:
            _add(h, p, tls, env_tok)

    saved = load_json(data_dir / "ls-endpoint.json", {})
    if isinstance(saved, dict) and (time.time() - float(saved.get("updatedAt") or 0.0)) < 21600:
        s_addr = str(saved.get("address") or "").strip()
        s_tok = str(saved.get("csrfToken") or "").strip()
        if s_addr and s_tok:
            h, p, tls = _parse_address_env(s_addr)
            pref = bool(saved.get("useTls")) if tls is None else tls
            _add(h, p, pref, s_tok)
            _add(h, p, not pref, s_tok)

    for h, p, tls, tok in _read_hub_discovery_candidates():
        _add(h, p, tls, tok)
    return cands


def probe_antigravity_ls(
    data_dir: Path,
    force: bool = False,
    max_age_sec: float = 3.0,
    allow_cli_weekly: bool = True,
) -> dict[str, Any] | None:
    if os.environ.get("FQG_DISABLE_LS") == "1":
        return None
    now = time.time()
    snap_path = data_dir / "ls-snapshot.json"
    prev_snap = load_json(snap_path, None)
    if not force and isinstance(prev_snap, dict) and isinstance(prev_snap.get("buckets"), dict):
        if (now - float(prev_snap.get("capturedTs") or 0.0)) < max_age_sec:
            return prev_snap

    def _finalize(snap: dict[str, Any], host: str, port: int, use_tls: bool, tok: str) -> dict[str, Any]:
        # Fill missing 7d via rate-limited CLI fallback, then keep valid cached 7d inside same cycle
        if allow_cli_weekly and not _snapshot_has_7d(snap):
            _merge_missing_windows(snap, _probe_agy_cli_weekly(data_dir))
        if isinstance(prev_snap, dict) and isinstance(prev_snap.get("buckets"), dict):
            prev_email = str(prev_snap.get("googleEmail") or "").strip().lower()
            cur_email = str(snap.get("googleEmail") or "").strip().lower()
            if not prev_email or not cur_email or prev_email == cur_email:
                prev_7d_only = {
                    bk: {"7d": bv["7d"]}
                    for bk, bv in prev_snap["buckets"].items()
                    if isinstance(bv, dict) and isinstance(bv.get("7d"), dict)
                }
                _merge_missing_windows(snap, prev_7d_only)
        atomic_write_json(
            data_dir / "ls-endpoint.json",
            {"address": f"{host}:{port}", "csrfToken": tok, "useTls": bool(use_tls), "updatedAt": now},
        )
        atomic_write_json(snap_path, snap)
        return snap

    for host, port, use_tls, tok in _candidate_list(data_dir):
        snap = _query_ls_endpoint(host, port, use_tls, tok, timeout=1.2)
        if snap:
            return _finalize(snap, host, port, use_tls, tok)

    miss_path = data_dir / "ls-miss.json"
    miss = load_json(miss_path, {})
    if not force and isinstance(miss, dict) and (now - float(miss.get("ts") or 0.0)) < 20.0:
        return prev_snap if isinstance(prev_snap, dict) else None

    if os.environ.get("FQG_DISABLE_PROC_DISCOVERY") != "1":
        for host, port, use_tls, tok in _discover_process_candidates():
            snap = _query_ls_endpoint(host, port, use_tls, tok, timeout=1.2)
            if snap:
                return _finalize(snap, host, port, use_tls, tok)

    atomic_write_json(miss_path, {"ts": now})
    return None
