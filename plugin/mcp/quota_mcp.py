#!/usr/bin/env python3
"""Family Quota Guard — stdio JSON-RPC 2.0 MCP App Server."""

from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "dist" / "app.html"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.quota_core import format_duration_ru, scan_transcripts_incremental, utc_iso  # noqa: E402

APP_URI = "ui://family-quota-guard/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"


def _resolve_data_dir(argv: list[str]) -> Path:
    for arg in argv[1:]:
        if arg.startswith("--data-dir="):
            val = arg.split("=", 1)[1].strip()
            if val and "${" not in val:
                return Path(val)
    env_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_data:
        return Path(env_data)
    return PLUGIN_ROOT / "data"


DATA_DIR = _resolve_data_dir(sys.argv)


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_config() -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg_path = DATA_DIR / "client-config.json"
    if not cfg_path.is_file():
        fallback = PLUGIN_ROOT / "data" / "client-config.json"
        if fallback.is_file():
            cfg = _load_json(fallback, {})
            if isinstance(cfg, dict):
                return cfg
    cfg = _load_json(cfg_path, {})
    return cfg if isinstance(cfg, dict) else {}


def _save_config(cfg: dict[str, Any]) -> None:
    _save_json(DATA_DIR / "client-config.json", cfg)


def _http_req(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 6.0,
) -> tuple[int, dict[str, Any]]:
    body = None
    req_headers = {"Content-Type": "application/json", "User-Agent": "FamilyQuotaGuard/1.0"}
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


def _sync_and_fetch_member() -> dict[str, Any]:
    cfg = _load_config()
    server_url = str(cfg.get("serverUrl") or "").rstrip("/")
    account_token = str(cfg.get("accountToken") or "").strip()
    offline_behavior = str(cfg.get("offlineBehavior") or "use_cache")

    scan_path = DATA_DIR / "scan-state.json"
    pending_path = DATA_DIR / "pending-events.json"
    cache_path = DATA_DIR / "state-cache.json"

    scan_state = _load_json(scan_path, {})
    new_events, next_scan_state = scan_transcripts_incremental(scan_state)
    _save_json(scan_path, next_scan_state)

    pending = _load_json(pending_path, [])
    if not isinstance(pending, list):
        pending = []
    if new_events:
        pending.extend(new_events)
        if len(pending) > 2000:
            pending = pending[-2000:]

    online = False
    server_error = ""
    account_data: dict[str, Any] | None = None

    if server_url and account_token:
        code, resp = _http_req(
            "POST",
            f"{server_url}/api/v1/client/check",
            {
                "events": pending[:400],
                "modelName": "",
                "hostname": socket.gethostname(),
            },
            headers={"X-Account-Token": account_token},
            timeout=6.0,
        )
        if code == 200 and resp.get("ok"):
            online = True
            account_data = resp.get("account")
            remaining = pending[400:] if len(pending) > 400 else []
            _save_json(pending_path, remaining)
            _save_json(
                cache_path,
                {
                    "cachedAt": utc_iso(),
                    "account": account_data,
                    "defaults": resp.get("defaults"),
                },
            )
        else:
            if pending:
                _save_json(pending_path, pending)
            server_error = str(resp.get("error") or f"HTTP {code}" if code else "Сервер недоступен")
    else:
        if pending:
            _save_json(pending_path, pending)
        server_error = "Не настроен serverUrl или accountToken"

    if account_data is None:
        cached = _load_json(cache_path, {})
        if isinstance(cached, dict) and isinstance(cached.get("account"), dict):
            account_data = cached["account"]

    return {
        "generatedAt": utc_iso(),
        "online": online,
        "configured": bool(server_url and account_token),
        "serverError": server_error,
        "connection": {
            "serverUrl": server_url,
            "hasAccountToken": bool(account_token),
            "accountTokenPreview": (account_token[:12] + "...") if len(account_token) > 12 else ("***" if account_token else ""),
            "hasStoredAdminToken": bool(str(cfg.get("adminToken") or "").strip()),
            "offlineBehavior": offline_behavior,
            "pendingEvents": len(_load_json(pending_path, []) or []),
        },
        "account": account_data,
    }


def _resolve_admin_cred(args: dict[str, Any]) -> tuple[str, str]:
    cfg = _load_config()
    server_url = str(cfg.get("serverUrl") or "http://127.0.0.1:8787").rstrip("/")
    cred = str(args.get("adminToken") or cfg.get("adminToken") or "").strip()
    return server_url, cred


def _read_ui_html() -> str:
    if UI_HTML_PATH.is_file():
        return UI_HTML_PATH.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h3>Family Quota Guard UI bundle not found.</h3></body></html>"


