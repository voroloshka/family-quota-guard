#!/usr/bin/env python3
"""Family Quota Guard v5.0 — ultra-fast (<2ms) offline-safe lifecycle hooks.

Guarantees:
- ZERO network requests inside hooks.
- ZERO Antigravity Language Server probes inside hooks.
- Reads pre-computed `policyMatrix` from `local-state.json`.
- Emits turn events (`start` / `step` / `stop`) to `turn-events.jsonl` and pokes
  the singleton background sync daemon over UDP loopback (`127.0.0.1`).
- Strict protojson output shapes only.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.common import (  # noqa: E402
    atomic_write_json,
    classify_bucket,
    is_heavy_model,
    load_client_config,
    load_json,
    resolve_data_dir,
)
from shared.sync_daemon import append_turn_event, ensure_daemon_running  # noqa: E402


def _is_foreign_google_account(data_dir: Path, local_state: dict[str, Any]) -> bool:
    plan = local_state.get("plan") if isinstance(local_state.get("plan"), dict) else {}
    primary_email = str(plan.get("primaryGoogleEmail") or "").strip().lower()
    if not primary_email:
        return False
    ls_snap = load_json(data_dir / "ls-snapshot.json", None)
    if not isinstance(ls_snap, dict):
        return False
    cur_email = str(ls_snap.get("googleEmail") or "").strip().lower()
    if not cur_email:
        return False
    return cur_email != primary_email


def _lookup_policy(local_state: dict[str, Any], model_name: str, is_subagent_heavy: bool) -> dict[str, Any]:
    matrix = local_state.get("policyMatrix")
    if not isinstance(matrix, dict):
        return {"action": "allow"}
    bucket = classify_bucket(model_name)
    heavy = is_heavy_model(model_name) or is_subagent_heavy
    if is_subagent_heavy:
        key = f"{bucket}_heavy_subagent"
    elif heavy:
        key = f"{bucket}_heavy"
    else:
        key = f"{bucket}_light"
    entry = matrix.get(key)
    return entry if isinstance(entry, dict) else {"action": "allow"}


def _should_emit_warning(data_dir: Path, conv_id: str, bucket: str, threshold_bucket: str) -> bool:
    path = data_dir / "warn-state.json"
    st = load_json(path, {})
    if not isinstance(st, dict):
        st = {}
    key = f"{conv_id or 'global'}:{bucket}"
    now = time.time()
    prev = st.get(key)
    if isinstance(prev, dict) and prev.get("tb") == threshold_bucket and (now - float(prev.get("ts") or 0.0)) < 1800.0:
        return False
    st[key] = {"tb": threshold_bucket, "ts": now}
    if len(st) > 60:
        newest = sorted(st.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0.0), reverse=True)[:40]
        st = dict(newest)
    atomic_write_json(path, st)
    return True


def handle_pre_invocation(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    inv_num = int(payload.get("invocationNum") or 0)
    bucket = classify_bucket(model_name)

    ensure_daemon_running(data_dir, PLUGIN_ROOT)

    # Emit start on first model call of a turn, step on tool-result follow-ups
    append_turn_event(
        data_dir,
        {
            "type": "start" if inv_num == 0 else "step",
            "bucket": bucket,
            "modelName": model_name,
            "convId": conv_id,
            "ts": time.time(),
        },
    )

    if not str(cfg.get("accountToken") or "").strip():
        return {}

    local_state = load_json(data_dir / "local-state.json", None)
    if not isinstance(local_state, dict):
        if str(cfg.get("offlineBehavior") or "use_cache") == "fail_closed":
            return {
                "injectSteps": [{"errorMessage": {"userMessage": "⛔ Family Quota Guard: нет кэшированного состояния сервера (fail_closed)."}}],
                "terminationBehavior": "terminate",
            }
        return {}

    if _is_foreign_google_account(data_dir, local_state):
        return {}

    decision = _lookup_policy(local_state, model_name, is_subagent_heavy=False)
    action = str(decision.get("action") or "allow")
    if action == "block":
        return {
            "injectSteps": [{"errorMessage": {"userMessage": str(decision.get("reason") or "Лимит исчерпан.")}}],
            "terminationBehavior": "terminate",
        }
    if action == "warn" and inv_num == 0:
        tb = str(decision.get("thresholdBucket") or "warn")
        if _should_emit_warning(data_dir, conv_id, bucket, tb):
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


def handle_stop(data_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    bucket = classify_bucket(model_name)

    ensure_daemon_running(data_dir, PLUGIN_ROOT)
    append_turn_event(
        data_dir,
        {
            "type": "stop",
            "bucket": bucket,
            "modelName": model_name,
            "convId": conv_id,
            "ts": time.time(),
        },
    )
    return {}


def handle_pre_tool_use(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    if not str(cfg.get("accountToken") or "").strip():
        return {"decision": "allow"}
    local_state = load_json(data_dir / "local-state.json", None)
    if not isinstance(local_state, dict) or _is_foreign_google_account(data_dir, local_state):
        return {"decision": "allow"}

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    sub_model = str(args.get("Model") or args.get("model") or payload.get("modelName") or "")
    if isinstance(args.get("Subagents"), list) and args["Subagents"]:
        first = args["Subagents"][0]
        if isinstance(first, dict) and (not sub_model or sub_model == "inherit"):
            sub_model = str(first.get("Model") or sub_model)
    if sub_model == "inherit":
        sub_model = str(payload.get("modelName") or "")
    sub_heavy = is_heavy_model(sub_model)

    decision = _lookup_policy(local_state, sub_model, is_subagent_heavy=sub_heavy)
    if decision.get("action") == "block":
        return {"decision": "deny", "reason": str(decision.get("reason") or "Тяжёлый субагент заблокирован лимитом.")}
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
        data_dir = resolve_data_dir(sys.argv)
        cfg = load_client_config(data_dir)
        if mode == "pre_invocation":
            out = handle_pre_invocation(data_dir, payload, cfg)
        elif mode == "stop":
            out = handle_stop(data_dir, payload)
        elif mode == "pre_tool_use":
            out = handle_pre_tool_use(data_dir, payload, cfg)
        else:
            out = {}
    except Exception:
        out = {"decision": "allow"} if mode == "pre_tool_use" else {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
