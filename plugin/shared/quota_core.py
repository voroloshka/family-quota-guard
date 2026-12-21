#!/usr/bin/env python3
"""Shared direct-Google quota math, model classification, /usage parser,
and policy evaluator for Family Quota Guard v4.0.

Zero external dependencies (Python 3.11+ stdlib only).
All quota percentages come directly from Google Antigravity Language Server
(`RetrieveUserQuotaSummary` / `GetUserStatus`) — no local token-weight guessing.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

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

LIGHT_MODEL_KEYWORDS = ("flash", "hydrogen", "haiku")
HEAVY_MODEL_KEYWORDS = (
    "pro",
    "neon",
    "carbon",
    "argon",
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

SUBSCRIPTION_PRESETS: dict[str, dict[str, Any]] = {
    "ultra_5x": {"label": "Google AI Ultra (5x)"},
    "ultra_20x": {"label": "Google AI Ultra (20x)"},
    "pro": {"label": "Google AI Pro"},
    "custom": {"label": "Custom"},
}

ENFORCEMENT_MODES = ("hard_block", "heavy_only_block", "warn_only")

WINDOW_5H_SEC = 5 * 3600
WINDOW_7D_SEC = 7 * 86400
BUCKETS = ("gemini", "claudeGpt")
WINDOWS = ("5h", "7d")


def classify_bucket(raw_model: str) -> str:
    low = (raw_model or "").lower()
    if any(kw in low for kw in CLAUDE_GPT_KEYWORDS):
        return "claudeGpt"
    return "gemini"


def is_heavy_model(raw_model: str) -> bool:
    low = (raw_model or "").lower()
    if not low:
        return False
    if any(kw in low for kw in LIGHT_MODEL_KEYWORDS):
        return False
    if any(kw in low for kw in HEAVY_MODEL_KEYWORDS):
        return True
    return False


def parse_iso_ts(ts_str: str | None) -> float:
    if not ts_str:
        return 0.0
    try:
        s = str(ts_str).strip()
        if not s:
            return 0.0
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def clean_reset_iso(reset_iso: Any) -> str:
    s = str(reset_iso or "").strip()
    if not s or s.startswith("1970-"):
        return ""
    return s


def is_cycle_expired(reset_iso: str | None, now_ts: float | None = None) -> bool:
    s = clean_reset_iso(reset_iso)
    if not s:
        return False
    cur_now = time.time() if now_ts is None else float(now_ts)
    ts = parse_iso_ts(s)
    return 0.0 < ts <= cur_now


def format_duration_ru(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec == 0:
        return "0м"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    if mins or not parts:
        parts.append(f"{mins}м")
    return " ".join(parts)


def parse_duration_to_sec(text: str) -> int | None:
    """Parse durations like '4h 12m', '3d 5h', '4ч 12м', '45m' into seconds."""
    if not text:
        return None
    total = 0
    matched = False
    for num_s, unit in re.findall(r"(\d+)\s*(d|д|h|ч|m|м|s|с)\b", text.lower()):
        n = int(num_s)
        matched = True
        if unit in ("d", "д"):
            total += n * 86400
        elif unit in ("h", "ч"):
            total += n * 3600
        elif unit in ("m", "м"):
            total += n * 60
        elif unit in ("s", "с"):
            total += n
    return total if matched else None


def parse_usage_text(text: str) -> dict[str, Any]:
    """Parse pasted Antigravity `/usage` CLI or Settings text into remaining % and reset timers."""
    result: dict[str, Any] = {
        "gemini": {"rem5hPct": None, "reset5hSec": None, "rem7dPct": None, "reset7dSec": None},
        "claudeGpt": {"rem5hPct": None, "reset5hSec": None, "rem7dPct": None, "reset7dSec": None},
        "rawMatchedLines": [],
    }
    if not text or not text.strip():
        return result

    current_bucket: str | None = None
    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        segments = (
            [s.strip() for s in re.split(r"[,;]", raw_line) if s.strip()]
            if ("," in raw_line or ";" in raw_line)
            else [raw_line]
        )
        for line in segments:
            low = line.lower()
            if any(k in low for k in ("claude", "gpt", "anthropic", "openai", "3p")):
                current_bucket = "claudeGpt"
            elif "gemini" in low:
                current_bucket = "gemini"

            bucket = current_bucket or "gemini"
            pct_match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", line)
            if not pct_match:
                continue

            pct_val = float(pct_match.group(1).replace(",", "."))
            is_used = any(k in low for k in ("used", "использ", "израсход"))
            rem_pct = max(0.0, min(100.0, 100.0 - pct_val if is_used else pct_val))

            is_7d = any(k in low for k in ("7d", "7д", "week", "недел"))
            is_5h = any(k in low for k in ("5h", "5ч", "session", "сесс"))

            dur_source = re.sub(r"\b(5h|5ч|7d|7д)\b", " ", line, flags=re.IGNORECASE)
            reset_sec = parse_duration_to_sec(dur_source)

            if is_7d:
                result[bucket]["rem7dPct"] = round(rem_pct, 2)
                if reset_sec is not None:
                    result[bucket]["reset7dSec"] = reset_sec
                result["rawMatchedLines"].append(line)
            elif is_5h or result[bucket]["rem5hPct"] is None:
                result[bucket]["rem5hPct"] = round(rem_pct, 2)
                if reset_sec is not None:
                    result[bucket]["reset5hSec"] = reset_sec
                result["rawMatchedLines"].append(line)
            elif result[bucket]["rem7dPct"] is None:
                result[bucket]["rem7dPct"] = round(rem_pct, 2)
                if reset_sec is not None:
                    result[bucket]["reset7dSec"] = reset_sec
                result["rawMatchedLines"].append(line)

    return result


def extract_ls_windows(b_info: dict[str, Any], cur_now: float) -> list[tuple[str, dict[str, Any]]]:
    """Extract normalized (window_key, window_dict) pairs from nested or legacy flat LS bucket."""
    if not isinstance(b_info, dict):
        return []
    if isinstance(b_info.get("5h"), dict) or isinstance(b_info.get("7d"), dict):
        return [(wk, b_info[wk]) for wk in WINDOWS if isinstance(b_info.get(wk), dict)]
    if "remainingFraction" not in b_info and "remaining_fraction" not in b_info:
        return []
    reset_iso = clean_reset_iso(b_info.get("resetTime") or b_info.get("reset_time"))
    reset_ts = parse_iso_ts(reset_iso) if reset_iso else 0.0
    if reset_ts > cur_now:
        wk = "5h" if (reset_ts - cur_now) <= WINDOW_5H_SEC + 300 else "7d"
        return [(wk, b_info)]
    if not reset_iso:
        return [("5h", b_info)]
    return []


def compute_google_sync_deltas(
    sub: dict[str, Any],
    ls_snapshot: dict[str, Any] | None,
    account_id: str,
    is_admin: bool,
    client_deltas: dict[str, Any] | None = None,
    client_pre_ts: float = 0.0,
    is_turn_sync: bool = False,
    active_bucket: str = "",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Reconcile a fresh Google LS quota snapshot against server state.

    Mutates `sub` in place with updated live remaining %, reset timestamps,
    unattributed baseline %, and last-sync metadata.

    Returns:
      {
        "applied": bool,
        "ignored": str | None,
        "resetWindows": [(bucket, win_key, reset_iso), ...],
        "deltas": [{"bucket": ..., "window": ..., "deltaPlanPct": float, "resetIso": str, "remainingPct": float}, ...],
      }
    """
    if not isinstance(ls_snapshot, dict):
        return {"applied": False, "ignored": "empty", "resetWindows": [], "deltas": []}
    buckets_in = ls_snapshot.get("buckets")
    if not isinstance(buckets_in, dict) or not buckets_in:
        return {"applied": False, "ignored": "no_buckets", "resetWindows": [], "deltas": []}

    cur_now = time.time() if now_ts is None else float(now_ts)
    google_email = str(ls_snapshot.get("googleEmail") or "").strip().lower()
    primary_email = str(sub.get("primaryGoogleEmail") or "").strip().lower()

    if not google_email and not is_admin and primary_email:
        known_resets: set[str] = set()
        for bk in BUCKETS:
            bs = sub.get(bk) if isinstance(sub.get(bk), dict) else {}
            for rk in ("live5hResetIso", "live7dResetIso"):
                val = clean_reset_iso(bs.get(rk))
                if val:
                    known_resets.add(val)
        matched_reset = False
        for bk in BUCKETS:
            bi = buckets_in.get(bk)
            if isinstance(bi, dict):
                for _, wi in extract_ls_windows(bi, cur_now):
                    rt = clean_reset_iso(wi.get("resetTime") or wi.get("reset_time"))
                    if rt and rt in known_resets:
                        matched_reset = True
                        break
            if matched_reset:
                break
        if known_resets and not matched_reset:
            return {"applied": False, "ignored": "missing_email_non_admin", "resetWindows": [], "deltas": []}

    if google_email:
        if is_admin or not primary_email:
            sub["primaryGoogleEmail"] = google_email
            primary_email = google_email
        elif primary_email != google_email:
            return {"applied": False, "ignored": "non_primary_email", "resetWindows": [], "deltas": []}

    reset_windows: list[tuple[str, str, str]] = []
    deltas_out: list[dict[str, Any]] = []
    applied_any = False

    for bkey in BUCKETS:
        b_info = buckets_in.get(bkey)
        if not isinstance(b_info, dict):
            continue
        b_sub = sub.setdefault(bkey, {})
        c_b_deltas = (client_deltas or {}).get(bkey) if isinstance(client_deltas, dict) else None

        for win_key, w_info in extract_ls_windows(b_info, cur_now):
            raw_rf = w_info.get("remainingFraction")
            if raw_rf is None:
                raw_rf = w_info.get("remaining_fraction")
            rst_new = clean_reset_iso(w_info.get("resetTime") or w_info.get("reset_time"))
            if raw_rf is None:
                # Proto3 omits float 0.0 for exhausted active windows
                rem_frac = 0.0 if (rst_new and parse_iso_ts(rst_new) > cur_now) else 1.0
            else:
                try:
                    rem_frac = max(0.0, min(1.0, float(raw_rf)))
                except (TypeError, ValueError):
                    continue
            rem_new = round(rem_frac * 100.0, 4)

            if rst_new and 0.0 < parse_iso_ts(rst_new) <= cur_now:
                # Already-expired window snapshot from a stale cache
                continue

            is_5h = win_key == "5h"
            live_rem_k = "live5hRemainingPct" if is_5h else "live7dRemainingPct"
            live_rst_k = "live5hResetIso" if is_5h else "live7dResetIso"
            live_upd_k = "live5hUpdatedAt" if is_5h else "live7dUpdatedAt"
            init_base_k = "initialBaseline5hPct" if is_5h else "initialBaseline7dPct"
            last_sync_ts_k = "lastSyncTs5h" if is_5h else "lastSyncTs7d"
            last_sync_acc_k = "lastSyncAcc5h" if is_5h else "lastSyncAcc7d"

            rem_old_raw = b_sub.get(live_rem_k)
            rem_old = float(rem_old_raw) if rem_old_raw is not None else None
            rst_old = clean_reset_iso(b_sub.get(live_rst_k))

            idle_100 = (not rst_new) and rem_new >= 99.9
            rst_old_ts = parse_iso_ts(rst_old) if rst_old else 0.0
            rst_new_ts = parse_iso_ts(rst_new) if rst_new else 0.0

            is_new_cycle = False
            if idle_100:
                if rst_old or (rem_old is not None and rem_old < 99.9) or float(b_sub.get(init_base_k) or 0.0) > 0.0:
                    is_new_cycle = True
            elif rst_old and 0.0 < rst_old_ts <= cur_now:
                is_new_cycle = True
            elif rst_old and rst_new and abs(rst_new_ts - rst_old_ts) > 1800.0:
                is_new_cycle = True
            elif rem_old is not None and rem_new > rem_old + 3.0:
                is_new_cycle = True

            if is_new_cycle:
                reset_windows.append((bkey, win_key, rst_new))
                b_sub[init_base_k] = 0.0
                rem_old = 100.0

            used_new = round(max(0.0, 100.0 - rem_new), 4)
            attributed_delta = 0.0

            if idle_100:
                attributed_delta = 0.0
                b_sub[init_base_k] = 0.0
            else:
                cd_raw = c_b_deltas.get(win_key) if isinstance(c_b_deltas, dict) else None
                has_cd = cd_raw is not None and not isinstance(cd_raw, bool)
                cd_val: float | None = None
                if has_cd:
                    try:
                        parsed_cd = float(cd_raw)
                        if parsed_cd >= 0.0:
                            cd_val = min(100.0, parsed_cd)
                    except (TypeError, ValueError):
                        cd_val = None

                if rem_old is None:
                    if is_turn_sync and cd_val is not None:
                        attributed_delta = round(min(used_new, cd_val), 4)
                        b_sub[init_base_k] = round(max(0.0, used_new - attributed_delta), 4)
                    else:
                        attributed_delta = 0.0
                        b_sub[init_base_k] = used_new
                else:
                    server_drop = max(0.0, round(rem_old - rem_new, 4))
                    if not is_turn_sync:
                        attributed_delta = 0.0
                        if server_drop > 0.0:
                            b_sub[init_base_k] = round(float(b_sub.get(init_base_k) or 0.0) + server_drop, 4)
                    elif cd_val is not None:
                        last_ts_prev = float(b_sub.get(last_sync_ts_k) or 0.0)
                        last_acc_prev = str(b_sub.get(last_sync_acc_k) or "")
                        other_synced = (
                            client_pre_ts > 0.0
                            and last_ts_prev > float(client_pre_ts)
                            and last_acc_prev != account_id
                        )
                        attributed_delta = round(min(server_drop, cd_val) if other_synced else cd_val, 4)
                        if server_drop > attributed_delta:
                            b_sub[init_base_k] = round(
                                float(b_sub.get(init_base_k) or 0.0) + (server_drop - attributed_delta), 4
                            )
                    else:
                        attributed_delta = server_drop

            b_sub[live_rem_k] = rem_new
            b_sub[live_rst_k] = rst_new or None
            b_sub[live_upd_k] = utc_iso(cur_now)
            b_sub[last_sync_ts_k] = cur_now
            b_sub[last_sync_acc_k] = account_id
            applied_any = True
            deltas_out.append(
                {
                    "bucket": bkey,
                    "window": win_key,
                    "deltaPlanPct": attributed_delta,
                    "resetIso": rst_new,
                    "remainingPct": rem_new,
                    "isNewCycle": is_new_cycle,
                }
            )

    if applied_any:
        sub["calibrated"] = True
        sub["lastLsSyncAt"] = utc_iso(cur_now)

    return {
        "applied": applied_any,
        "ignored": None,
        "resetWindows": reset_windows,
        "deltas": deltas_out,
    }


