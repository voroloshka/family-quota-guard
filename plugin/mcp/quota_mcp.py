#!/usr/bin/env python3
"""Family Quota Guard v5.0 — stdio JSON-RPC 2.0 MCP App Server."""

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
    DEFAULT_SERVER_URL,
    PLUGIN_VERSION,
    admin_http_req,
    force_sync_now,
    get_local_ui_state,
    load_client_config,
    login_with_credentials,
    logout_client,
    resolve_data_dir,
    save_client_config,
)
from shared.sync_daemon import start_daemon_thread  # noqa: E402

APP_URI = "ui://family-quota-guard/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
DATA_DIR = resolve_data_dir(sys.argv)


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _reply(req_id: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _tool_ok(text: str, structured: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
    }


def _read_ui_html() -> str:
    if UI_HTML_PATH.is_file():
        return UI_HTML_PATH.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h3>Family Quota Guard UI not built.</h3></body></html>"


TOOLS_SPEC = [
    {
        "name": "open_quota_guard",
        "title": "Family Quota Guard",
        "description": "Открыть панель Family Quota Guard v5.0: точное зеркало квот Google Agy (5ч и 7д), цветная шкала семьи, вход по коду FQG-XXXX и администрирование.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab": {"type": "string", "enum": ["member", "admin", "setup"]},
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
        "title": "Sync Quota From Agy",
        "description": "Принудительно считать остаток квот (5ч и 7д) напрямую из локального Antigravity LS и отправить на сервер Family Quota Hub.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_live_state",
        "title": "Get Local Live State",
        "description": "App-only: read local-state.json & daemon status instantaneously (0 Cloudflare requests).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "force_ls_sync",
        "title": "Force LS Sync",
        "description": "App-only: probe local Agy LS and push immediate calibration to Hub.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "client_login",
        "title": "Client Login",
        "description": "App-only: sign in by inviteCode or login+password.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inviteCode": {"type": "string"},
                "login": {"type": "string"},
                "password": {"type": "string"},
                "serverUrl": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "client_logout",
        "title": "Client Logout",
        "description": "App-only: clear local session credentials.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "set_client_prefs",
        "title": "Set Client Prefs",
        "description": "App-only: update serverUrl, deviceName, or offlineBehavior.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "serverUrl": {"type": "string"},
                "deviceName": {"type": "string"},
                "offlineBehavior": {"type": "string", "enum": ["use_cache", "fail_open", "fail_closed"]},
                "autoUpdate": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_action",
        "title": "Admin Action",
        "description": "App-only: perform authenticated v5 admin actions (overview, save_account, delete_account, equalize, distribute, settings).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "payload": {"type": "object"},
                "accountId": {"type": "string"},
                "adminToken": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def _handle_admin_action(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "")
    payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}
    adm_override = str(args.get("adminToken") or "").strip()

    if action == "overview":
        code, resp = admin_http_req(DATA_DIR, "GET", "/api/v5/admin/overview", admin_override=adm_override)
    elif action == "save_account":
        code, resp = admin_http_req(DATA_DIR, "POST", "/api/v5/admin/accounts", payload, admin_override=adm_override)
    elif action == "delete_account":
        acc_id = quote(str(args.get("accountId") or payload.get("id") or ""), safe="")
        code, resp = admin_http_req(DATA_DIR, "DELETE", f"/api/v5/admin/accounts/{acc_id}", admin_override=adm_override)
    elif action == "equalize":
        code, resp = admin_http_req(DATA_DIR, "POST", "/api/v5/admin/equalize", {}, admin_override=adm_override)
    elif action == "distribute":
        code, resp = admin_http_req(DATA_DIR, "POST", "/api/v5/admin/distribute", payload, admin_override=adm_override)
    elif action == "settings":
        code, resp = admin_http_req(DATA_DIR, "PATCH", "/api/v5/admin/settings", payload, admin_override=adm_override)
    else:
        return {"ok": False, "error": f"Unknown admin action: {action}"}

    return {"ok": code in (200, 201), "statusCode": code, **resp}


def _summarize_state_text(local_ui: dict[str, Any]) -> str:
    st = local_ui.get("state")
    if not isinstance(st, dict) or not isinstance(st.get("pools"), dict):
        return "Family Quota Guard v5.0: ожидание синхронизации с сервером."
    pools = st["pools"]
    parts = ["Family Quota Guard v5.0 (зеркало Agy):"]
    for pk, label in (
        ("gemini_5h", "Gemini 5ч"),
        ("gemini_7d", "Gemini 7д"),
        ("claudeGpt_5h", "Claude/GPT 5ч"),
        ("claudeGpt_7d", "Claude/GPT 7д"),
    ):
        p = pools.get(pk) or {}
        if p.get("hasLive"):
            parts.append(f"- {label}: осталось {p.get('googleRemainingPct', 100)}% (вне плагина: {p.get('unattributedPct', 0)}%)")
    return "\n".join(parts)


def handle_message(msg: dict[str, Any]) -> None:
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        _reply(
            req_id,
            {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "family-quota-guard", "version": PLUGIN_VERSION},
            },
        )
        return
    if method.startswith("notifications/"):
        return
    if method == "ping":
        _reply(req_id, {})
        return
    if method == "resources/list":
        _reply(
            req_id,
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Family Quota Guard UI",
                        "mimeType": MIME_MCP_APP,
                    }
                ]
            },
        )
        return
    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if uri == APP_URI:
            _reply(
                req_id,
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": MIME_MCP_APP,
                            "text": _read_ui_html(),
                        }
                    ]
                },
            )
            return
        _error(req_id, -32002, f"Resource not found: {uri}")
        return
    if method == "tools/list":
        _reply(req_id, {"tools": TOOLS_SPEC})
        return
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}

        if name == "open_quota_guard":
            ui_state = get_local_ui_state(DATA_DIR)
            ui_state["initialTab"] = str(args.get("tab") or "member")
            _reply(req_id, _tool_ok(_summarize_state_text(ui_state), ui_state))
            return
        if name == "get_live_state":
            _reply(req_id, _tool_ok("ok", get_local_ui_state(DATA_DIR)))
            return
        if name in ("force_ls_sync", "calibrate_quota"):
            res = force_sync_now(DATA_DIR)
            ui_state = get_local_ui_state(DATA_DIR)
            ui_state["syncResult"] = res
            txt = _summarize_state_text(ui_state) if res.get("ok") else f"Ошибка синхронизации: {res.get('error')}"
            _reply(req_id, _tool_ok(txt, ui_state))
            return
        if name == "client_login":
            res = login_with_credentials(
                DATA_DIR,
                server_url=str(args.get("serverUrl") or DEFAULT_SERVER_URL),
                invite_code=str(args.get("inviteCode") or ""),
                login=str(args.get("login") or ""),
                password=str(args.get("password") or ""),
            )
            res["ui"] = get_local_ui_state(DATA_DIR)
            _reply(req_id, _tool_ok("ok" if res.get("ok") else "err", res))
            return
        if name == "client_logout":
            logout_client(DATA_DIR)
            _reply(req_id, _tool_ok("ok", {"ok": True, "ui": get_local_ui_state(DATA_DIR)}))
            return
        if name == "set_client_prefs":
            cfg = load_client_config(DATA_DIR)
            for k in ("serverUrl", "deviceName", "offlineBehavior", "autoUpdate"):
                if k in args:
                    cfg[k] = args[k]
            save_client_config(DATA_DIR, cfg)
            _reply(req_id, _tool_ok("ok", {"ok": True, "ui": get_local_ui_state(DATA_DIR)}))
            return
        if name == "admin_action":
            _reply(req_id, _tool_ok("ok", _handle_admin_action(args)))
            return

        _error(req_id, -32602, f"Unknown tool: {name}")
        return

    _error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")

    # Auto-start quiet singleton background sync daemon (exits silently if Sidecar already holds lock)
    try:
        start_daemon_thread(DATA_DIR)
    except Exception:
        pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        try:
            handle_message(msg)
        except Exception as exc:
            req_id = msg.get("id")
            if req_id is not None:
                _error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
