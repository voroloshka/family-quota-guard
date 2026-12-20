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

import hashlib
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
    http_req_failover,
    load_client_config,
    load_json,
    resolve_data_dir,
    sync_with_server,
)
from shared.quota_core import (  # noqa: E402
    classify_bucket,
    estimate_task_cost,
    evaluate_policy,
    is_heavy_model,
    utc_iso,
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
        keys = list(state.keys())[-150:]
        state = {k: state[k] for k in keys}
    atomic_write_json(warn_path, state)
    return True


def _report_event(cfg: dict[str, Any], event_type: str, details: dict[str, Any]) -> None:
    http_req_failover(
        cfg,
        "POST",
        "/api/v1/client/report-event",
        {"eventType": event_type, "details": details},
        auth_mode="account",
        timeout=1.5,
    )


def _build_enriched_estimate(
    acc: dict[str, Any] | None,
    raw_model: str,
    user_prompt: str,
    transcript_path: str,
    is_subagent: bool = False,
) -> dict[str, Any]:
    bucket = classify_bucket(raw_model)
    b_data = (acc or {}).get(bucket) or {}
    w5 = b_data.get("session5h") or {}
    w7 = b_data.get("weekly7d") or {}
    est = estimate_task_cost(
        raw_model,
        user_prompt=user_prompt,
        transcript_path=transcript_path,
        pct_per_unit_5h=w5.get("pctPerUnit"),
        pct_per_unit_7d=w7.get("pctPerUnit"),
        is_subagent=is_subagent,
    )
    g5_rem = float(w5.get("familyRemainingPct") if w5.get("familyRemainingPct") is not None else 100.0)
    g7_rem = float(w7.get("familyRemainingPct") if w7.get("familyRemainingPct") is not None else 100.0)
    p5_pct = float(w5.get("personalPct") or 0.0)
    p7_pct = float(w7.get("personalPct") or 0.0)
    sh5 = max(0.1, float(w5.get("sharePct") or 50.0))
    sh7 = max(0.1, float(w7.get("sharePct") or 50.0))
    proj_p5 = round(p5_pct + (est["estPlanPct5h"] / sh5) * 100.0, 1)
    proj_p7 = round(p7_pct + (est["estPlanPct7d"] / sh7) * 100.0, 1)
    est.update(
        {
            "google5hRemPct": round(g5_rem, 1),
            "google7dRemPct": round(g7_rem, 1),
            "after5hRemPct": round(max(0.0, g5_rem - est["estPlanPct5h"]), 1),
            "after7dRemPct": round(max(0.0, g7_rem - est["estPlanPct7d"]), 1),
            "personal5hPct": round(p5_pct, 1),
            "personal7dPct": round(p7_pct, 1),
            "projectedPersonal5hPct": proj_p5,
            "projectedPersonal7dPct": proj_p7,
            "isGoogleLive5h": w5.get("quotaSource") == "google_ls",
            "isGoogleLive7d": w7.get("quotaSource") == "google_ls",
            "updatedAt": utc_iso(),
        }
    )
    return est


def handle_pre_invocation(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    user_prompt = str(payload.get("lastUserInput") or "")
    transcript_path = str(payload.get("transcriptPath") or "")

    cache_path = data_dir / "state-cache.json"
    cached = load_json(cache_path, {})
    cached_acc = cached.get("account") if isinstance(cached, dict) else None
    cached_at = float(cached.get("cachedAt") or 0.0) if isinstance(cached, dict) else 0.0
    if isinstance(cached_acc, dict) and (time.time() - cached_at) < 180.0:
        acc = cached_acc
        decision = evaluate_policy(acc, model_name, is_subagent_heavy=False)
    else:
        res = sync_with_server(data_dir, model_name, is_subagent_heavy=False, force_ls=False, include_weekly="cached", timeout=2.5)
        acc = res.get("account") if isinstance(res.get("account"), dict) else None
        decision = res.get("decision") or {"action": "allow"}
    action = decision.get("action")

    est = _build_enriched_estimate(acc, model_name, user_prompt, transcript_path, is_subagent=False)
    atomic_write_json(data_dir / "last-task-estimate.json", est)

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

    est_line = (
        f"Оценка задачи: ~{est['estUncachedTokens']:,} новых+вывод ток. "
        f"(+{est['estCacheTokens']:,} кэш) ≈ ~{est['estPlanPct5h']}% (5ч) / ~{est['estPlanPct7d']}% (7д) квоты Google."
    ).replace(",", " ")

    if acc is not None:
        mode = str(acc.get("enforcementMode") or "hard_block")
        heavy = is_heavy_model(model_name)
        google_short = (est["isGoogleLive5h"] and est["estPlanPct5h"] > est["google5hRemPct"]) or (
            est["isGoogleLive7d"] and est["estPlanPct7d"] > est["google7dRemPct"]
        )
        personal_over = (est["personal5hPct"] < 100.0 and est["projectedPersonal5hPct"] >= 100.0) or (
            est["personal7dPct"] < 100.0 and est["projectedPersonal7dPct"] >= 100.0
        )
        if google_short or personal_over:
            short_reason = (
                f"Прогноз задачи ({est_line}) превышает остаток квоты "
                f"(Google ост.: {est['google5hRemPct']}% 5ч / {est['google7dRemPct']}% 7д; "
                f"личный прогноз: {est['projectedPersonal5hPct']}% 5ч / {est['projectedPersonal7dPct']}% 7д)."
            )
            if mode == "hard_block" or (mode == "heavy_only_block" and heavy):
                _report_event(
                    cfg,
                    "preflight_block",
                    {"bucket": est["bucket"], "modelName": model_name, "estUnits": est["estUnits"]},
                )
                return {
                    "injectSteps": [{"errorMessage": {"userMessage": f"⛔ {short_reason}"}}],
                    "terminationBehavior": "terminate",
                }
            p_hash = hashlib.sha1(user_prompt.encode("utf-8", errors="ignore")).hexdigest()[:10]
            if _should_emit_warning(data_dir, conv_id, est["bucket"], f"preflight:{p_hash}"):
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": "",
                                "metadata": {"user_markdown": f"⚠️ **Family Quota Guard (прогноз до запуска):** {short_reason}"},
                            }
                        }
                    ]
                }

    low_google = (est["isGoogleLive5h"] and est["google5hRemPct"] <= 20.0) or (
        est["isGoogleLive7d"] and est["google7dRemPct"] <= 20.0
    )
    if action == "warn" or low_google:
        tb = str(decision.get("thresholdBucket") or ("low_google" if low_google else ""))
        bucket = str(decision.get("bucket") or est["bucket"])
        if _should_emit_warning(data_dir, conv_id, bucket, tb):
            if action == "warn":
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
            base_msg = str(decision.get("reason") or f"⚡ **Family Quota Guard:** низкий остаток пула Google ({est['google5hRemPct']}% 5ч / {est['google7dRemPct']}% 7д).")
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": f"{base_msg}\n{est_line}"},
                        }
                    }
                ]
            }

    return {}


