#!/usr/bin/env python3
"""Antigravity lifecycle hook for Family Quota Guard.

Supports:
  - pre_invocation  (PreInvocation)
  - post_invocation (PostInvocation)
  - stop            (Stop)
  - pre_tool_use    (PreToolUse for invoke_subagent)

Always outputs valid strict protojson on stdout and exits 0.
"""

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

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)
PLUGIN_DATA = Path(os.environ.get("PLUGIN_DATA") or (PLUGIN_ROOT / "data"))

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.quota_core import (  # noqa: E402
    classify_bucket,
    evaluate_policy,
    is_heavy_model,
    scan_transcripts_incremental,
)

EXHAUSTED_KEYWORDS = (
    "quota",
    "rate limit",
    "rate_limit",
    "exhausted",
    "429",
    "limit reached",
    "resource_exhausted",
    "too many requests",
)


def _data_dir() -> Path:
    PLUGIN_DATA.mkdir(parents=True, exist_ok=True)
    return PLUGIN_DATA


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _load_config() -> dict[str, Any]:
    cfg_path = _data_dir() / "client-config.json"
    if not cfg_path.is_file():
        fallback = PLUGIN_ROOT / "data" / "client-config.json"
        if fallback.is_file():
            cfg_path = fallback
    cfg = _load_json(cfg_path, {})
    return cfg if isinstance(cfg, dict) else {}


def _http_post(url: str, token: str, payload: dict[str, Any], timeout: float = 3.0) -> dict[str, Any] | None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "FamilyQuotaGuard/1.0",
            "X-Account-Token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _sync_and_check(
    cfg: dict[str, Any],
    model_name: str,
    is_subagent_heavy: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ddir = _data_dir()
    scan_path = ddir / "scan-state.json"
    pending_path = ddir / "pending-events.json"
    cache_path = ddir / "state-cache.json"

    scan_state = _load_json(scan_path, {})
    new_events, next_scan_state = scan_transcripts_incremental(scan_state)
    _save_json(scan_path, next_scan_state)

    pending = _load_json(pending_path, [])
    if not isinstance(pending, list):
        pending = []
    if new_events:
        pending.extend(new_events)
        # Bound queue size
        if len(pending) > 2000:
            pending = pending[-2000:]

    server_url = str(cfg.get("serverUrl") or "").rstrip("/")
    account_token = str(cfg.get("accountToken") or "").strip()

    if server_url and account_token:
        resp = _http_post(
            f"{server_url}/api/v1/client/check",
            account_token,
            {
                "events": pending[:400],
                "modelName": model_name,
                "hostname": socket.gethostname(),
                "isSubagentHeavy": is_subagent_heavy,
            },
            timeout=3.0,
        )
        if resp and resp.get("ok"):
            # Clear sent batch
            remaining = pending[400:] if len(pending) > 400 else []
            _save_json(pending_path, remaining)
            _save_json(
                cache_path,
                {
                    "cachedAt": time.time(),
                    "account": resp.get("account"),
                    "defaults": resp.get("defaults"),
                },
            )
            decision = resp.get("decision") or {"action": "allow"}
            return decision, new_events

    # Offline fallback: keep pending events for later sync
    if pending:
        _save_json(pending_path, pending)

    offline_mode = str(cfg.get("offlineBehavior") or "use_cache")
    if not server_url or not account_token:
        # Plugin not yet configured -> fail open silently
        return {"action": "allow"}, new_events

    if offline_mode == "fail_closed":
        return {
            "action": "block",
            "reason": "⛔ Family Quota Guard: сервер контроля лимитов недоступен (режим fail_closed).",
        }, new_events

    if offline_mode == "fail_open":
        return {"action": "allow"}, new_events

    # use_cache
    cached = _load_json(cache_path, {})
    acc = cached.get("account") if isinstance(cached, dict) else None
    if isinstance(acc, dict):
        return evaluate_policy(acc, model_name, is_subagent_heavy), new_events
    return {"action": "allow"}, new_events


