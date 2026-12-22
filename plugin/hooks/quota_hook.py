#!/usr/bin/env python3
"""Antigravity lifecycle hook for Family Quota Guard v4.0.

Zero wasted server calls & 100% direct Google quota:
  - PreInvocation : 100% local (checks cache + local LS, saves pre-turn-ls.json)
  - PreToolUse    : 100% local (checks cache + local LS)
  - PostInvocation: reads exact Google LS delta after EVERY model response & syncs
  - Stop          : reads exact Google LS delta on Stop (deduplicated if 0 delta within 5s)

Always outputs valid strict protojson on stdout and exits 0.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import (  # noqa: E402
    atomic_write_json,
    compute_ls_deltas,
    load_client_config,
    load_json,
    overlay_local_ls_on_account,
    probe_antigravity_ls,
    resolve_data_dir,
    sync_with_server,
)
from shared.quota_core import (  # noqa: E402
    classify_bucket,
    evaluate_policy,
    is_heavy_model,
)

EXHAUSTED_PHRASES = (
    "resource_exhausted",
    "model quota exceeded",
    "quota exceeded for",
    "you have exhausted your capacity",
)


def _should_emit_warning(data_dir: Path, conv_id: str, bucket: str, threshold_bucket: str) -> bool:
    if not conv_id or not threshold_bucket:
        return True
    warn_path = data_dir / "warn-state.json"
    state = load_json(warn_path, {})
    if not isinstance(state, dict):
        state = {}
    key = f"{conv_id}:{bucket}"
    if state.get(key) == threshold_bucket:
        return False
    state[key] = threshold_bucket
    if len(state) > 300:
        state = {k: state[k] for k in list(state.keys())[-150:]}
    atomic_write_json(warn_path, state)
    return True


def _save_pre_turn_snapshot(data_dir: Path, conv_id: str, ls_snap: dict[str, Any] | None) -> None:
    if not isinstance(ls_snap, dict):
        return
    path = data_dir / "pre-turn-ls.json"
    existing = load_json(path, {})
    by_conv = existing.get("byConv") if isinstance(existing, dict) and isinstance(existing.get("byConv"), dict) else {}
    now = time.time()
    entry = {
        "ts": now,
        "convId": conv_id,
        "buckets": ls_snap.get("buckets") or {},
        "googleEmail": ls_snap.get("googleEmail") or "",
    }
    if conv_id:
        by_conv[conv_id] = entry
        if len(by_conv) > 20:
            newest = sorted(
                by_conv.items(),
                key=lambda kv: float((kv[1] or {}).get("ts") or 0.0) if isinstance(kv[1], dict) else 0.0,
                reverse=True,
            )[:20]
            by_conv = dict(newest)
    atomic_write_json(path, {**entry, "byConv": by_conv})


def _load_pre_turn_snapshot(data_dir: Path, conv_id: str) -> dict[str, Any] | None:
    raw = load_json(data_dir / "pre-turn-ls.json", None)
    if not isinstance(raw, dict):
        return None
    if conv_id and isinstance(raw.get("byConv"), dict):
        per_conv = raw["byConv"].get(conv_id)
        if isinstance(per_conv, dict) and isinstance(per_conv.get("buckets"), dict):
            return per_conv
    return raw


def handle_pre_invocation(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")

    # 1. Probe local Google LS silently (<15ms) and store pre-turn baseline
    ls_snap = probe_antigravity_ls(data_dir, force=True)
    _save_pre_turn_snapshot(data_dir, conv_id, ls_snap)

    # 2. 100% local policy check (only sync once if cache file has never been created)
    cache_path = data_dir / "state-cache.json"
    cached = load_json(cache_path, {})
    acc = cached.get("account") if isinstance(cached, dict) else None
    if not isinstance(acc, dict) and cfg.get("serverUrl") and cfg.get("accountToken"):
        res = sync_with_server(data_dir, model_name=model_name, ls_snapshot=ls_snap, is_turn_sync=False, timeout=2.0)
        acc = res.get("account") if isinstance(res.get("account"), dict) else None
    else:
        acc = overlay_local_ls_on_account(acc, ls_snap)

    if not isinstance(acc, dict):
        return {}

    decision = evaluate_policy(acc, model_name, is_subagent_heavy=False)
    action = decision.get("action")
    if action == "block":
        return {
            "injectSteps": [{"errorMessage": {"userMessage": str(decision.get("reason") or "Лимит исчерпан.")}}],
            "terminationBehavior": "terminate",
        }
    if action == "warn":
        tb = str(decision.get("thresholdBucket") or "warn")
        bucket = str(decision.get("bucket") or classify_bucket(model_name))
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


def _sync_after_turn(data_dir: Path, payload: dict[str, Any], *, is_stop: bool) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    bucket = classify_bucket(model_name)

    post_snap = probe_antigravity_ls(data_dir, force=True, allow_cli_weekly=True)
    pre_snap = _load_pre_turn_snapshot(data_dir, conv_id)
    pre_ts = float(pre_snap.get("ts") or 0.0) if isinstance(pre_snap, dict) else 0.0
    deltas, any_nonzero = compute_ls_deltas(pre_snap, post_snap)

    err_text = f"{payload.get('terminationReason') or ''} {payload.get('error') or ''}".lower()
    b_ls = ((post_snap or {}).get("buckets") or {}).get(bucket) or {}
    ls_exhausted = "remainingFraction" in b_ls and float(b_ls.get("remainingFraction", 1.0)) <= 0.002
    phrase_exhausted = any(ph in err_text for ph in EXHAUSTED_PHRASES)
    exhausted_bucket = bucket if (ls_exhausted or phrase_exhausted) else ""

    if not any_nonzero and not exhausted_bucket:
        meta = load_json(data_dir / "last-sync-meta.json", {})
        dedup_sec = 5.0 if is_stop else 3.0
        if isinstance(meta, dict) and (time.time() - float(meta.get("ts") or 0.0)) < dedup_sec:
            return {}

    sync_res = sync_with_server(
        data_dir,
        model_name=model_name,
        is_subagent_heavy=False,
        is_turn_sync=True,
        client_deltas=deltas,
        client_pre_ts=pre_ts,
        exhausted_bucket=exhausted_bucket,
        ls_snapshot=post_snap,
        timeout=3.5,
    )
    # Only advance baseline once server acknowledged the sync; on timeout/offline keep baseline so delta is retried
    if isinstance(sync_res, dict) and sync_res.get("online"):
        _save_pre_turn_snapshot(data_dir, conv_id, post_snap)
        if is_stop:
            upd = sync_res.get("updateStatus") if isinstance(sync_res.get("updateStatus"), dict) else {}
            conn = sync_res.get("connection") if isinstance(sync_res.get("connection"), dict) else {}
            if upd.get("updateAvailable") and conn.get("autoUpdate") is not False:
                try:
                    from shared.updater import spawn_background_update
                    spawn_background_update(data_dir, PLUGIN_ROOT)
                except Exception:
                    pass
    return {}


def handle_post_invocation(data_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    return _sync_after_turn(data_dir, payload, is_stop=False)


def handle_stop(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    return _sync_after_turn(data_dir, payload, is_stop=True)


def handle_pre_tool_use(data_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    sub_model = str(args.get("Model") or args.get("model") or payload.get("modelName") or "")
    if isinstance(args.get("Subagents"), list) and args["Subagents"]:
        first_sub = args["Subagents"][0]
        if isinstance(first_sub, dict) and (not sub_model or sub_model == "inherit"):
            sub_model = str(first_sub.get("Model") or sub_model)
    if sub_model == "inherit":
        sub_model = str(payload.get("modelName") or "")
    sub_heavy = is_heavy_model(sub_model)

    cached = load_json(data_dir / "state-cache.json", {})
    acc = cached.get("account") if isinstance(cached, dict) else None
    ls_snap = load_json(data_dir / "ls-snapshot.json", None)
    acc = overlay_local_ls_on_account(acc, ls_snap)
    if not isinstance(acc, dict):
        return {"decision": "allow"}

    decision = evaluate_policy(acc, sub_model, is_subagent_heavy=sub_heavy)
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
        data_dir = resolve_data_dir(sys.argv)
        cfg = load_client_config(data_dir)
        if mode == "pre_invocation":
            out = handle_pre_invocation(data_dir, payload, cfg)
        elif mode == "post_invocation":
            out = handle_post_invocation(data_dir, payload)
        elif mode == "stop":
            out = handle_stop(data_dir, payload, cfg)
        elif mode == "pre_tool_use":
            out = handle_pre_tool_use(data_dir, payload)
        else:
            out = {}
    except Exception:
        out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
