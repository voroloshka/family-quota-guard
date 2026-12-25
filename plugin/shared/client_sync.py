#!/usr/bin/env python3
"""Family Quota Guard v5.0 — thin client facade (zero quota math on client)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from shared.common import (
    DEFAULT_SERVER_URL,
    PLUGIN_ROOT,
    PLUGIN_VERSION,
    atomic_write_json,
    get_or_create_device_info,
    http_req,
    load_client_config,
    load_json,
    resolve_data_dir,
    save_client_config,
    utc_iso,
)
from shared.ls_sensor import probe_antigravity_ls
from shared.sync_daemon import poke_daemon

__all__ = [
    "DEFAULT_SERVER_URL",
    "PLUGIN_ROOT",
    "PLUGIN_VERSION",
    "resolve_data_dir",
    "load_client_config",
    "save_client_config",
    "probe_antigravity_ls",
    "login_with_credentials",
    "logout_client",
    "force_sync_now",
    "sync_with_server",
    "get_local_ui_state",
    "admin_http_req",
]


def login_with_credentials(
    data_dir: Path,
    *,
    server_url: str = "",
    invite_code: str = "",
    login: str = "",
    password: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    cfg = load_client_config(data_dir)
    base = (server_url or cfg.get("serverUrl") or DEFAULT_SERVER_URL).strip().rstrip("/")
    payload: dict[str, Any] = {}
    if invite_code.strip():
        payload["inviteCode"] = invite_code.strip().upper()
    else:
        payload["login"] = login.strip().lower()
        payload["password"] = password

    code, resp = http_req("POST", f"{base}/api/v5/auth/login", payload, timeout=timeout)
    if code != 200 or not resp.get("ok") or not resp.get("sessionToken"):
        return {
            "ok": False,
            "error": str(resp.get("error") or (f"HTTP {code}" if code else "Сервер недоступен")),
        }

    cfg["serverUrl"] = base
    cfg["login"] = str(resp.get("login") or login.strip().lower())
    cfg["accountToken"] = str(resp["sessionToken"])
    cfg["isAdmin"] = bool(resp.get("isAdmin"))
    if cfg["isAdmin"]:
        cfg["adminToken"] = str(resp["sessionToken"])
    else:
        cfg.pop("adminToken", None)
    save_client_config(data_dir, cfg)

    clean = {k: v for k, v in resp.items() if k not in ("sessionToken", "overview")}
    clean["savedAt"] = time.time()
    clean["savedAtIso"] = utc_iso()
    atomic_write_json(data_dir / "local-state.json", clean)
    poke_daemon(data_dir)
    return {
        "ok": True,
        "login": cfg["login"],
        "isAdmin": cfg["isAdmin"],
        "serverUrl": base,
        "state": clean,
        "overview": resp.get("overview"),
    }


def logout_client(data_dir: Path) -> None:
    cfg = load_client_config(data_dir)
    for k in ("accountToken", "adminToken", "isAdmin", "login"):
        cfg.pop(k, None)
    save_client_config(data_dir, cfg)
    for fname in ("local-state.json",):
        try:
            (data_dir / fname).unlink(missing_ok=True)
        except OSError:
            pass
    poke_daemon(data_dir)


def sync_with_server(
    data_dir: Path,
    *,
    force_ls: bool = False,
    force_calibrate: bool = False,
    ls_snapshot: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Perform an immediate one-shot HTTP sync to `/api/v5/client/sync`."""
    cfg = load_client_config(data_dir)
    base = str(cfg.get("serverUrl") or DEFAULT_SERVER_URL).strip().rstrip("/")
    token = str(cfg.get("accountToken") or "").strip()
    dev = get_or_create_device_info(data_dir, cfg)

    if ls_snapshot is None:
        ls_snapshot = probe_antigravity_ls(data_dir, force=force_ls, allow_cli_weekly=True)

    if not token:
        return {"ok": False, "online": False, "error": "Требуется вход", "lsSnapshot": ls_snapshot}

    body: dict[str, Any] = {
        "deviceId": dev["deviceId"],
        "deviceName": dev["deviceName"],
        "hostname": dev["hostname"],
        "platform": dev["platform"],
        "pluginVersion": PLUGIN_VERSION,
        "forceCalibrate": bool(force_calibrate),
    }
    if ls_snapshot:
        body["lsSnapshot"] = ls_snapshot

    code, resp = http_req(
        "POST",
        f"{base}/api/v5/client/sync",
        body,
        headers={"X-Account-Token": token},
        timeout=timeout,
    )
    if code == 200 and resp.get("ok"):
        clean = dict(resp)
        clean["savedAt"] = time.time()
        clean["savedAtIso"] = utc_iso()
        atomic_write_json(data_dir / "local-state.json", clean)
        if isinstance(resp.get("pluginUpdate"), dict) and resp["pluginUpdate"].get("enabled"):
            try:
                from shared.updater import save_pending_update

                save_pending_update(data_dir, resp["pluginUpdate"])
            except Exception:
                pass
        return {"ok": True, "online": True, "state": clean, "lsSnapshot": ls_snapshot}
    return {
        "ok": False,
        "online": False,
        "authError": code == 401,
        "error": str(resp.get("error") or (f"HTTP {code}" if code else "Сервер недоступен")),
        "lsSnapshot": ls_snapshot,
    }


