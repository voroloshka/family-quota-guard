#!/usr/bin/env python3
"""Family Quota Guard v4.0 — stdio JSON-RPC 2.0 MCP App Server."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "dist" / "app.html"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import (  # noqa: E402
    DEFAULT_BACKUP_URL,
    DEFAULT_PRIMARY_URL,
    PLUGIN_VERSION,
    http_req_failover,
    load_client_config,
    login_with_password,
    logout_client,
    probe_antigravity_ls,
    resolve_data_dir,
    save_client_config,
    sync_with_server,
)
from shared.quota_core import format_duration_ru  # noqa: E402

APP_URI = "ui://family-quota-guard/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
DATA_DIR = resolve_data_dir(sys.argv)


def _load_config() -> dict[str, Any]:
    return load_client_config(DATA_DIR)


def _save_config(cfg: dict[str, Any]) -> None:
    save_client_config(DATA_DIR, cfg)


def _sync_and_fetch_member(force_ls: bool = False) -> dict[str, Any]:
    res = sync_with_server(
        DATA_DIR,
        model_name="",
        is_subagent_heavy=False,
        force_ls=force_ls,
        is_turn_sync=False,
        timeout=6.0,
        allow_cli_weekly=force_ls,
    )
    return {
        "generatedAt": res.get("generatedAt"),
        "online": res.get("online"),
        "authError": res.get("authError"),
        "configured": res.get("configured"),
        "serverError": res.get("serverError"),
        "connection": res.get("connection"),
        "account": res.get("account"),
        "lsSnapshot": res.get("lsSnapshot"),
        "device": res.get("device"),
        "updateStatus": res.get("updateStatus"),
    }


def _admin_req(
    method: str,
    path: str,
    args: dict[str, Any],
    payload: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    cfg = _load_config()
    if not str(cfg.get("serverUrl") or "").strip():
        cfg["serverUrl"] = DEFAULT_PRIMARY_URL
    code, resp, _ = http_req_failover(
        cfg,
        method,
        path,
        payload,
        auth_mode="admin",
        admin_override=str(args.get("adminToken") or "").strip(),
        timeout=timeout,
        data_dir=DATA_DIR,
    )
    return code, resp


def _read_ui_html() -> str:
    if UI_HTML_PATH.is_file():
        return UI_HTML_PATH.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h3>Family Quota Guard UI bundle not found.</h3></body></html>"


TOOLS_SPEC = [
    {
        "name": "open_quota_guard",
        "title": "Family Quota Guard",
        "description": "Открыть панель контроля семейных лимитов Google AI Ultra напрямую по данным Google (5ч и 7д для Gemini и Claude/GPT), вход по логину и паролю, админ-панель и миграция на ВМ.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab": {
                    "type": "string",
                    "enum": ["member", "admin", "setup"],
                    "description": "Начальная вкладка: member, admin или setup.",
                }
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Family Quota Guard"},
                    {"type": "global", "title": "Family Quota Guard"},
                ]
            },
        },
    },
    {
        "name": "calibrate_quota",
        "title": "Sync Quota From Google",
        "description": "Считать актуальные 5ч/7д проценты напрямую из локального Antigravity Language Server и отправить на сервер (либо задать вручную по тексту /usage).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "autoFromLs": {"type": "boolean"},
                "usageText": {"type": "string"},
                "bucket": {"type": "string", "enum": ["gemini", "claudeGpt"]},
                "remaining5hPct": {"type": "number", "minimum": 0, "maximum": 100},
                "remaining7dPct": {"type": "number", "minimum": 0, "maximum": 100},
                "reset5hText": {"type": "string"},
                "reset7dText": {"type": "string"},
                "resetCalibration": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "client_login",
        "title": "Client Login",
        "description": "App-only: login with login + password and store session token locally.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "login": {"type": "string"},
                "password": {"type": "string"},
                "serverUrl": {"type": "string"},
                "backupServerUrl": {"type": "string"},
            },
            "required": ["login", "password"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "client_logout",
        "title": "Client Logout",
        "description": "App-only: clear stored credentials from this PC.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_member_snapshot",
        "title": "Get Member Snapshot",
        "description": "App-only: read live Google LS quota and sync with server.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "save_client_config",
        "title": "Save Client Config",
        "description": "App-only: update serverUrl, backupServerUrl, offlineBehavior, autoUpdate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "serverUrl": {"type": "string"},
                "backupServerUrl": {"type": "string"},
                "offlineBehavior": {"type": "string", "enum": ["use_cache", "fail_closed", "fail_open"]},
                "autoUpdate": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "check_and_apply_update",
        "title": "Check And Apply Plugin Update",
        "description": "App-only: download, SHA-256 verify, and apply pending remote plugin update.",
        "inputSchema": {
            "type": "object",
            "properties": {"force": {"type": "boolean"}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_publish_plugin_update",
        "title": "Admin Publish Plugin Update",
        "description": "App-only: fetch latest GitHub release + SHA-256 and broadcast update to all clients.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "adminToken": {"type": "string"},
                "enabled": {"type": "boolean"},
            },
            "additionalProperties": True,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_auth",
        "title": "Admin Authenticate",
        "description": "App-only: verify admin session or login with admin login + password.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "login": {"type": "string"},
                "password": {"type": "string"},
                "adminToken": {"type": "string"},
                "logout": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_get_overview",
        "title": "Admin Overview",
        "description": "App-only: fetch full family overview.",
        "inputSchema": {"type": "object", "properties": {"adminToken": {"type": "string"}}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_create_account",
        "title": "Admin Create Account",
        "description": "App-only: create a new family member with login and password.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_update_account",
        "title": "Admin Update Account",
        "description": "App-only: update member login, password, quotas, mode, or status.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_delete_account",
        "title": "Admin Delete Account",
        "description": "App-only: delete a family member account.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_reset_usage",
        "title": "Admin Reset Usage",
        "description": "App-only: reset usage counter for one account.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_set_usage",
        "title": "Admin Set Usage",
        "description": "Manually set used quota (% of total Google plan) for an account across 5h/7d windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "adminToken": {"type": "string"},
                "accountId": {"type": "string"},
                "gemini5hPlanPct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                "gemini7dPlanPct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                "claude5hPlanPct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                "claude7dPlanPct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
            },
            "required": ["accountId"],
            "additionalProperties": True,
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "admin_update_subscription",
        "title": "Admin Update Subscription",
        "description": "App-only: update subscription plan or defaults.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_update_cluster",
        "title": "Admin Update Cluster",
        "description": "App-only: configure backupServerUrl, backupSyncSecret, redirectServerUrl, and optionally mirror now.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_export_bundle",
        "title": "Admin Export Bundle",
        "description": "App-only: export full server state bundle JSON.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_import_bundle",
        "title": "Admin Import Bundle",
        "description": "App-only: import state bundle JSON.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_pull_from_server",
        "title": "Admin Pull From Server",
        "description": "App-only: migrate full state from another server.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_calibrate",
        "title": "Admin Calibrate",
        "description": "App-only: sync manual Google remaining % or /usage text.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_auto_calibrate_ls",
        "title": "Admin Sync Local LS",
        "description": "App-only: read local Antigravity Language Server and push to server.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_update_device",
        "title": "Admin Update Device",
        "description": "App-only: pause/enable or rename a device.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_delete_device",
        "title": "Admin Delete Device",
        "description": "App-only: remove a device record.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _reply(req_id: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _tool_ok(text: str, structured: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "structuredContent": structured}


def handle_message(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return

    if method == "initialize":
        _reply(
            req_id,
            {
                "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "family-quota-guard", "version": PLUGIN_VERSION},
            },
        )
        return

    if method == "ping":
        _reply(req_id, {})
        return

    if method == "tools/list":
        _reply(req_id, {"tools": TOOLS_SPEC})
        return

    if method == "resources/list":
        _reply(
            req_id,
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Family Quota Guard UI",
                        "description": "Direct Google quota dashboard & Admin panel (v4.0).",
                        "mimeType": MIME_MCP_APP,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
        return

    if method == "resources/read":
        if params.get("uri") != APP_URI:
            _error(req_id, -32602, f"Unknown resource URI: {params.get('uri')}")
            return
        _reply(
            req_id,
            {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": MIME_MCP_APP,
                        "text": _read_ui_html(),
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
        return

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}

        if name == "open_quota_guard":
            snap = _sync_and_fetch_member(force_ls=True)
            acc = snap.get("account")
            if acc:
                g5 = acc["gemini"]["session5h"]
                g7 = acc["gemini"]["weekly7d"]
                c5 = acc["claudeGpt"]["session5h"]
                c7 = acc["claudeGpt"]["weekly7d"]
                g5_rst = format_duration_ru(g5.get("resetInSec", 0)) if g5.get("resetInSec", 0) > 0 else "—"
                g7_rst = format_duration_ru(g7.get("resetInSec", 0)) if g7.get("resetInSec", 0) > 0 else "—"
                summary = (
                    f"Family Quota Guard ({acc['displayName']}): "
                    f"Gemini 5ч {g5['planPct']}%/{g5['sharePct']}% (пул {g5['familyRemainingPct']}% ост., сброс {g5_rst}), "
                    f"7д {g7['planPct']}%/{g7['sharePct']}% (пул {g7['familyRemainingPct']}% ост., сброс {g7_rst}); "
                    f"Claude/GPT 5ч {c5['planPct']}% (пул {c5['familyRemainingPct']}% ост.), "
                    f"7д {c7['planPct']}% (пул {c7['familyRemainingPct']}% ост.). "
                    f"Режим: {acc['enforcementMode']}."
                )
            else:
                summary = f"Family Quota Guard: {snap.get('serverError') or 'войдите по логину и паролю во вкладке Подключение'}."
            _reply(req_id, _tool_ok(summary, snap))
            return

        if name == "client_login":
            res = login_with_password(
                DATA_DIR,
                str(args.get("serverUrl") or ""),
                str(args.get("backupServerUrl") or ""),
                str(args.get("login") or ""),
                str(args.get("password") or ""),
            )
            if not res.get("ok"):
                _reply(req_id, _tool_ok(res.get("error", "Ошибка входа"), res))
                return
            snap = _sync_and_fetch_member(force_ls=True)
            _reply(req_id, _tool_ok("Выполнен вход", {"ok": True, "isAdmin": res.get("isAdmin"), "overview": res.get("overview"), "snapshot": snap}))
            return

        if name == "client_logout":
            logout_client(DATA_DIR)
            _reply(req_id, _tool_ok("Выход выполнен", {"ok": True, "snapshot": _sync_and_fetch_member(force_ls=False)}))
            return

        if name == "get_member_snapshot":
            _reply(req_id, _tool_ok("ok", _sync_and_fetch_member(force_ls=True)))
            return

        if name == "save_client_config":
            cfg = _load_config()
            if "serverUrl" in args and str(args["serverUrl"]).strip():
                cfg["serverUrl"] = str(args["serverUrl"]).strip().rstrip("/")
            if "backupServerUrl" in args:
                bu = str(args["backupServerUrl"] or "").strip().rstrip("/")
                if bu and bu != cfg.get("serverUrl"):
                    cfg["backupServerUrl"] = bu
                else:
                    cfg.pop("backupServerUrl", None)
            if "offlineBehavior" in args:
                cfg["offlineBehavior"] = str(args["offlineBehavior"])
            if "autoUpdate" in args:
                cfg["autoUpdate"] = bool(args["autoUpdate"])
            cfg.pop("fallbackServers", None)
            _save_config(cfg)
            _reply(req_id, _tool_ok("saved", _sync_and_fetch_member(force_ls=False)))
            return

        if name == "check_and_apply_update":
            from shared.updater import apply_update_from_manifest, get_update_status
            from shared.client_sync import load_json
            manifest = load_json(DATA_DIR / "pending-update.json", None)
            if not isinstance(manifest, dict):
                _sync_and_fetch_member(force_ls=False)
                manifest = load_json(DATA_DIR / "pending-update.json", None)
            if not isinstance(manifest, dict):
                _reply(req_id, _tool_ok("Нет опубликованных обновлений на сервере.", {"ok": False, "error": "no_manifest", "updateStatus": get_update_status(DATA_DIR, PLUGIN_ROOT)}))
                return
            upd_res = apply_update_from_manifest(DATA_DIR, PLUGIN_ROOT, manifest, force=bool(args.get("force", True)))
            _reply(req_id, _tool_ok("Обновлено — перезапустите Antigravity" if upd_res.get("updated") else str(upd_res.get("error") or upd_res.get("skipped") or "ok"), {**upd_res, "updateStatus": get_update_status(DATA_DIR, PLUGIN_ROOT)}))
            return

        if name == "admin_publish_plugin_update":
            if "pluginUpdate" in args and isinstance(args["pluginUpdate"], dict):
                code, resp = _admin_req("PATCH", "/api/v1/admin/cluster", args, {"pluginUpdate": args["pluginUpdate"]})
            else:
                code, resp = _admin_req("POST", "/api/v1/admin/plugin-update/from-github", args, {"enabled": bool(args.get("enabled", True))}, timeout=15.0)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "calibrate_quota":
            cfg = _load_config()
            if not str(cfg.get("adminToken") or "").strip():
                _reply(req_id, _tool_ok("Войдите под администратором в Family Quota Guard.", {"ok": False, "error": "admin_required"}))
                return
            payload = {k: v for k, v in args.items()}
            has_manual = any(payload.get(k) not in (None, "") for k in ("usageText", "remaining5hPct", "remaining7dPct", "resetCalibration"))
            use_ls = bool(payload.pop("autoFromLs", not has_manual))
            if use_ls and not has_manual:
                ls_snap = probe_antigravity_ls(DATA_DIR, force=True, allow_cli_weekly=True)
                if not ls_snap:
                    _reply(req_id, _tool_ok("Локальный Antigravity Language Server не найден.", {"ok": False, "error": "LS unavailable"}))
                    return
                payload = {"lsSnapshot": ls_snap}
            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, payload)
            _reply(req_id, _tool_ok("Калибровка выполнена" if code == 200 else str(resp.get("error")), {"ok": code == 200, **resp}))
            return

        if name == "admin_auth":
            if args.get("logout"):
                cfg = _load_config()
                cfg.pop("adminToken", None)
                _save_config(cfg)
                _reply(req_id, _tool_ok("logged out", {"ok": True, "authenticated": False}))
                return
            if args.get("login") and args.get("password"):
                cfg = _load_config()
                res = login_with_password(
                    DATA_DIR,
                    str(cfg.get("serverUrl") or DEFAULT_PRIMARY_URL),
                    str(cfg.get("backupServerUrl") or DEFAULT_BACKUP_URL),
                    str(args["login"]),
                    str(args["password"]),
                )
                if res.get("ok") and res.get("isAdmin"):
                    _reply(req_id, _tool_ok("authenticated", {"ok": True, "authenticated": True, "overview": res.get("overview")}))
                else:
                    _reply(req_id, _tool_ok("auth failed", {"ok": False, "authenticated": False, "error": res.get("error") or "Нет прав администратора"}))
                return
            code, resp = _admin_req("POST", "/api/v1/admin/verify", args, {})
            if code == 200 and resp.get("ok"):
                _reply(req_id, _tool_ok("authenticated", {"ok": True, "authenticated": True, "overview": resp.get("overview")}))
            else:
                _reply(req_id, _tool_ok("auth failed", {"ok": False, "authenticated": False, "error": resp.get("error", "Требуется вход администратора")}))
            return

        if name == "admin_get_overview":
            code, resp = _admin_req("GET", "/api/v1/admin/overview", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_create_account":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/accounts", args, payload)
            _reply(req_id, _tool_ok("ok" if code in (200, 201) else "err", {"ok": code in (200, 201), **resp}))
            return

        if name == "admin_update_account":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            payload = {k: v for k, v in args.items() if k not in ("adminToken", "accountId")}
            code, resp = _admin_req("PATCH", f"/api/v1/admin/accounts/{acc_id}", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_delete_account":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            code, resp = _admin_req("DELETE", f"/api/v1/admin/accounts/{acc_id}", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_reset_usage":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            code, resp = _admin_req("POST", f"/api/v1/admin/accounts/{acc_id}/reset-usage", args, {"bucket": args.get("bucket", "both")})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_set_usage":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            payload = {k: args[k] for k in ("gemini5hPlanPct", "gemini7dPlanPct", "claude5hPlanPct", "claude7dPlanPct", "rebalance") if k in args}
            code, resp = _admin_req("POST", f"/api/v1/admin/accounts/{acc_id}/set-usage", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_update_subscription":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("PATCH", "/api/v1/admin/subscription", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_update_cluster":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("PATCH", "/api/v1/admin/cluster", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_export_bundle":
            code, resp = _admin_req("GET", "/api/v1/admin/state-bundle", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_import_bundle":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/state-bundle", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_pull_from_server":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/pull-from-server", args, payload, timeout=15.0)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_calibrate":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_auto_calibrate_ls":
            ls_snap = probe_antigravity_ls(DATA_DIR, force=True, allow_cli_weekly=True)
            if not ls_snap:
                _reply(req_id, _tool_ok("ls_unavailable", {"ok": False, "error": "Локальный Antigravity LS не найден. Убедитесь, что Antigravity открыт."}))
                return
            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, {"lsSnapshot": ls_snap})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, "lsSnapshot": ls_snap, **resp}))
            return

        if name == "admin_update_device":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            dev_id = quote(str(args.get("deviceId") or ""), safe="")
            payload = {k: v for k, v in args.items() if k not in ("adminToken", "accountId", "deviceId")}
            code, resp = _admin_req("PATCH", f"/api/v1/admin/accounts/{acc_id}/devices/{dev_id}", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_delete_device":
            acc_id = quote(str(args.get("accountId") or ""), safe="")
            dev_id = quote(str(args.get("deviceId") or ""), safe="")
            code, resp = _admin_req("DELETE", f"/api/v1/admin/accounts/{acc_id}/devices/{dev_id}", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        _error(req_id, -32602, f"Unknown tool: {name}")
        return

    _error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            handle_message(msg)
        except Exception as exc:
            req_id = msg.get("id") if isinstance(msg, dict) else None
            if req_id is not None:
                _error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