def handle_post_invocation(data_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    # Defer server sync to handle_stop (end of completed task) to save D1 row reads
    return {}


def handle_stop(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    model_name = str(payload.get("modelName") or "")
    res = sync_with_server(data_dir, model_name, is_subagent_heavy=False, force_ls=True, include_weekly="background", timeout=2.5)
    err_text = f"{payload.get('terminationReason') or ''} {payload.get('error') or ''}".lower()
    bucket = classify_bucket(model_name)
    ls_snap = res.get("lsSnapshot") or {}
    b_ls = (ls_snap.get("buckets") or {}).get(bucket) or {}
    ls_exhausted = "remainingFraction" in b_ls and float(b_ls.get("remainingFraction", 1.0)) <= 0.01
    phrase_exhausted = any(ph in err_text for ph in EXHAUSTED_PHRASES)

    if ls_exhausted or phrase_exhausted:
        _report_event(
            cfg,
            "quota_exhausted",
            {
                "bucket": bucket,
                "rawModel": model_name,
                "lsConfirmed": ls_exhausted,
                "error": str(payload.get("error") or payload.get("terminationReason") or "")[:240],
            },
        )
    return {}


def handle_pre_tool_use(data_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    sub_prompt = str(args.get("Prompt") or "")
    sub_model = str(args.get("Model") or args.get("model") or payload.get("modelName") or "")
    if not sub_prompt and isinstance(args.get("Subagents"), list) and args["Subagents"]:
        first_sub = args["Subagents"][0]
        if isinstance(first_sub, dict):
            sub_prompt = str(first_sub.get("Prompt") or "")
            if not sub_model or sub_model == "inherit":
                sub_model = str(first_sub.get("Model") or sub_model)
    if sub_model == "inherit":
        sub_model = str(payload.get("modelName") or "")
    sub_heavy = is_heavy_model(sub_model)

    cache_path = data_dir / "state-cache.json"
    cached = load_json(cache_path, {})
    acc = cached.get("account") if isinstance(cached, dict) else None
    cached_at = float(cached.get("cachedAt") or 0.0) if isinstance(cached, dict) else 0.0
    cache_fresh = isinstance(acc, dict) and (time.time() - cached_at) < 180.0

    if not cache_fresh:
        res = sync_with_server(data_dir, sub_model, is_subagent_heavy=sub_heavy, force_ls=False, include_weekly="cached", timeout=1.8)
        acc = res.get("account") if isinstance(res.get("account"), dict) else acc
        decision = res.get("decision") or {"action": "allow"}
    else:
        if not acc.get("blockHeavySubagents", True) and acc.get("enforcementMode") != "hard_block":
            return {"decision": "allow"}
        decision = evaluate_policy(acc, sub_model, sub_heavy)

    if decision.get("action") == "block":
        return {"decision": "deny", "reason": str(decision.get("reason") or "Лимит субагента исчерпан.")}

    if isinstance(acc, dict):
        mode = str(acc.get("enforcementMode") or "hard_block")
        if mode == "hard_block" or (mode == "heavy_only_block" and sub_heavy):
            est = _build_enriched_estimate(
                acc,
                sub_model,
                sub_prompt,
                str(payload.get("transcriptPath") or ""),
                is_subagent=True,
            )
            google_short = (est["isGoogleLive5h"] and est["estPlanPct5h"] > est["google5hRemPct"]) or (
                est["isGoogleLive7d"] and est["estPlanPct7d"] > est["google7dRemPct"]
            )
            personal_over = (est["personal5hPct"] < 100.0 and est["projectedPersonal5hPct"] >= 100.0) or (
                est["personal7dPct"] < 100.0 and est["projectedPersonal7dPct"] >= 100.0
            )
            if google_short or personal_over:
                return {
                    "decision": "deny",
                    "reason": (
                        f"⛔ Субагент ({est['modelLabel']}) заблокирован до запуска: "
                        f"прогноз ~{est['estUncachedTokens']} ток. ≈ ~{est['estPlanPct5h']}% 5ч / ~{est['estPlanPct7d']}% 7д "
                        f"превышает остаток квоты."
                    ),
                }
    return {"decision": "allow"}


def main() -> None:
    if os.environ.get("FQG_INTERNAL_PROBE") == "1":
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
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
