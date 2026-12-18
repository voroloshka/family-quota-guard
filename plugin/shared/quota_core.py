#!/usr/bin/env python3
"""Shared quota math, model classification, incremental transcript scanner,
/usage parser, and policy evaluator for Family Quota Guard.

Zero external dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Relative quota weights per 1M tokens: (input, cache_read, output)
# Normalized to Gemini 4 Hydrogen = (1.0, 0.05, 5.0)
MODEL_WEIGHTS: list[tuple[str, tuple[float, float, float], str]] = [
    ("carbon", (2.67, 0.133, 13.33), "Gemini 4 Carbon"),
    ("argon", (2.67, 0.133, 13.33), "Gemini 4 Argon"),
    ("neon", (2.0, 0.10, 10.0), "Gemini 4 Neon"),
    ("hydrogen", (1.0, 0.05, 5.0), "Gemini 4 Hydrogen"),
    ("opus", (2.67, 0.133, 13.33), "Claude Opus"),
    ("sonnet", (1.33, 0.067, 6.67), "Claude Sonnet"),
    ("haiku", (0.40, 0.04, 2.0), "Claude Haiku"),
    ("flash-lite", (0.20, 0.02, 1.67), "Gemini Flash-Lite"),
    ("flash_lite", (0.20, 0.02, 1.67), "Gemini Flash-Lite"),
    ("flash", (0.50, 0.05, 2.50), "Gemini Flash"),
    ("pro", (2.0, 0.10, 10.0), "Gemini Pro"),
]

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
    "ultra_5x": {"label": "Google AI Ultra (5x)", "limit5h": 47.6, "limit7d": 247.1},
    "ultra_20x": {"label": "Google AI Ultra (20x)", "limit5h": 190.4, "limit7d": 988.4},
    "pro": {"label": "Google AI Pro", "limit5h": 9.52, "limit7d": 49.42},
    "custom": {"label": "Custom", "limit5h": 47.6, "limit7d": 247.1},
}

ENFORCEMENT_MODES = ("hard_block", "heavy_only_block", "warn_only")

WINDOW_5H_SEC = 5 * 3600
WINDOW_7D_SEC = 7 * 86400


def classify_bucket(raw_model: str) -> str:
    low = (raw_model or "").lower()
    if any(kw in low for kw in CLAUDE_GPT_KEYWORDS):
        return "claudeGpt"
    return "gemini"


def classify_model(raw_model: str) -> tuple[str, tuple[float, float, float]]:
    low = (raw_model or "").lower()
    for needle, weights, label in MODEL_WEIGHTS:
        if needle in low:
            return label, weights
    return (raw_model or "Unknown"), (1.0, 0.05, 5.0)


def is_heavy_model(raw_model: str) -> bool:
    low = (raw_model or "").lower()
    if not low:
        return False
    if any(kw in low for kw in LIGHT_MODEL_KEYWORDS):
        return False
    if any(kw in low for kw in HEAVY_MODEL_KEYWORDS):
        return True
    return False


def estimate_quota_units(
    in_tok: int,
    cache_tok: int,
    out_tok: int,
    weights: tuple[float, float, float],
) -> float:
    w_in, w_cache, w_out = weights
    return (in_tok * w_in + cache_tok * w_cache + out_tok * w_out) / 1_000_000.0


def parse_iso_ts(ts_str: str | None) -> float:
    if not ts_str:
        return 0.0
    try:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else ts
    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")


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


def compute_cycle_bounds(
    events_ts: list[float],
    anchor_iso: str | None,
    duration_sec: int,
    now: float | None = None,
) -> tuple[float | None, int, bool]:
    """Compute (cycle_start_ts, reset_in_sec, active) for 5h or 7d window."""
    cur_now = time.time() if now is None else now
    sorted_ts = sorted(t for t in events_ts if t <= cur_now)
    anchor_ts = parse_iso_ts(anchor_iso) if anchor_iso else 0.0

    if anchor_ts > 0:
        cycle_start = anchor_ts
        while cur_now >= cycle_start + duration_sec:
            boundary = cycle_start + duration_sec
            next_ts = next((t for t in sorted_ts if t >= boundary), None)
            if next_ts is None:
                return None, 0, False
            cycle_start = next_ts

        active_ts = [t for t in sorted_ts if cycle_start <= t <= cur_now]
        active = bool(active_ts) or (cur_now < anchor_ts + duration_sec)
        reset_in_sec = max(0, int((cycle_start + duration_sec) - cur_now)) if active else 0
        return cycle_start, reset_in_sec, active

    cutoff = cur_now - duration_sec
    active_ts = [t for t in sorted_ts if cutoff <= t <= cur_now]
    if active_ts:
        cycle_start = active_ts[0]
        reset_in_sec = max(0, int((cycle_start + duration_sec) - cur_now))
        return cycle_start, reset_in_sec, True
    return None, 0, False


def default_brain_dirs() -> list[Path]:
    gemini_dir = Path.home() / ".gemini"
    return [
        gemini_dir / "antigravity" / "brain",
        gemini_dir / "antigravity-cli" / "brain",
        gemini_dir / "antigravity-ide" / "brain",
    ]


def scan_transcripts_incremental(
    scan_state: dict[str, Any] | None = None,
    base_dirs: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Incrementally scan Antigravity transcript.jsonl files.

    Tracks file mtime_ns, size, and byte offset in scan_state so unchanged files
    are skipped in O(1) stat() calls and only newly appended lines are read.
    """
    prev_files = {}
    if isinstance(scan_state, dict) and isinstance(scan_state.get("files"), dict):
        prev_files = dict(scan_state["files"])

    new_files: dict[str, Any] = dict(prev_files)
    events: list[dict[str, Any]] = []
    dirs = base_dirs if base_dirs is not None else default_brain_dirs()

    for bdir in dirs:
        if not bdir.exists():
            continue
        try:
            entries = list(bdir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tpath.stat()
            except OSError:
                continue

            key = str(tpath)
            rec = prev_files.get(key)
            if (
                isinstance(rec, dict)
                and rec.get("mtime_ns") == st.st_mtime_ns
                and rec.get("size") == st.st_size
            ):
                continue

            offset = 0
            if isinstance(rec, dict):
                prev_offset = int(rec.get("offset") or 0)
                if 0 <= prev_offset <= st.st_size:
                    offset = prev_offset

            try:
                with tpath.open("rb") as f:
                    f.seek(offset)
                    while True:
                        line_offset = f.tell()
                        raw_line = f.readline()
                        if not raw_line:
                            break
                        if not raw_line.endswith(b"\n"):
                            # Partial line still being written; rewind and pick up next time
                            f.seek(line_offset)
                            break
                        line_str = raw_line.decode("utf-8", errors="replace").strip()
                        if not line_str or '"model"' not in line_str:
                            continue
                        try:
                            obj = json.loads(line_str)
                        except Exception:
                            continue
                        model = obj.get("model")
                        if not model:
                            continue
                        in_tok = int(obj.get("input_tokens") or 0)
                        cache_tok = int(obj.get("cache_read_tokens") or 0)
                        out_tok = int(obj.get("output_tokens") or 0)
                        if in_tok == 0 and cache_tok == 0 and out_tok == 0:
                            continue
                        created_at = str(obj.get("created_at") or "")
                        ts = parse_iso_ts(created_at)
                        if ts <= 0:
                            ts = st.st_mtime
                        raw_model = str(model)
                        label, weights = classify_model(raw_model)
                        bucket = classify_bucket(raw_model)
                        units = estimate_quota_units(in_tok, cache_tok, out_tok, weights)
                        conv_id = entry.name
                        seed = f"{conv_id}|{line_offset}|{created_at}|{raw_model}|{in_tok}|{cache_tok}|{out_tok}"
                        event_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
                        events.append(
                            {
                                "event_id": event_id,
                                "conv_id": conv_id,
                                "ts": ts,
                                "raw_model": raw_model,
                                "model_label": label,
                                "bucket": bucket,
                                "input_tokens": in_tok,
                                "cache_read_tokens": cache_tok,
                                "output_tokens": out_tok,
                                "quota_units": units,
                            }
                        )
                    end_offset = f.tell()
            except OSError:
                continue

            new_files[key] = {
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "offset": end_offset,
            }

    return events, {"files": new_files, "updatedAt": utc_iso()}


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


_parse_duration_to_sec = parse_duration_to_sec


def parse_usage_text(text: str) -> dict[str, Any]:
    """Parse pasted Antigravity `/usage` CLI or Settings text into calibration hints.

    Supports both English and Russian labels, compact single-line shorthand,
    5h/session & 7d/weekly percentages, remaining vs used percentages, and reset countdowns.
    """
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
        # Split comma/semicolon segments if multiple windows appear on one line
        segments = [s.strip() for s in re.split(r"[,;]", raw_line) if s.strip()] if ("," in raw_line or ";" in raw_line) else [raw_line]
        for line in segments:
            low = line.lower()

            if any(k in low for k in ("claude", "gpt", "anthropic", "openai")):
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
                result[bucket]["rem7dPct"] = round(rem_pct, 1)
                if reset_sec is not None:
                    result[bucket]["reset7dSec"] = reset_sec
                result["rawMatchedLines"].append(line)
            elif is_5h or result[bucket]["rem5hPct"] is None:
                result[bucket]["rem5hPct"] = round(rem_pct, 1)
                if reset_sec is not None:
                    result[bucket]["reset5hSec"] = reset_sec
                result["rawMatchedLines"].append(line)
            elif result[bucket]["rem7dPct"] is None:
                result[bucket]["rem7dPct"] = round(rem_pct, 1)
                if reset_sec is not None:
                    result[bucket]["reset7dSec"] = reset_sec
                result["rawMatchedLines"].append(line)

    return result


def apply_smart_calibration(
    b_sub: dict[str, Any],
    window_key: str,
    family_used_units: float,
    cycle_start_iso: str | None,
    remaining_pct: float,
    now_ts: float | None = None,
    source: str = "manual",
    force_absolute: bool = False,
) -> dict[str, Any]:
    """Smart multi-sample delta + baseline-offset calibration for 5h or 7d window."""
    cur_now = time.time() if now_ts is None else float(now_ts)
    w_suf = "5h" if window_key == "5h" else "7d"
    limit_key = f"limit{w_suf}"
    rem_key = f"lastRealRemaining{w_suf}"
    obs_key = f"lastObs{w_suf}"
    samples_key = f"samples{w_suf}"
    conf_key = f"confidence{w_suf}"
    offset_key = f"baselineOffset{w_suf}"
    offset_cycle_key = f"baselineCycle{w_suf}Start"

    rem = max(0.0, min(99.9, float(remaining_pct)))
    real_used_pct = 100.0 - rem
    b_sub[rem_key] = round(rem, 1)

    cur_limit = float(b_sub.get(limit_key) or (47.6 if w_suf == "5h" else 247.1))
    samples = list(b_sub.get(samples_key) or [])
    prev_obs = b_sub.get(obs_key) if isinstance(b_sub.get(obs_key), dict) else None

    method = "baseline_only"
    implied_limit: float | None = None
    updated_capacity = False

    # Case A: Delta calibration (cancels out untracked usage before plugin install)
    if (
        prev_obs is not None
        and cycle_start_iso
        and prev_obs.get("cycleStart") == cycle_start_iso
        and cur_now > float(prev_obs.get("ts") or 0.0)
    ):
        delta_units = float(family_used_units) - float(prev_obs.get("familyUsedUnits") or 0.0)
        delta_pct = float(prev_obs.get("remainingPct") or 0.0) - rem
        if delta_units > 0.05 and delta_pct >= 3.0:
            implied = delta_units / (delta_pct / 100.0)
            if 1.0 <= implied <= cur_limit * 5.0:
                weight = ((delta_pct / 100.0) ** 2) * 1.5
                samples.append(
                    {
                        "ts": cur_now,
                        "impliedLimit": round(implied, 3),
                        "weight": round(weight, 4),
                        "source": "delta",
                        "deltaPct": round(delta_pct, 1),
                    }
                )
                method = "delta"
                implied_limit = round(implied, 3)

    # Case B: Absolute / Exhausted calibration when no valid delta sample was produced
    if method == "baseline_only":
        has_nonzero_baseline = (
            b_sub.get(offset_cycle_key) == cycle_start_iso and float(b_sub.get(offset_key) or 0.0) > 0.0
        )
        if source == "auto_exhausted" and family_used_units > 0:
            implied = float(family_used_units) / (real_used_pct / 100.0) if real_used_pct > 0 else 0.0
            if 0.20 * cur_limit <= implied <= 3.0 * cur_limit:
                samples.append(
                    {
                        "ts": cur_now,
                        "impliedLimit": round(implied, 3),
                        "weight": 2.0,
                        "source": "auto_exhausted",
                        "deltaPct": round(real_used_pct, 1),
                    }
                )
                method = "auto_exhausted"
                implied_limit = round(implied, 3)
        elif (
            family_used_units > 0
            and real_used_pct >= 5.0
            and (force_absolute or not has_nonzero_baseline or not samples)
        ):
            implied = float(family_used_units) / (real_used_pct / 100.0)
            if implied >= 1.0:
                weight = (real_used_pct / 100.0) ** 2
                if real_used_pct < 15.0:
                    weight *= 0.5
                samples.append(
                    {
                        "ts": cur_now,
                        "impliedLimit": round(implied, 3),
                        "weight": round(weight, 4),
                        "source": "absolute",
                        "deltaPct": round(real_used_pct, 1),
                    }
                )
                method = "absolute"
                implied_limit = round(implied, 3)

    samples = samples[-25:]
    new_limit = cur_limit
    confidence = int(b_sub.get(conf_key) or 0)

    if samples:
        total_w = 0.0
        weighted_sum = 0.0
        for s in samples:
            age_days = max(0.0, (cur_now - float(s.get("ts") or cur_now)) / 86400.0)
            decay = 0.5 ** (age_days / 30.0)
            w = float(s.get("weight") or 0.0) * decay
            if w > 0:
                total_w += w
                weighted_sum += float(s.get("impliedLimit") or cur_limit) * w
        if total_w > 0:
            new_limit = max(1.0, round(weighted_sum / total_w, 3))
            b_sub[limit_key] = new_limit
            updated_capacity = method != "baseline_only"
            confidence = min(99, int(round(100.0 * (1.0 - math.exp(-total_w * 2.2)))))

    b_sub[samples_key] = samples
    b_sub[conf_key] = confidence

    # Always align baselineOffset for the active cycle so live gauge matches real Antigravity %
    target_units = new_limit * (real_used_pct / 100.0)
    offset = max(0.0, round(target_units - float(family_used_units), 3))
    b_sub[offset_key] = offset
    b_sub[offset_cycle_key] = cycle_start_iso

    b_sub[obs_key] = {
        "ts": cur_now,
        "cycleStart": cycle_start_iso,
        "familyUsedUnits": round(float(family_used_units), 3),
        "remainingPct": round(rem, 1),
    }

    return {
        "window": w_suf,
        "updatedCapacity": updated_capacity,
        "method": method,
        "impliedLimit": implied_limit,
        "newLimit": new_limit,
        "baselineOffset": offset,
        "confidence": confidence,
        "sampleCount": len(samples),
    }


def evaluate_policy(
    account_status: dict[str, Any],
    raw_model: str = "",
    is_subagent_heavy: bool = False,
) -> dict[str, Any]:
    """Evaluate enforcement action ('allow' | 'warn' | 'block') for an account and model."""
    display_name = str(account_status.get("displayName") or account_status.get("id") or "Аккаунт")
    enabled = bool(account_status.get("enabled", True))
    mode = str(account_status.get("enforcementMode") or "hard_block")
    if mode not in ENFORCEMENT_MODES:
        mode = "hard_block"

    warn1 = float(account_status.get("warnPct1") or 80.0)
    warn2 = float(account_status.get("warnPct2") or 95.0)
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

    if p7 >= p5:
        win_key = "7d"
        win_label = "7-дневный"
        win = w7
        personal_pct = p7
    else:
        win_key = "5h"
        win_label = "5-часовой"
        win = w5
        personal_pct = p5

    share_pct = float(win.get("sharePct") or 50.0)
    used_of_plan = float(win.get("planPct") or 0.0)
    reset_in_sec = int(win.get("resetInSec") or 0)
    reset_str = format_duration_ru(reset_in_sec) if reset_in_sec > 0 else "после начала нового цикла"
    heavy = is_heavy_model(raw_model) or bool(is_subagent_heavy)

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
        # warn_only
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
