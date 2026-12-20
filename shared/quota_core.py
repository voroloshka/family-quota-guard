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
    ("gpt-5", (2.0, 0.10, 10.0), "GPT-5"),
    ("gpt-4.1", (1.33, 0.067, 6.67), "GPT-4.1"),
    ("gpt-4o", (1.33, 0.067, 6.67), "GPT-4o"),
    ("o3", (2.0, 0.10, 10.0), "OpenAI o3"),
    ("o4", (1.33, 0.067, 6.67), "OpenAI o4"),
    ("o1", (2.67, 0.133, 13.33), "OpenAI o1"),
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
    "ultra_5x": {"label": "Google AI Ultra (5x)", "limit5h": 96.0, "limit7d": 320.0},
    "ultra_20x": {"label": "Google AI Ultra (20x)", "limit5h": 384.0, "limit7d": 1280.0},
    "pro": {"label": "Google AI Pro", "limit5h": 19.2, "limit7d": 64.0},
    "custom": {"label": "Custom", "limit5h": 96.0, "limit7d": 320.0},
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
    end_iso: str | None = None,
) -> tuple[float | None, int, bool]:
    """Compute (cycle_start_ts, reset_in_sec, active) for 5h or 7d window."""
    cur_now = time.time() if now is None else now
    sorted_ts = sorted(t for t in events_ts if t <= cur_now)

    end_ts = parse_iso_ts(end_iso) if end_iso else 0.0
    if end_ts > cur_now:
        cycle_start = end_ts - duration_sec
        reset_in_sec = max(0, int(end_ts - cur_now))
        return cycle_start, reset_in_sec, True

    if 0.0 < end_ts <= cur_now:
        cutoff = max(end_ts, cur_now - duration_sec)
        active_ts = [t for t in sorted_ts if cutoff <= t <= cur_now]
        if active_ts:
            cycle_start = active_ts[0]
            reset_in_sec = max(0, int((cycle_start + duration_sec) - cur_now))
            return cycle_start, reset_in_sec, True
        return None, 0, False

    anchor_ts = parse_iso_ts(anchor_iso) if anchor_iso else 0.0
    if anchor_ts > 0 and cur_now < anchor_ts + duration_sec:
        reset_in_sec = max(0, int((anchor_ts + duration_sec) - cur_now))
        return anchor_ts, reset_in_sec, True

    cutoff = cur_now - duration_sec
    if anchor_ts > 0 and anchor_ts + duration_sec > cutoff:
        cutoff = max(cutoff, anchor_ts + duration_sec)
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
    min_ts = time.time() - (WINDOW_7D_SEC + 86400)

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
            seen_counts: dict[str, int] = {}
            if isinstance(rec, dict):
                prev_offset = int(rec.get("offset") or 0)
                if 0 <= prev_offset <= st.st_size:
                    offset = prev_offset
                if isinstance(rec.get("seen_counts"), dict) and offset > 0:
                    seen_counts = dict(rec["seen_counts"])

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
                        ev_type = obj.get("type")
                        if ev_type and ev_type != "PLANNER_RESPONSE":
                            continue
                        ev_status = obj.get("status")
                        if ev_status and ev_status != "DONE":
                            continue
                        model = obj.get("model")
                        if not model:
                            continue
                        in_tok = int(obj.get("input_tokens") or 0) + int(
                            obj.get("cache_creation_input_tokens") or obj.get("cache_write_tokens") or 0
                        )
                        cache_tok = int(obj.get("cache_read_tokens") or 0)
                        out_tok = int(obj.get("output_tokens") or 0) + int(
                            obj.get("thinking_tokens") or obj.get("reasoning_tokens") or 0
                        )
                        if in_tok == 0 and cache_tok == 0 and out_tok == 0:
                            continue
                        created_at = str(obj.get("created_at") or "")
                        ts = parse_iso_ts(created_at)
                        if ts <= 0 or ts < min_ts:
                            continue
                        raw_model = str(model)
                        label, weights = classify_model(raw_model)
                        bucket = classify_bucket(raw_model)
                        units = estimate_quota_units(in_tok, cache_tok, out_tok, weights)
                        conv_id = entry.name
                        step_key = str(obj.get("step_index") if obj.get("step_index") is not None else "")
                        base_key = f"{conv_id}|{step_key}|{created_at}|{raw_model}|{in_tok}|{cache_tok}|{out_tok}"
                        occ = int(seen_counts.get(base_key, 0))
                        seen_counts[base_key] = occ + 1
                        seed = f"v2|{base_key}|{occ}"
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

            if len(seen_counts) > 500:
                recent_keys = list(seen_counts.keys())[-300:]
                seen_counts = {k: seen_counts[k] for k in recent_keys}

            new_files[key] = {
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "offset": end_offset,
                "seen_counts": seen_counts,
            }

    events.sort(key=lambda e: float(e.get("ts") or 0.0))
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
    reset_iso: str | None = None,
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

    rem = max(0.0, min(100.0, float(remaining_pct)))
    real_used_pct = max(0.0, 100.0 - rem)
    b_sub[rem_key] = round(rem, 2)

    cur_limit = float(b_sub.get(limit_key) or (96.0 if w_suf == "5h" else 320.0))
    samples = list(b_sub.get(samples_key) or [])
    prev_obs = b_sub.get(obs_key) if isinstance(b_sub.get(obs_key), dict) else None

    method = "baseline_only"
    implied_limit: float | None = None
    updated_capacity = False

    same_cycle = False
    if prev_obs is not None and cur_now > float(prev_obs.get("ts") or 0.0):
        if reset_iso and prev_obs.get("resetIso"):
            same_cycle = prev_obs.get("resetIso") == reset_iso
        elif cycle_start_iso and prev_obs.get("cycleStart"):
            same_cycle = prev_obs.get("cycleStart") == cycle_start_iso

    # Case A: Delta calibration (cancels out untracked usage before plugin install)
    if same_cycle and prev_obs is not None:
        delta_units = float(family_used_units) - float(prev_obs.get("familyUsedUnits") or 0.0)
        delta_pct = float(prev_obs.get("remainingPct") or 0.0) - rem
        if source == "ls_auto":
            if delta_units >= 0.25 and delta_pct >= 0.5:
                ppu_min, ppu_max = (0.15, 6.0) if w_suf == "5h" else (0.04, 2.0)
                raw_ppu = max(ppu_min, min(ppu_max, delta_pct / delta_units))
                ppu_key = f"pctPerUnit{w_suf}"
                prev_ppu = float(b_sub.get(ppu_key) or 0.0)
                b_sub[ppu_key] = round((0.7 * prev_ppu + 0.3 * raw_ppu) if prev_ppu > 0 else raw_ppu, 4)
                method = "ls_rate"
        else:
            min_delta_units = 0.15
            min_delta_pct = 2.5
            min_impl, max_impl = (10.0, 2000.0) if w_suf == "5h" else (30.0, 8000.0)
            if delta_units >= min_delta_units and delta_pct >= min_delta_pct:
                implied = delta_units / (delta_pct / 100.0)
                if min_impl <= implied <= max_impl:
                    weight = min(3.0, ((delta_pct / 10.0) ** 1.5))
                    samples.append(
                        {
                            "ts": cur_now,
                            "impliedLimit": round(implied, 3),
                            "weight": round(weight, 4),
                            "source": "delta",
                            "deltaPct": round(delta_pct, 2),
                        }
                    )
                    method = "delta"
                    implied_limit = round(implied, 3)

    # Case B: Initial absolute or verified exhausted calibration (never for ls_auto)
    if method == "baseline_only" and source != "ls_auto":
        active_offset = float(b_sub.get(offset_key) or 0.0) if b_sub.get(offset_cycle_key) == cycle_start_iso else 0.0
        if source == "auto_exhausted" and rem <= 1.0 and family_used_units >= 0.65 * cur_limit and active_offset == 0.0:
            implied = float(family_used_units) / max(0.01, real_used_pct / 100.0)
            if 0.40 * cur_limit <= implied <= 3.0 * cur_limit:
                samples.append(
                    {
                        "ts": cur_now,
                        "impliedLimit": round(implied, 3),
                        "weight": 1.5,
                        "source": "auto_exhausted",
                        "deltaPct": round(real_used_pct, 2),
                    }
                )
                method = "auto_exhausted"
                implied_limit = round(implied, 3)
        elif (force_absolute or not samples) and family_used_units >= 5.0 and real_used_pct >= 10.0:
            implied = float(family_used_units) / (real_used_pct / 100.0)
            if implied >= 10.0:
                samples.append(
                    {
                        "ts": cur_now,
                        "impliedLimit": round(implied, 3),
                        "weight": 0.25,
                        "source": "absolute",
                        "deltaPct": round(real_used_pct, 2),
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
            all_ls_delta = all(s.get("source") == "ls_delta" for s in samples)
            if all_ls_delta and total_w < 0.35:
                default_limit = 96.0 if w_suf == "5h" else 320.0
                prior_w = 0.25
                new_limit = max(1.0, round((default_limit * prior_w + weighted_sum) / (prior_w + total_w), 3))
            else:
                new_limit = max(1.0, round(weighted_sum / total_w, 3))
            b_sub[limit_key] = new_limit
            updated_capacity = method != "baseline_only"
            confidence = min(99, int(round(100.0 * (1.0 - math.exp(-total_w * 2.2)))))

    b_sub[samples_key] = samples
    b_sub[conf_key] = confidence

    target_units = new_limit * (real_used_pct / 100.0)
    offset = round(target_units - float(family_used_units), 3)
    b_sub[offset_key] = offset
    b_sub[offset_cycle_key] = cycle_start_iso

    should_update_obs = (
        prev_obs is None
        or not same_cycle
        or method != "baseline_only"
        or rem < float(prev_obs.get("remainingPct") or 0.0) - 0.01
    )
    if should_update_obs:
        b_sub[obs_key] = {
            "ts": cur_now,
            "cycleStart": cycle_start_iso,
            "resetIso": reset_iso,
            "familyUsedUnits": round(float(family_used_units), 3),
            "remainingPct": round(rem, 4),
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


def _extract_ls_windows(b_info: dict[str, Any], cur_now: float) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(b_info.get("5h"), dict) or isinstance(b_info.get("7d"), dict):
        return [(wk, b_info[wk]) for wk in ("5h", "7d") if isinstance(b_info.get(wk), dict)]
    reset_iso = str(b_info.get("resetTime") or "").strip()
    reset_ts = parse_iso_ts(reset_iso) if reset_iso else 0.0
    if reset_ts > cur_now:
        wk = "5h" if (reset_ts - cur_now) <= WINDOW_5H_SEC + 300 else "7d"
        return [(wk, b_info)]
    if not reset_iso or reset_iso.startswith("1970-") or reset_ts <= 0.0:
        return [("5h", b_info)]
    return []


def preview_sub_with_ls_bounds(
    sub: dict[str, Any],
    ls_snapshot: dict[str, Any] | None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Return a shallow-cloned subscription dict with active LS window bounds applied."""
    cloned = dict(sub or {})
    for bkey in ("gemini", "claudeGpt"):
        cloned[bkey] = dict(cloned.get(bkey) or {})
    if not isinstance(ls_snapshot, dict):
        return cloned
    buckets_in = ls_snapshot.get("buckets")
    if not isinstance(buckets_in, dict):
        return cloned
    cur_now = time.time() if now_ts is None else float(now_ts)
    for bkey in ("gemini", "claudeGpt"):
        b_info = buckets_in.get(bkey)
        if not isinstance(b_info, dict):
            continue
        b_sub = cloned[bkey]
        for win_key, w_info in _extract_ls_windows(b_info, cur_now):
            reset_iso = str(w_info.get("resetTime") or "").strip()
            reset_ts = parse_iso_ts(reset_iso) if reset_iso else 0.0
            if reset_ts > cur_now:
                if win_key == "5h":
                    b_sub["session5hEnd"] = reset_iso
                    b_sub["session5hStart"] = utc_iso(reset_ts - WINDOW_5H_SEC)
                else:
                    b_sub["weekly7dEnd"] = reset_iso
                    b_sub["weekly7dStart"] = utc_iso(reset_ts - WINDOW_7D_SEC)
    return cloned


def apply_ls_snapshot_to_sub(
    sub: dict[str, Any],
    ls_snapshot: dict[str, Any] | None,
    is_admin_account: bool,
    pool_tracked: dict[str, dict[str, float]],
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Apply live Antigravity Language Server quotaInfo snapshot to subscription state."""
    if not isinstance(ls_snapshot, dict):
        return {"applied": False, "reason": "empty"}
    buckets_in = ls_snapshot.get("buckets")
    if not isinstance(buckets_in, dict) or not buckets_in:
        return {"applied": False, "reason": "no_buckets"}

    cur_now = time.time() if now_ts is None else float(now_ts)
    google_email = str(ls_snapshot.get("googleEmail") or "").strip().lower()
    primary_email = str(sub.get("primaryGoogleEmail") or "").strip().lower()

    if not google_email and not is_admin_account and primary_email:
        known_resets = set()
        for bk in ("gemini", "claudeGpt"):
            bs = sub.get(bk) if isinstance(sub.get(bk), dict) else {}
            for rk in ("live5hResetIso", "live7dResetIso"):
                if bs.get(rk):
                    known_resets.add(str(bs[rk]))
        matched_reset = False
        for bk in ("gemini", "claudeGpt"):
            bi = buckets_in.get(bk)
            if isinstance(bi, dict):
                for _, wi in _extract_ls_windows(bi, cur_now):
                    rt = str(wi.get("resetTime") or "").strip()
                    if rt and rt in known_resets:
                        matched_reset = True
                        break
            if matched_reset:
                break
        if not matched_reset:
            return {"applied": False, "ignored": "missing_email_non_admin"}

    if google_email:
        if is_admin_account or not primary_email:
            sub["primaryGoogleEmail"] = google_email
            primary_email = google_email
        elif primary_email != google_email:
            return {"applied": False, "ignored": "non_primary_email", "googleEmail": google_email}

    results: list[dict[str, Any]] = []
    for bkey in ("gemini", "claudeGpt"):
        b_info = buckets_in.get(bkey)
        if not isinstance(b_info, dict):
            continue
        b_sub = sub.setdefault(bkey, {})
        tracked = pool_tracked.get(bkey) or {}

        for win_key, w_info in _extract_ls_windows(b_info, cur_now):
            rem_frac = max(
                0.0,
                min(1.0, float(w_info["remainingFraction"]) if w_info.get("remainingFraction") is not None else 1.0),
            )
            rem_pct = round(rem_frac * 100.0, 4)
            reset_iso = str(w_info.get("resetTime") or "").strip()
            reset_ts = parse_iso_ts(reset_iso) if reset_iso else 0.0

            is_5h = win_key == "5h"
            end_k = "session5hEnd" if is_5h else "weekly7dEnd"
            start_k = "session5hStart" if is_5h else "weekly7dStart"
            off_k = "baselineOffset5h" if is_5h else "baselineOffset7d"
            off_c_k = "baselineCycle5hStart" if is_5h else "baselineCycle7dStart"
            live_rem_k = "live5hRemainingPct" if is_5h else "live7dRemainingPct"
            live_rst_k = "live5hResetIso" if is_5h else "live7dResetIso"
            live_upd_k = "live5hUpdatedAt" if is_5h else "live7dUpdatedAt"
            last_rem_k = "lastRealRemaining5h" if is_5h else "lastRealRemaining7d"
            lim_k = "limit5h" if is_5h else "limit7d"
            conf_k = "confidence5h" if is_5h else "confidence7d"
            smp_k = "samples5h" if is_5h else "samples7d"
            split_k = "baselineSplit5h" if is_5h else "baselineSplit7d"

            # Case A: Idle 100% window (epoch / missing resetTime)
            if (not reset_iso or reset_iso.startswith("1970-") or reset_ts <= 0.0) and rem_pct >= 99.9:
                b_sub[end_k] = None
                b_sub[start_k] = None
                b_sub[off_k] = 0.0
                b_sub[off_c_k] = None
                b_sub.pop(split_k, None)
                b_sub[live_rem_k] = 100.0
                b_sub[live_rst_k] = None
                b_sub[live_upd_k] = utc_iso(cur_now)
                b_sub[last_rem_k] = 100.0
                results.append(
                    {
                        "bucket": bkey,
                        "window": win_key,
                        "updatedCapacity": False,
                        "method": "idle_100",
                        "impliedLimit": None,
                        "newLimit": float(b_sub.get(lim_k) or (96.0 if is_5h else 320.0)),
                        "baselineOffset": 0.0,
                        "confidence": int(b_sub.get(conf_k) or 0),
                        "sampleCount": len(b_sub.get(smp_k) or []),
                    }
                )
                continue

            # Case C: Expired timestamp
            if reset_ts <= cur_now:
                continue

            # Case B: Active countdown window
            win_sec = WINDOW_5H_SEC if is_5h else WINDOW_7D_SEC
            cycle_start_iso = utc_iso(reset_ts - win_sec)
            prev_end = b_sub.get(end_k)
            if prev_end and prev_end != reset_iso:
                b_sub[off_k] = 0.0
                b_sub[off_c_k] = None
                b_sub.pop(split_k, None)
            b_sub[end_k] = reset_iso
            b_sub[start_k] = cycle_start_iso
            b_sub[live_rem_k] = rem_pct
            b_sub[live_rst_k] = reset_iso
            b_sub[live_upd_k] = utc_iso(cur_now)
            tracked_val = float(tracked.get("tracked5h" if is_5h else "tracked7d") or 0.0)
            res = apply_smart_calibration(
                b_sub,
                win_key,
                tracked_val,
                cycle_start_iso,
                rem_pct,
                now_ts=cur_now,
                source="ls_auto",
                reset_iso=reset_iso,
            )
            results.append({"bucket": bkey, **res})

    if results:
        sub["calibrated"] = True
        sub["lastCalibratedAt"] = utc_iso(cur_now)
        sub["lastLsSyncAt"] = utc_iso(cur_now)
        sub["lastCalibrationResult"] = results

    return {"applied": bool(results), "results": results}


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


_HIGH_COMPLEXITY_KW = (
    "рефактор", "переработ", "деплой", "тест", "анализ", "все файл",
    "refactor", "deploy", "architect", "e2e", "migrate",
)
_MED_COMPLEXITY_KW = (
    "исправ", "добав", "обнов", "сделай", "напиш", "провер",
    "fix", "add", "update", "implement", "build",
)


def estimate_task_cost(
    raw_model: str,
    user_prompt: str = "",
    transcript_path: str | Path | None = None,
    pct_per_unit_5h: float | None = None,
    pct_per_unit_7d: float | None = None,
    is_subagent: bool = False,
) -> dict[str, Any]:
    """Locally estimate tokens, units, and expected Google % for an upcoming task (<2 ms)."""
    prev_total = 0
    if transcript_path:
        try:
            tp = Path(transcript_path)
            if tp.is_file():
                sz = tp.stat().st_size
                with tp.open("rb") as f:
                    if sz > 32768:
                        f.seek(sz - 32768)
                    tail = f.read().decode("utf-8", errors="replace")
                for ln in reversed(tail.splitlines()):
                    if '"PLANNER_RESPONSE"' in ln and '"input_tokens"' in ln:
                        try:
                            obj = json.loads(ln)
                            p_in = int(obj.get("input_tokens") or 0)
                            p_cache = int(obj.get("cache_read_tokens") or 0)
                            p_out = int(obj.get("output_tokens") or 0)
                            if p_in + p_cache + p_out > 0:
                                prev_total = p_in + p_cache + p_out
                                break
                        except Exception:
                            continue
        except OSError:
            pass

    has_prior_turns = prev_total > 0
    context_tokens = max(8000, prev_total) if has_prior_turns else 12000
    prompt_str = user_prompt or ""
    prompt_tokens = max(40, int(round(len(prompt_str) / 3.2)))
    low_p = prompt_str.lower()

    if is_subagent or len(prompt_str) > 500 or any(k in low_p for k in _HIGH_COMPLEXITY_KW):
        complexity, est_calls, out_per_call, extra_in = "high", 6.0, 2400, 3000
    elif len(prompt_str) > 140 or any(k in low_p for k in _MED_COMPLEXITY_KW):
        complexity, est_calls, out_per_call, extra_in = "medium", 3.5, 1500, 1800
    else:
        complexity, est_calls, out_per_call, extra_in = "low", 1.5, 750, 500

    low_m = (raw_model or "").lower()
    if "xhigh" in low_m or "max" in low_m:
        effort_mult = 2.0
    elif "high" in low_m:
        effort_mult = 1.5
    elif "low" in low_m or "lite" in low_m:
        effort_mult = 0.65
    else:
        effort_mult = 1.0

    if has_prior_turns:
        est_cache_tokens = int(round(est_calls * context_tokens))
        est_new_input_tokens = int(round(prompt_tokens + est_calls * extra_in))
    else:
        est_new_input_tokens = int(round(context_tokens + prompt_tokens + max(0.0, est_calls - 1.0) * extra_in))
        est_cache_tokens = int(round(max(0.0, est_calls - 1.0) * (context_tokens + prompt_tokens)))

    est_output_tokens = int(round(est_calls * out_per_call * effort_mult))
    est_uncached_tokens = est_new_input_tokens + est_output_tokens
    est_total_tokens = est_uncached_tokens + est_cache_tokens

    model_label, weights = classify_model(raw_model)
    bucket = classify_bucket(raw_model)
    est_units = round(estimate_quota_units(est_new_input_tokens, est_cache_tokens, est_output_tokens, weights), 3)

    ppu5 = float(pct_per_unit_5h) if (pct_per_unit_5h and float(pct_per_unit_5h) > 0) else 1.05
    ppu7 = float(pct_per_unit_7d) if (pct_per_unit_7d and float(pct_per_unit_7d) > 0) else 0.32
    est_plan_pct_5h = round(est_units * ppu5, 2)
    est_plan_pct_7d = round(est_units * ppu7, 2)

    return {
        "bucket": bucket,
        "modelLabel": model_label,
        "complexity": complexity,
        "estCalls": est_calls,
        "contextTokens": context_tokens,
        "estNewInputTokens": est_new_input_tokens,
        "estCacheTokens": est_cache_tokens,
        "estOutputTokens": est_output_tokens,
        "estUncachedTokens": est_uncached_tokens,
        "estTotalTokens": est_total_tokens,
        "estUnits": est_units,
        "estPlanPct5h": est_plan_pct_5h,
        "estPlanPct7d": est_plan_pct_7d,
    }