def evaluate_policy(
    account_status: dict[str, Any],
    raw_model: str = "",
    is_subagent_heavy: bool = False,
) -> dict[str, Any]:
    """Evaluate enforcement action ('allow' | 'warn' | 'block') from real Google %."""
    display_name = str(account_status.get("displayName") or account_status.get("id") or "Аккаунт")
    enabled = bool(account_status.get("enabled", True))
    mode = str(account_status.get("enforcementMode") or "hard_block")
    if mode not in ENFORCEMENT_MODES:
        mode = "hard_block"

    warn1 = float(account_status.get("warnPct1") or 80.0)
    warn2 = float(account_status.get("warnPct2") or 95.0)
    block_heavy_sub = bool(account_status.get("blockHeavySubagents", True))
    bucket = classify_bucket(raw_model)
    bucket_label = "Claude / GPT" if bucket == "claudeGpt" else "Gemini"

    if not enabled:
        return {
            "action": "block",
            "bucket": bucket,
            "window": None,
            "usedPctOfPersonal": 100.0,
            "usedPctOfPlan": 0.0,
            "resetInSec": 0,
            "thresholdBucket": "disabled",
            "reason": f"⛔ Доступ для аккаунта «{display_name}» временно приостановлен администратором.",
        }

    b_data = account_status.get(bucket) or {}
    w5 = b_data.get("session5h") or {}
    w7 = b_data.get("weekly7d") or {}

    p5 = float(w5.get("personalPct") or 0.0)
    p7 = float(w7.get("personalPct") or 0.0)
    g5_rem = float(w5.get("familyRemainingPct") if w5.get("familyRemainingPct") is not None else 100.0)
    g7_rem = float(w7.get("familyRemainingPct") if w7.get("familyRemainingPct") is not None else 100.0)
    heavy = is_heavy_model(raw_model) or bool(is_subagent_heavy)

    # Check real Google pool exhaustion first
    exhausted_win = None
    if w5.get("quotaSource") == "google_ls" and g5_rem <= 0.2:
        exhausted_win = ("5h", "5-часовой", w5, g5_rem)
    elif w7.get("quotaSource") == "google_ls" and g7_rem <= 0.2:
        exhausted_win = ("7d", "7-дневный", w7, g7_rem)

    if exhausted_win is not None:
        wk, wl, wobj, rem = exhausted_win
        rst_sec = int(wobj.get("resetInSec") or 0)
        rst_str = format_duration_ru(rst_sec) if rst_sec > 0 else "после сброса Google"
        if mode == "hard_block" or (mode == "heavy_only_block" and heavy):
            return {
                "action": "block",
                "bucket": bucket,
                "window": wk,
                "usedPctOfPersonal": round(float(wobj.get("personalPct") or 0.0), 1),
                "usedPctOfPlan": round(float(wobj.get("planPct") or 0.0), 1),
                "resetInSec": rst_sec,
                "thresholdBucket": "google_exhausted",
                "reason": (
                    f"⛔ Общий пул Google ({bucket_label}, {wl}) исчерпан "
                    f"(осталось {rem:.1f}%). Сброс через {rst_str}."
                ),
            }
        return {
            "action": "warn",
            "bucket": bucket,
            "window": wk,
            "usedPctOfPersonal": round(float(wobj.get("personalPct") or 0.0), 1),
            "usedPctOfPlan": round(float(wobj.get("planPct") or 0.0), 1),
            "resetInSec": rst_sec,
            "thresholdBucket": "google_exhausted_warn",
            "reason": (
                f"⚠️ **Family Quota Guard:** общий пул Google ({bucket_label}, {wl}) почти исчерпан "
                f"(осталось {rem:.1f}%). Сброс через {rst_str}."
            ),
        }

    if p7 >= p5:
        win_key, win_label, win, personal_pct = "7d", "7-дневный", w7, p7
    else:
        win_key, win_label, win, personal_pct = "5h", "5-часовой", w5, p5

    share_pct = float(win.get("sharePct") or 50.0)
    used_of_plan = float(win.get("planPct") or 0.0)
    reset_in_sec = int(win.get("resetInSec") or 0)
    reset_str = format_duration_ru(reset_in_sec) if reset_in_sec > 0 else "после начала нового цикла"

    if is_subagent_heavy and block_heavy_sub and personal_pct >= warn1 and mode in ("hard_block", "heavy_only_block"):
        return {
            "action": "block",
            "bucket": bucket,
            "window": win_key,
            "usedPctOfPersonal": round(personal_pct, 1),
            "usedPctOfPlan": round(used_of_plan, 1),
            "resetInSec": reset_in_sec,
            "thresholdBucket": "heavy_subagent_warn",
            "reason": (
                f"⛔ Тяжёлый субагент ({raw_model or 'Pro/Claude'}) заблокирован ({display_name}): "
                f"использовано {personal_pct:.1f}% лимита {bucket_label} ({win_label}, порог {warn1:.0f}%). "
                f"Переключитесь на лёгкую модель (Flash / Hydrogen) или дождитесь сброса через {reset_str}."
            ),
        }

    if personal_pct >= 100.0:
        if mode == "hard_block":
            return {
                "action": "block",
                "bucket": bucket,
                "window": win_key,
                "usedPctOfPersonal": round(personal_pct, 1),
                "usedPctOfPlan": round(used_of_plan, 1),
                "resetInSec": reset_in_sec,
                "thresholdBucket": "100",
                "reason": (
                    f"⛔ Лимит Family Quota Guard исчерпан ({display_name}): "
                    f"пул {bucket_label} ({win_label}) использован на {personal_pct:.1f}% "
                    f"от вашей квоты ({share_pct:.0f}% подписки). Сброс через {reset_str}."
                ),
            }
        if mode == "heavy_only_block":
            if heavy:
                return {
                    "action": "block",
                    "bucket": bucket,
                    "window": win_key,
                    "usedPctOfPersonal": round(personal_pct, 1),
                    "usedPctOfPlan": round(used_of_plan, 1),
                    "resetInSec": reset_in_sec,
                    "thresholdBucket": "100_heavy",
                    "reason": (
                        f"⛔ Тяжёлая модель ({raw_model or 'Pro/Claude'}) заблокирована ({display_name}): "
                        f"пул {bucket_label} ({win_label}) достиг {personal_pct:.1f}% вашей квоты ({share_pct:.0f}% подписки). "
                        f"Переключитесь на лёгкую модель (Flash / Hydrogen) или дождитесь сброса через {reset_str}."
                    ),
                }
            return {
                "action": "warn",
                "bucket": bucket,
                "window": win_key,
                "usedPctOfPersonal": round(personal_pct, 1),
                "usedPctOfPlan": round(used_of_plan, 1),
                "resetInSec": reset_in_sec,
                "thresholdBucket": "100_light_ok",
                "reason": (
                    f"⚠️ **Family Quota Guard ({display_name}):** пул {bucket_label} ({win_label}) достиг "
                    f"{personal_pct:.1f}% вашей квоты. Тяжёлые модели заблокированы, но лёгкая модель (`{raw_model}`) разрешена."
                ),
            }
        return {
            "action": "warn",
            "bucket": bucket,
            "window": win_key,
            "usedPctOfPersonal": round(personal_pct, 1),
            "usedPctOfPlan": round(used_of_plan, 1),
            "resetInSec": reset_in_sec,
            "thresholdBucket": "100_warn",
            "reason": (
                f"⚠️ **Family Quota Guard ({display_name}):** пул {bucket_label} ({win_label}) достиг "
                f"{personal_pct:.1f}% вашей квоты ({share_pct:.0f}% подписки). Сброс через {reset_str}."
            ),
        }

    if personal_pct >= warn2:
        return {
            "action": "warn",
            "bucket": bucket,
            "window": win_key,
            "usedPctOfPersonal": round(personal_pct, 1),
            "usedPctOfPlan": round(used_of_plan, 1),
            "resetInSec": reset_in_sec,
            "thresholdBucket": "w2",
            "reason": (
                f"⚠️ **Family Quota Guard ({display_name}):** использовано {personal_pct:.1f}% лимита "
                f"{bucket_label} ({win_label}, квота {share_pct:.0f}%). Сброс через {reset_str}."
            ),
        }

    if personal_pct >= warn1:
        return {
            "action": "warn",
            "bucket": bucket,
            "window": win_key,
            "usedPctOfPersonal": round(personal_pct, 1),
            "usedPctOfPlan": round(used_of_plan, 1),
            "resetInSec": reset_in_sec,
            "thresholdBucket": "w1",
            "reason": (
                f"⚡ **Family Quota Guard ({display_name}):** использовано {personal_pct:.1f}% лимита "
                f"{bucket_label} ({win_label}, квота {share_pct:.0f}%)."
            ),
        }

    return {
        "action": "allow",
        "bucket": bucket,
        "window": win_key,
        "usedPctOfPersonal": round(personal_pct, 1),
        "usedPctOfPlan": round(used_of_plan, 1),
        "resetInSec": reset_in_sec,
        "thresholdBucket": None,
        "reason": "",
    }
