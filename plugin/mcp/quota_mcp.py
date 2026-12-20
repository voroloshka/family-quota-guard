#!/usr/bin/env python3
"""Family Quota Guard — stdio JSON-RPC 2.0 MCP App Server."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "dist" / "app.html"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import (  # noqa: E402
    _snapshot_has_expired_window,
    http_req_failover,
    load_client_config,
    load_json,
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


def _sync_and_fetch_member(force_ls: bool = False, include_weekly: str = "background") -> dict[str, Any]:
    res = sync_with_server(
        DATA_DIR,
        model_name="",
        is_subagent_heavy=False,
        force_ls=force_ls,
        include_weekly=include_weekly,
        timeout=6.0,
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
        "lastTaskEstimate": res.get("lastTaskEstimate"),
        "device": res.get("device"),
    }


def _resolve_admin_cred(args: dict[str, Any]) -> tuple[str, str]:
    cfg = _load_config()
    server_url = str(cfg.get("serverUrl") or "http://127.0.0.1:8787").rstrip("/")
    cred = str(args.get("adminToken") or cfg.get("adminToken") or "").strip()
    return server_url, cred


def _admin_req(
    method: str,
    path: str,
    args: dict[str, Any],
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    cfg = _load_config()
    if not str(cfg.get("serverUrl") or "").strip():
        cfg["serverUrl"] = "http://127.0.0.1:8787"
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
        "description": "Откалибровать реальные лимиты подписки (Gemini / Claude). По умолчанию (без аргументов или autoFromLs=true) автоматически считывает точные остатки и resetTime напрямую из Antigravity Language Server. Также поддерживает текст /usage или ручные проценты.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "autoFromLs": {"type": "boolean", "description": "Автоматически откалибровать через Antigravity LS (по умолчанию true, если не задан usageText/ручные %)."},
                "usageText": {"type": "string", "description": "Текст /usage или сводка вроде 'Gemini: 72% 3ч 40м, Claude: 95% 4ч 50м'."},
                "bucket": {"type": "string", "enum": ["gemini", "claudeGpt"]},
                "remaining5hPct": {"type": "number", "minimum": 0, "maximum": 100},
                "remaining7dPct": {"type": "number", "minimum": 0, "maximum": 100},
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
        "description": "App-only: save serverUrl, fallbackServers, accountToken, offlineBehavior.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "serverUrl": {"type": "string"},
                "fallbackServers": {
                    "type": ["array", "string"],
                    "items": {"type": "string"},
                },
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
        "name": "admin_set_usage",
        "title": "Admin Set Usage",
        "description": "Manually set used quota (% of total plan) for an account across 5h/7d windows.",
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
    {
        "name": "admin_auto_calibrate_ls",
        "title": "Admin Auto Calibrate LS",
        "description": "App-only: probe local Antigravity Language Server and calibrate subscription limits.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_update_device",
        "title": "Admin Update Device",
        "description": "App-only: enable/disable or rename a device on an account.",
        "inputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "admin_delete_device",
        "title": "Admin Delete Device",
        "description": "App-only: remove a device record from an account.",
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
                "serverInfo": {"name": "family-quota-guard", "version": "3.0.0"},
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
            ls_cached = load_json(DATA_DIR / "ls-snapshot.json", {})
            weekly_ts = float(ls_cached.get("weeklyCapturedTs") or 0.0) if isinstance(ls_cached, dict) else 0.0
            expired = _snapshot_has_expired_window(ls_cached, time.time())
            inc_wk = "sync" if (expired or not weekly_ts or (time.time() - weekly_ts) > 60.0) else "background"
            snap = _sync_and_fetch_member(include_weekly=inc_wk)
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
                    f"Gemini 5ч {g5['personalPct']}% (пул {g5['familyRemainingPct']}% ост., сброс {g5_rst}), "
                    f"7д {g7['personalPct']}% (пул {g7['familyRemainingPct']}% ост., сброс {g7_rst}); "
                    f"Claude/GPT 5ч {c5['personalPct']}% (пул {c5['familyRemainingPct']}% ост.), "
                    f"7д {c7['personalPct']}% (пул {c7['familyRemainingPct']}% ост.). "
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
            has_manual = any(
                k in payload and payload[k] not in (None, "")
                for k in ("usageText", "remaining5hPct", "remaining7dPct", "reset5hText", "reset7dText", "resetCalibration")
            )
            use_ls = bool(payload.pop("autoFromLs", not has_manual))
            if use_ls and not has_manual:
                ls_snap = probe_antigravity_ls(DATA_DIR, force=True, include_weekly="sync", allow_cli_without_ls=True)
                if not ls_snap:
                    _reply(
                        req_id,
                        _tool_ok(
                            "Не удалось получить данные от локального Antigravity Language Server (нет ANTIGRAVITY_LS_ADDRESS / сессия недоступна). Можно выполнить ручную калибровку по /usage.",
                            {"ok": False, "error": "LS unavailable"},
                        ),
                    )
                    return
                payload = {"lsSnapshot": ls_snap}

            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, payload)
            if code != 200 or not resp.get("ok"):
                _reply(req_id, _tool_ok(f"Ошибка калибровки: {resp.get('error', f'HTTP {code}')}", {"ok": False, **resp}))
                return
            ov = resp.get("overview") or {}
            sub = ov.get("subscription") or resp.get("subscription") or {}
            g = sub.get("gemini") or {}
            c = sub.get("claudeGpt") or {}
            results = sub.get("lastCalibrationResult") or []
            res_str = ", ".join(
                f"{r.get('bucket', '')}:{r.get('window')}: метод={r.get('method')}, лимит={r.get('newLimit')}u, смещение={r.get('baselineOffset')}u, точность={r.get('confidence')}%"
                for r in results
            )
            summary = (
                f"Калибровка выполнена ({res_str or 'обновлено'}). "
                f"Gemini: 5ч={g.get('limit5h')}u (точность {g.get('confidence5h', 0)}%, ост. {g.get('live5hRemainingPct', '—')}%), "
                f"7д={g.get('limit7d')}u (точность {g.get('confidence7d', 0)}%, ост. {g.get('live7dRemainingPct', '—')}%); "
                f"Claude/GPT: 5ч={c.get('limit5h')}u (точность {c.get('confidence5h', 0)}%, ост. {c.get('live5hRemainingPct', '—')}%), "
                f"7д={c.get('limit7d')}u (точность {c.get('confidence7d', 0)}%, ост. {c.get('live7dRemainingPct', '—')}%)."
            )
            _reply(req_id, _tool_ok(summary, {"ok": True, "subscription": sub}))
            return

        if name == "get_member_snapshot":
            _reply(req_id, _tool_ok("ok", _sync_and_fetch_member(include_weekly="background")))
            return

        if name == "save_client_config":
            cfg = _load_config()
            if "serverUrl" in args and str(args["serverUrl"]).strip():
                cfg["serverUrl"] = str(args["serverUrl"]).strip().rstrip("/")
            if "fallbackServers" in args:
                raw_fb = args["fallbackServers"]
                if isinstance(raw_fb, str):
                    items = [p.strip() for p in raw_fb.replace(";", "\n").replace(",", "\n").splitlines()]
                elif isinstance(raw_fb, list):
                    items = [str(p).strip() for p in raw_fb]
                else:
                    items = []
                existing_meta: dict[str, dict[str, Any]] = {}
                for old in cfg.get("fallbackServers") or []:
                    if isinstance(old, dict) and old.get("serverUrl"):
                        existing_meta[str(old["serverUrl"]).strip().rstrip("/")] = old
                primary_u = str(cfg.get("serverUrl") or "").strip().rstrip("/")
                seen_fb: set[str] = set()
                new_fb: list[dict[str, Any]] = []
                for item in items:
                    u = item.rstrip("/")
                    if not u or u == primary_u or u in seen_fb:
                        continue
                    seen_fb.add(u)
                    entry: dict[str, Any] = {"serverUrl": u}
                    prev = existing_meta.get(u)
                    if prev:
                        if prev.get("accountToken"):
                            entry["accountToken"] = str(prev["accountToken"])
                        if prev.get("adminToken"):
                            entry["adminToken"] = str(prev["adminToken"])
                    new_fb.append(entry)
                cfg["fallbackServers"] = new_fb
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
            code, resp = _admin_req("POST", "/api/v1/admin/verify", args, {})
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
            code, resp = _admin_req("GET", "/api/v1/admin/overview", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_create_account":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/accounts", args, payload)
            _reply(req_id, _tool_ok("ok" if code in (200, 201) else "err", {"ok": code in (200, 201), **resp}))
            return

        if name == "admin_update_account":
            acc_id = str(args.get("accountId") or "")
            payload = {k: v for k, v in args.items() if k not in ("adminToken", "accountId")}
            code, resp = _admin_req("PATCH", f"/api/v1/admin/accounts/{acc_id}", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_delete_account":
            acc_id = str(args.get("accountId") or "")
            code, resp = _admin_req("DELETE", f"/api/v1/admin/accounts/{acc_id}", args)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_rotate_token":
            acc_id = str(args.get("accountId") or "")
            code, resp = _admin_req("POST", f"/api/v1/admin/accounts/{acc_id}/rotate-token", args, {})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_reset_usage":
            acc_id = str(args.get("accountId") or "")
            payload = {"bucket": args.get("bucket", "both")}
            code, resp = _admin_req("POST", f"/api/v1/admin/accounts/{acc_id}/reset-usage", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_set_usage":
            acc_id = str(args.get("accountId") or "")
            payload = {
                k: args[k]
                for k in ("gemini5hPlanPct", "gemini7dPlanPct", "claude5hPlanPct", "claude7dPlanPct")
                if k in args
            }
            code, resp = _admin_req("POST", f"/api/v1/admin/accounts/{acc_id}/set-usage", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_update_subscription":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("PATCH", "/api/v1/admin/subscription", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_calibrate":
            payload = {k: v for k, v in args.items() if k != "adminToken"}
            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_auto_calibrate_ls":
            ls_snap = probe_antigravity_ls(DATA_DIR, force=True, include_weekly="sync", allow_cli_without_ls=True)
            if not ls_snap:
                _reply(
                    req_id,
                    _tool_ok(
                        "ls_unavailable",
                        {
                            "ok": False,
                            "error": "Antigravity LS недоступен из процесса MCP. Запустите команду синхронизации в чате или выполните один запрос в IDE.",
                        },
                    ),
                )
                return
            code, resp = _admin_req("POST", "/api/v1/admin/calibrate", args, {"lsSnapshot": ls_snap})
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, "lsSnapshot": ls_snap, **resp}))
            return

        if name == "admin_update_device":
            acc_id = str(args.get("accountId") or "")
            dev_id = str(args.get("deviceId") or "")
            payload = {k: v for k, v in args.items() if k not in ("adminToken", "accountId", "deviceId")}
            code, resp = _admin_req("PATCH", f"/api/v1/admin/accounts/{acc_id}/devices/{dev_id}", args, payload)
            _reply(req_id, _tool_ok("ok" if code == 200 else "err", {"ok": code == 200, **resp}))
            return

        if name == "admin_delete_device":
            acc_id = str(args.get("accountId") or "")
            dev_id = str(args.get("deviceId") or "")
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