def _should_emit_warning(conv_id: str, bucket: str, threshold_bucket: str) -> bool:
    if not conv_id or not threshold_bucket:
        return True
    warn_path = _data_dir() / "warn-state.json"
    state = _load_json(warn_path, {})
    if not isinstance(state, dict):
        state = {}
    key = f"{conv_id}:{bucket}"
    if state.get(key) == threshold_bucket:
        return False
    state[key] = threshold_bucket
    if len(state) > 300:
        # Keep recent entries
        keys = list(state.keys())[-150:]
        state = {k: state[k] for k in keys}
    _save_json(warn_path, state)
    return True


def _report_event(cfg: dict[str, Any], event_type: str, details: dict[str, Any]) -> None:
    server_url = str(cfg.get("serverUrl") or "").rstrip("/")
    account_token = str(cfg.get("accountToken") or "").strip()
    if not server_url or not account_token:
        return
    _http_post(
        f"{server_url}/api/v1/client/report-event",
        account_token,
        {"eventType": event_type, "details": details},
        timeout=1.5,
    )


def handle_pre_invocation(payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    decision, _ = _sync_and_check(cfg, model_name, False)
    action = decision.get("action")

    if action == "block":
        _report_event(
            cfg,
            "block",
            {
                "bucket": decision.get("bucket"),
                "window": decision.get("window"),
                "modelName": model_name,
                "personalPct": decision.get("usedPctOfPersonal"),
            },
        )
        return {
            "injectSteps": [{"errorMessage": {"userMessage": str(decision.get("reason") or "Лимит исчерпан.")}}],
            "terminationBehavior": "terminate",
        }

    if action == "warn":
        tb = str(decision.get("thresholdBucket") or "")
        bucket = str(decision.get("bucket") or "gemini")
        if _should_emit_warning(conv_id, bucket, tb):
            _report_event(
                cfg,
                "warn",
                {
                    "bucket": bucket,
                    "window": decision.get("window"),
                    "modelName": model_name,
                    "personalPct": decision.get("usedPctOfPersonal"),
                },
            )
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": str(decision.get("reason") or "")},
                        }
                    }
                ]
            }

    return {}


def handle_post_invocation(payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    _sync_and_check(cfg, model_name, False)
    return {}


def handle_stop(payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    _sync_and_check(cfg, model_name, False)
    err_text = f"{payload.get('terminationReason') or ''} {payload.get('error') or ''}".lower()
    if any(kw in err_text for kw in EXHAUSTED_KEYWORDS):
        _report_event(
            cfg,
            "quota_exhausted",
            {
                "bucket": classify_bucket(model_name),
                "rawModel": model_name,
                "error": str(payload.get("error") or payload.get("terminationReason") or "")[:240],
            },
        )
    return {}


def handle_pre_tool_use(payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    sub_model = str(args.get("Model") or args.get("model") or payload.get("modelName") or "")
    sub_heavy = is_heavy_model(sub_model)

    cache_path = _data_dir() / "state-cache.json"
    cached = _load_json(cache_path, {})
    acc = cached.get("account") if isinstance(cached, dict) else None
    if not isinstance(acc, dict):
        decision, _ = _sync_and_check(cfg, sub_model, sub_heavy)
    else:
        if not acc.get("blockHeavySubagents", True) and acc.get("enforcementMode") != "hard_block":
            return {"decision": "allow"}
        decision = evaluate_policy(acc, sub_model, sub_heavy)

    if decision.get("action") == "block":
        return {"decision": "deny", "reason": str(decision.get("reason") or "Лимит субагента исчерпан.")}
    return {"decision": "allow"}


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")

    mode = sys.argv[1] if len(sys.argv) > 1 else "pre_invocation"
    try:
        raw = sys.stdin.read().lstrip("\ufeff").strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        cfg = _load_config()
        if mode == "pre_invocation":
            out = handle_pre_invocation(payload, cfg)
        elif mode == "post_invocation":
            out = handle_post_invocation(payload, cfg)
        elif mode == "stop":
            out = handle_stop(payload, cfg)
        elif mode == "pre_tool_use":
            out = handle_pre_tool_use(payload, cfg)
        else:
            out = {}
    except Exception:
        out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
