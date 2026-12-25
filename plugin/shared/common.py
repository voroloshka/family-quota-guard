#!/usr/bin/env python3
"""Family Quota Guard v5.0 — shared stdlib utilities, config, and model helpers."""

from __future__ import annotations

import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLUGIN_VERSION = "5.0.1"
DEFAULT_SERVER_URL = "https://family-quota-guard.bc1aude4mee.workers.dev"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent

WINDOW_5H_SEC = 5 * 3600
BUCKETS = ("gemini", "claudeGpt")
WINDOWS = ("5h", "7d")

CLAUDE_GPT_KEYWORDS = (
    "claude",
    "opus",
    "sonnet",
    "haiku",
    "gpt",
    "o1",
    "o3",
    "o4",
    "openai",
    "anthropic",
    "3p",
)
LIGHT_MODEL_KEYWORDS = ("helium", "hydrogen", "flash", "haiku")
HEAVY_MODEL_KEYWORDS = (
    "neon",
    "carbon",
    "argon",
    "pro",
    "orchestrator",
    "opus",
    "sonnet",
    "claude",
    "ultra",
    "max",
    "high",
    "gpt",
    "o1",
    "o3",
    "o4",
)

_UNVERIFIED_SSL = ssl.create_default_context()
_UNVERIFIED_SSL.check_hostname = False
_UNVERIFIED_SSL.verify_mode = ssl.CERT_NONE


def utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_ts(raw: Any) -> float:
    if not raw:
        return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def clean_reset_iso(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, dict):
        secs_raw = raw.get("seconds")
        if secs_raw is not None:
            try:
                secs = float(secs_raw) + float(raw.get("nanos") or 0.0) / 1e9
                if secs > 0.0:
                    return clean_reset_iso(utc_iso(secs))
            except (TypeError, ValueError):
                pass
        return ""
    s = str(raw).strip()
    if not s or s.startswith("1970-"):
        return ""
    return s


def is_cycle_expired(reset_iso: str | None, now_ts: float | None = None) -> bool:
    s = clean_reset_iso(reset_iso)
    if not s:
        return False
    cur = time.time() if now_ts is None else float(now_ts)
    ts = parse_iso_ts(s)
    return 0.0 < ts <= cur


def classify_bucket(raw_model: str) -> str:
    low = (raw_model or "").lower()
    if any(kw in low for kw in CLAUDE_GPT_KEYWORDS):
        return "claudeGpt"
    return "gemini"


def is_heavy_model(raw_model: str) -> bool:
    low = (raw_model or "").lower()
    if not low:
        return False
    if "orchestrator" in low:
        return True
    if any(kw in low for kw in LIGHT_MODEL_KEYWORDS):
        return False
    return any(kw in low for kw in HEAVY_MODEL_KEYWORDS)


def resolve_data_dir(argv: list[str] | None = None) -> Path:
    args = argv or sys.argv
    for a in args[1:]:
        if a.startswith("--data-dir="):
            p = a.split("=", 1)[1].strip().strip('"')
            if p:
                out = Path(p)
                out.mkdir(parents=True, exist_ok=True)
                return out
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        out = Path(env_dir)
        out.mkdir(parents=True, exist_ok=True)
        return out
    env_fqg = os.environ.get("FQG_DATA_DIR", "").strip()
    if env_fqg:
        out = Path(env_fqg)
        out.mkdir(parents=True, exist_ok=True)
        return out
    home_default = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "family-quota-guard"
    home_default.mkdir(parents=True, exist_ok=True)
    return home_default


def load_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.03 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _config_paths(data_dir: Path) -> list[Path]:
    paths = [data_dir / "client-config.json"]
    root_data = PLUGIN_ROOT / "data" / "client-config.json"
    try:
        if root_data.resolve() != paths[0].resolve():
            paths.append(root_data)
    except OSError:
        paths.append(root_data)
    return paths


def load_client_config(data_dir: Path) -> dict[str, Any]:
    cands: list[dict[str, Any]] = []
    for p in _config_paths(data_dir):
        obj = load_json(p, None)
        if isinstance(obj, dict):
            cands.append(obj)
    if not cands:
        return {"serverUrl": DEFAULT_SERVER_URL}

    def _score(c: dict[str, Any]) -> tuple[int, float, int]:
        return (
            1 if str(c.get("accountToken") or "").strip() else 0,
            float(c.get("updatedAtTs") or 0.0),
            1 if str(c.get("adminToken") or "").strip() else 0,
        )

    best = dict(max(cands, key=_score))
    if not str(best.get("serverUrl") or "").strip():
        best["serverUrl"] = DEFAULT_SERVER_URL
    return best


def save_client_config(data_dir: Path, cfg: dict[str, Any]) -> None:
    out = dict(cfg)
    out["updatedAtTs"] = time.time()
    if not str(out.get("serverUrl") or "").strip():
        out["serverUrl"] = DEFAULT_SERVER_URL
    for p in _config_paths(data_dir):
        try:
            atomic_write_json(p, out)
        except OSError:
            pass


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


def silent_subprocess_kwargs() -> dict[str, Any]:
    """Return kwargs that suppress CMD/PowerShell window flashes on Windows."""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {
        "creationflags": 0x08000000,  # CREATE_NO_WINDOW
        "startupinfo": si,
    }


def detached_popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        return {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "creationflags": 0x08000000 | 0x00000200 | 0x00000008,  # NO_WINDOW | NEW_GROUP | DETACHED
            "startupinfo": si,
        }
    return {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "start_new_session": True,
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
    req_headers = {
        "Content-Type": "application/json",
        "User-Agent": f"FamilyQuotaGuard/{PLUGIN_VERSION}",
    }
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