def force_sync_now(data_dir: Path) -> dict[str, Any]:
    res = sync_with_server(data_dir, force_ls=True, force_calibrate=True, timeout=8.0)
    try:
        atomic_write_json(data_dir / "force-sync.flag", {"ts": time.time()})
    except OSError:
        pass
    poke_daemon(data_dir)
    return res


def admin_http_req(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    admin_override: str = "",
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    cfg = load_client_config(data_dir)
    base = str(cfg.get("serverUrl") or DEFAULT_SERVER_URL).strip().rstrip("/")
    tok = (admin_override or str(cfg.get("adminToken") or cfg.get("accountToken") or "")).strip()
    if not tok:
        return 401, {"error": "Требуется вход администратора"}
    rel = path if path.startswith("/") else f"/{path}"
    return http_req(method, f"{base}{rel}", payload, headers={"X-Admin-Token": tok}, timeout=timeout)


def get_local_ui_state(data_dir: Path) -> dict[str, Any]:
    """Read local-state.json + daemon-status.json instantaneously (0 Cloudflare traffic!)."""
    cfg = load_client_config(data_dir)
    dev = get_or_create_device_info(data_dir, cfg)
    state = load_json(data_dir / "local-state.json", None)
    dstat = load_json(data_dir / "daemon-status.json", {})
    ls_snap = load_json(data_dir / "ls-snapshot.json", None)
    try:
        from shared.updater import get_update_status

        upd = get_update_status(data_dir, PLUGIN_ROOT)
    except Exception:
        upd = {"installedVersion": PLUGIN_VERSION, "updateAvailable": False}

    return {
        "generatedAt": utc_iso(),
        "configured": bool(str(cfg.get("accountToken") or "").strip()),
        "connection": {
            "serverUrl": str(cfg.get("serverUrl") or DEFAULT_SERVER_URL),
            "login": str(cfg.get("login") or ""),
            "isAdmin": bool(cfg.get("isAdmin")),
            "pluginVersion": PLUGIN_VERSION,
            "deviceId": dev["deviceId"],
            "deviceName": dev["deviceName"],
            "transport": str(dstat.get("transport") or "starting") if isinstance(dstat, dict) else "starting",
            "wsConnected": bool(dstat.get("wsConnected")) if isinstance(dstat, dict) else False,
            "lsConnected": bool(dstat.get("lsConnected") or ls_snap) if isinstance(dstat, dict) else bool(ls_snap),
            "lastSyncTs": float(dstat.get("lastSyncTs") or 0.0) if isinstance(dstat, dict) else 0.0,
            "lastError": str(dstat.get("lastError") or "") if isinstance(dstat, dict) else "",
        },
        "state": state if isinstance(state, dict) else None,
        "lsSnapshot": ls_snap if isinstance(ls_snap, dict) else None,
        "updateStatus": upd,
    }