TOOLS_SPEC = [
    {
        "name": "open_quota_guard",
        "title": "Family Quota Guard",
        "description": "Открыть панель контроля семейных лимитов Google AI Ultra (5x) для Gemini и Claude/GPT, включая счётчик участника, калибровку реальных лимитов и админ-панель.",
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
        "title": "Calibrate Subscription Quota",
        "description": "Откалибровать реальные лимиты подписки (Gemini / Claude) по остатку % и таймерам сброса (например, со скриншота View Usage или вывода /usage). Требует сохранённый adminToken на этом ПК.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "usageText": {"type": "string", "description": "Текст /usage или сводка вроде 'Gemini: 72% 3ч 40м, Claude: 95% 4ч 50м'."},
                "bucket": {"type": "string", "enum": ["gemini", "claudeGpt"]},
                "remaining5hPct": {"type": "number", "minimum": 0, "maximum": 99.9},
                "remaining7dPct": {"type": "number", "minimum": 0, "maximum": 99.9},
                "reset5hText": {"type": "string", "description": "Время до сброса 5ч, напр. '3ч 40м'."},
                "reset7dText": {"type": "string", "description": "Время до сброса 7д, напр. '4д 2ч'."},
                "resetCalibration": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_member_snapshot",
        "title": "Get Member Snapshot",
        "description": "App-only: sync local transcripts and fetch live member quota snapshot.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "save_client_config",
        "title": "Save Client Config",
        "description": "App-only: save serverUrl, accountToken, offlineBehavior.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "serverUrl": {"type": "string"},
                "accountToken": {"type": "string"},
                "offlineBehavior": {"type": "string", "enum": ["use_cache", "fail_closed", "fail_open"]},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_auth",
        "title": "Admin Authenticate",
        "description": "App-only: verify admin token/PIN and optionally remember on this PC.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "adminToken": {"type": "string"},
                "remember": {"type": "boolean"},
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
        "inputSchema": {
            "type": "object",
            "properties": {"adminToken": {"type": "string"}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_create_account",
        "title": "Admin Create Account",
        "description": "App-only: create a new family member account.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_update_account",
        "title": "Admin Update Account",
        "description": "App-only: update family member quotas, mode, or status.",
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
        "name": "admin_rotate_token",
        "title": "Admin Rotate Token",
        "description": "App-only: rotate account token.",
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
        "name": "admin_update_subscription",
        "title": "Admin Update Subscription",
        "description": "App-only: update subscription plan, defaults, or admin PIN.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_calibrate",
        "title": "Admin Calibrate Subscription",
        "description": "App-only: calibrate real subscription limits from remaining % or /usage text.",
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
        client_ver = params.get("protocolVersion") or "2025-03-26"
        _reply(
            req_id,
            {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "family-quota-guard", "version": "1.0.0"},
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
                        "description": "Member quota dashboard and Admin panel for family Ultra 5x limits.",
                        "mimeType": MIME_MCP_APP,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
        return

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            _error(req_id, -32602, f"Unknown resource URI: {uri}")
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
            snap = _sync_and_fetch_member()
            acc = snap.get("account")
            if acc:
                g5 = acc["gemini"]["session5h"]
                c5 = acc["claudeGpt"]["session5h"]
                g_reset = format_duration_ru(g5.get("resetInSec", 0))
                summary = (
                    f"Family Quota Guard ({acc['displayName']}): "
                    f"Gemini 5ч {g5['personalPct']}% от квоты {g5['sharePct']}% (сброс {g_reset}), "
                    f"Claude/GPT 5ч {c5['personalPct']}% от квоты {c5['sharePct']}%. "
                    f"Режим: {acc['enforcementMode']}."
                )
            else:
                summary = f"Family Quota Guard: подключение не завершено ({snap.get('serverError') or 'настройте во вкладке Подключение'})."
            _reply(req_id, _tool_ok(summary, snap))
            return

        if name == "calibrate_quota":
            server_url, cred = _resolve_admin_cred({})
            if not cred:
                _reply(
                    req_id,
                    _tool_ok(
                        "На этом ПК не сохранён Admin Token. Откройте Family Quota Guard -> «Админ-панель», войдите с галочкой «Запомнить на этом ПК», затем повторите калибровку.",
                        {"ok": False, "error": "adminToken not stored locally"},
                    ),
                )
                return
            payload = {k: v for k, v in args.items()}
            code, resp = _http_req("POST", f"{server_url}/api/v1/admin/calibrate", payload, headers={"X-Admin-Token": cred})
            if code != 200 or not resp.get("ok"):
                _reply(req_id, _tool_ok(f"Ошибка калибровки: {resp.get('error', f'HTTP {code}')}", {"ok": False, **resp}))
                return
            ov = resp.get("overview") or {}
            sub = ov.get("subscription") or resp.get("subscription") or {}
            g = sub.get("gemini") or {}
            c = sub.get("claudeGpt") or {}
            results = sub.get("lastCalibrationResult") or []
            res_str = ", ".join(
                f"{r.get('window')}: метод={r.get('method')}, лимит={r.get('newLimit')}u, смещение={r.get('baselineOffset')}u, точность={r.get('confidence')}%"
                for r in results
            )
            summary = (
                f"Калибровка выполнена ({res_str or 'сброс'}). "
                f"Gemini: 5ч={g.get('limit5h')}u (точность {g.get('confidence5h', 0)}%), 7д={g.get('limit7d')}u; "
                f"Claude/GPT: 5ч={c.get('limit5h')}u (точность {c.get('confidence5h', 0)}%), 7д={c.get('limit7d')}u."
            )
            _reply(req_id, _tool_ok(summary, {"ok": True, "subscription": sub}))
            return

        if name == "get_member_snapshot":
            _reply(req_id, _tool_ok("ok", _sync_and_fetch_member()))
            return

        if name == "save_client_config":
            cfg = _load_config()
            if "serverUrl" in args and str(args["serverUrl"]).strip():
                cfg["serverUrl"] = str(args["serverUrl"]).strip().rstrip("/")
            if "accountToken" in args and str(args["accountToken"]).strip():
                cfg["accountToken"] = str(args["accountToken"]).strip()
            if "offlineBehavior" in args:
                cfg["offlineBehavior"] = str(args["offlineBehavior"])
            _save_config(cfg)
            _reply(req_id, _tool_ok("saved", _sync_and_fetch_member()))
            return

        if name == "admin_auth":
            if args.get("logout"):
                cfg = _load_config()
                cfg.pop("adminToken", None)
                _save_config(cfg)
                _reply(req_id, _tool_ok("logged out", {"ok": True, "authenticated": False}))
                return
            server_url, cred = _resolve_admin_cred(args)
            code, resp = _http_req(
                "POST",
                f"{server_url}/api/v1/admin/verify",
                {},
                headers={"X-Admin-Token": cred},
            )
            if code == 200 and resp.get("ok"):
                if args.get("remember") and args.get("adminToken"):
                    cfg = _load_config()
                    cfg["adminToken"] = str(args["adminToken"]).strip()
                    _save_config(cfg)
                _reply(req_id, _tool_ok("authenticated", {"ok": True, "authenticated": True, "overview": resp.get("overview")}))
            else:
                _reply(req_id, _tool_ok("auth failed", {"ok": False, "authenticated": False, "error": resp.get("error", "Неверный токен/PIN")}))
            return

        if name == "admin_get_overview":
            server_url, cred = _resolve_admin_cred(args)
            code, resp = _http_req("GET", f"{server_url}/api/v1/admin/overview", headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_create_account":
            server_url, cred = _resolve_admin_cred(args)
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _http_req("POST", f"{server_url}/api/v1/admin/accounts", payload, headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code in (200, 201) else "err", {"ok": code in (200, 201), **resp}))
            return

        if name == "admin_update_account":
            server_url, cred = _resolve_admin_cred(args)
            acc_id = str(args.get("accountId") or "")
            payload = {k: v for k, v in args.items() if k not in ("adminToken", "accountId")}
            code, resp = _http_req("PATCH", f"{server_url}/api/v1/admin/accounts/{acc_id}", payload, headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_delete_account":
            server_url, cred = _resolve_admin_cred(args)
            acc_id = str(args.get("accountId") or "")
            code, resp = _http_req("DELETE", f"{server_url}/api/v1/admin/accounts/{acc_id}", headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_rotate_token":
            server_url, cred = _resolve_admin_cred(args)
            acc_id = str(args.get("accountId") or "")
            code, resp = _http_req("POST", f"{server_url}/api/v1/admin/accounts/{acc_id}/rotate-token", {}, headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_reset_usage":
            server_url, cred = _resolve_admin_cred(args)
            acc_id = str(args.get("accountId") or "")
            payload = {"bucket": args.get("bucket", "both")}
            code, resp = _http_req("POST", f"{server_url}/api/v1/admin/accounts/{acc_id}/reset-usage", payload, headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_update_subscription":
            server_url, cred = _resolve_admin_cred(args)
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _http_req("PATCH", f"{server_url}/api/v1/admin/subscription", payload, headers={"X-Admin-Token": cred})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_calibrate":
            server_url, cred = _resolve_admin_cred(args)
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _http_req("POST", f"{server_url}/api/v1/admin/calibrate", payload, headers={"X-Admin-Token": cred})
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
