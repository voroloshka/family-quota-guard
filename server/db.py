#!/usr/bin/env python3
"""SQLite (WAL mode) persistence & quota aggregation for Family Quota Guard."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.quota_core import (  # noqa: E402
    ENFORCEMENT_MODES,
    SUBSCRIPTION_PRESETS,
    WINDOW_5H_SEC,
    WINDOW_7D_SEC,
    apply_smart_calibration,
    compute_cycle_bounds,
    parse_duration_to_sec,
    utc_iso,
)


def _hash_secret(secret: str, salt: str | None = None) -> tuple[str, str]:
    s = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), s.encode("utf-8"), 120_000).hex()
    return s, digest


def _verify_secret(secret: str, salt: str, expected_hash: str) -> bool:
    if not secret or not salt or not expected_hash:
        return False
    _, digest = _hash_secret(secret, salt)
    return hmac.compare_digest(digest, expected_hash)


def _hash_account_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    if not s:
        s = "member"
    return s[:24]


class QuotaDatabase:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "quota_guard.db"
        self.bootstrap_path = self.data_dir / "admin-bootstrap.json"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._bootstrap_defaults()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    email TEXT NOT NULL DEFAULT '',
                    token_hash TEXT UNIQUE NOT NULL,
                    token_preview TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    gemini_5h_pct REAL NOT NULL DEFAULT 50.0,
                    gemini_7d_pct REAL NOT NULL DEFAULT 50.0,
                    claude_5h_pct REAL NOT NULL DEFAULT 50.0,
                    claude_7d_pct REAL NOT NULL DEFAULT 50.0,
                    enforcement_mode TEXT NOT NULL DEFAULT 'hard_block',
                    warn_pct_1 REAL NOT NULL DEFAULT 80.0,
                    warn_pct_2 REAL NOT NULL DEFAULT 95.0,
                    block_heavy_subagents INTEGER NOT NULL DEFAULT 1,
                    bonus_gemini_5h REAL NOT NULL DEFAULT 0.0,
                    bonus_gemini_7d REAL NOT NULL DEFAULT 0.0,
                    bonus_claude_5h REAL NOT NULL DEFAULT 0.0,
                    bonus_claude_7d REAL NOT NULL DEFAULT 0.0,
                    last_seen_at TEXT,
                    last_hostname TEXT,
                    last_model TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    event_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    conv_id TEXT NOT NULL DEFAULT '',
                    ts REAL NOT NULL,
                    raw_model TEXT NOT NULL DEFAULT '',
                    model_label TEXT NOT NULL DEFAULT '',
                    bucket TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    quota_units REAL NOT NULL DEFAULT 0.0
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_acc_bucket_ts ON usage_events(account_id, bucket, ts);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_bucket_ts ON usage_events(bucket, ts);")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    account_id TEXT,
                    event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(id DESC);")
            self._conn.commit()

    def _get_setting(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        try:
            val = json.loads(row["value_json"])
            return val if isinstance(val, dict) else None
        except Exception:
            return None

    def _set_setting(self, key: str, value: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO settings(key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """,
            (key, json.dumps(value, ensure_ascii=False), utc_iso()),
        )

    def _log_audit(self, account_id: str | None, event_type: str, details: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(ts, account_id, event_type, details_json) VALUES (?, ?, ?, ?)",
            (utc_iso(), account_id, event_type, json.dumps(details, ensure_ascii=False)),
        )

    def _bootstrap_defaults(self) -> None:
        with self._lock:
            now_iso = utc_iso()
            if self._get_setting("subscription") is None:
                preset = SUBSCRIPTION_PRESETS["ultra_5x"]
                sub = {
                    "plan": "ultra_5x",
                    "planLabel": preset["label"],
                    "calibrated": False,
                    "autoCalibrateOnExhausted": True,
                    "lastCalibratedAt": None,
                    "lastExhaustedAlert": None,
                    "gemini": {
                        "limit5h": preset["limit5h"],
                        "limit7d": preset["limit7d"],
                        "session5hStart": None,
                        "weekly7dStart": None,
                        "lastRealRemaining5h": None,
                        "lastRealRemaining7d": None,
                    },
                    "claudeGpt": {
                        "limit5h": preset["limit5h"],
                        "limit7d": preset["limit7d"],
                        "session5hStart": None,
                        "weekly7dStart": None,
                        "lastRealRemaining5h": None,
                        "lastRealRemaining7d": None,
                    },
                }
                self._set_setting("subscription", sub)

            if self._get_setting("defaults") is None:
                self._set_setting(
                    "defaults",
                    {
                        "defaultSharePct": 50.0,
                        "defaultEnforcementMode": "hard_block",
                        "warnPct1": 80.0,
                        "warnPct2": 95.0,
                        "blockHeavySubagents": True,
                        "offlineBehavior": "use_cache",
                    },
                )

            if self._get_setting("auth") is None:
                admin_token = os.environ.get("QUOTA_ADMIN_TOKEN") or ("fqg_adm_" + secrets.token_hex(16))
                salt, token_hash = _hash_secret(admin_token)
                pin = os.environ.get("QUOTA_ADMIN_PIN", "").strip()
                pin_salt, pin_hash = _hash_secret(pin) if pin else ("", "")
                self._set_setting(
                    "auth",
                    {
                        "adminTokenSalt": salt,
                        "adminTokenHash": token_hash,
                        "adminPinSalt": pin_salt,
                        "adminPinHash": pin_hash,
                        "hasPin": bool(pin),
                    },
                )

                # Create default admin account if none exist
                existing = self._conn.execute("SELECT COUNT(*) AS cnt FROM accounts").fetchone()["cnt"]
                admin_acct_token = ""
                if existing == 0:
                    admin_acct_token = "fqg_usr_" + secrets.token_hex(16)
                    self._conn.execute(
                        """
                        INSERT INTO accounts(
                            id, display_name, email, token_hash, token_preview,
                            is_admin, enabled, gemini_5h_pct, gemini_7d_pct,
                            claude_5h_pct, claude_7d_pct, enforcement_mode,
                            warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                        ) VALUES (?, ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)
                        """,
                        (
                            "admin",
                            "Администратор",
                            "",
                            _hash_account_token(admin_acct_token),
                            admin_acct_token[:12] + "...",
                            now_iso,
                        ),
                    )
                    self._log_audit("admin", "account_created", {"displayName": "Администратор", "isAdmin": True})

                self._conn.commit()
                try:
                    self.bootstrap_path.write_text(
                        json.dumps(
                            {
                                "createdAt": now_iso,
                                "adminToken": admin_token,
                                "adminAccountId": "admin",
                                "adminAccountToken": admin_acct_token,
                                "note": "Keep this file secret. Admin can also set a PIN in the Admin UI.",
                            },
                            indent=2,
                            ensure_ascii=False,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                except OSError:
                    pass
            else:
                self._conn.commit()

    def verify_admin(self, credential: str) -> bool:
        if not credential:
            return False
        with self._lock:
            auth = self._get_setting("auth") or {}
        if _verify_secret(credential, str(auth.get("adminTokenSalt") or ""), str(auth.get("adminTokenHash") or "")):
            return True
        if auth.get("hasPin") and _verify_secret(
            credential, str(auth.get("adminPinSalt") or ""), str(auth.get("adminPinHash") or "")
        ):
            return True
        return False

    def authenticate_account(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        th = _hash_account_token(token.strip())
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE token_hash = ?", (th,)).fetchone()
            return dict(row) if row else None

    def get_subscription(self) -> dict[str, Any]:
        with self._lock:
            sub = self._get_setting("subscription") or {}
        return sub

    def get_defaults(self) -> dict[str, Any]:
        with self._lock:
            return self._get_setting("defaults") or {}

    def ingest_events(self, account_id: str, events: list[dict[str, Any]]) -> int:
        if not events:
            return 0
        inserted = 0
        with self._lock:
            for ev in events:
                eid = str(ev.get("event_id") or "")
                if not eid:
                    continue
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO usage_events(
                        event_id, account_id, conv_id, ts, raw_model, model_label,
                        bucket, input_tokens, cache_read_tokens, output_tokens, quota_units
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eid,
                        account_id,
                        str(ev.get("conv_id") or ""),
                        float(ev.get("ts") or time.time()),
                        str(ev.get("raw_model") or ""),
                        str(ev.get("model_label") or ""),
                        "claudeGpt" if ev.get("bucket") == "claudeGpt" else "gemini",
                        int(ev.get("input_tokens") or 0),
                        int(ev.get("cache_read_tokens") or 0),
                        int(ev.get("output_tokens") or 0),
                        float(ev.get("quota_units") or 0.0),
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
            self._conn.commit()
        return inserted

    def touch_account(self, account_id: str, hostname: str = "", model_name: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE accounts
                SET last_seen_at = ?,
                    last_hostname = CASE WHEN ? != '' THEN ? ELSE last_hostname END,
                    last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
                WHERE id = ?
                """,
                (utc_iso(), hostname, hostname, model_name, model_name, account_id),
            )
            self._conn.commit()

    def _compute_bucket_stats(
        self,
        sub: dict[str, Any],
        now: float,
        account_row: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute family pool stats AND optionally personal account stats for both buckets."""
        out: dict[str, Any] = {}
        for bucket in ("gemini", "claudeGpt"):
            b_sub = sub.get(bucket) or {}
            limit_5h = float(b_sub.get("limit5h") or 47.6)
            limit_7d = float(b_sub.get("limit7d") or 247.1)

            # Query last 8 days of events for this bucket (covers any 7d window)
            cutoff_fetch = now - (WINDOW_7D_SEC + 86400)
            rows = self._conn.execute(
                """
                SELECT account_id, ts, model_label, input_tokens, cache_read_tokens, output_tokens, quota_units
                FROM usage_events
                WHERE bucket = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (bucket, cutoff_fetch),
            ).fetchall()

            all_ts = [float(r["ts"]) for r in rows]
            s5_start, s5_reset, s5_active = compute_cycle_bounds(
                all_ts, b_sub.get("session5hStart"), WINDOW_5H_SEC, now
            )
            w7_start, w7_reset, w7_active = compute_cycle_bounds(
                all_ts, b_sub.get("weekly7dStart"), WINDOW_7D_SEC, now
            )

            def _agg(
                start_ts: float | None,
                limit_total: float,
                share_pct: float,
                bonus_units: float,
                baseline_offset: float,
                baseline_cycle_iso: str | None,
                confidence: int,
                sample_count: int,
            ) -> dict[str, Any]:
                fam_units = 0.0
                fam_tokens = 0
                fam_calls = 0
                acc_units = 0.0
                acc_tokens = 0
                acc_calls = 0
                by_model: dict[str, dict[str, Any]] = {}

                if start_ts is not None:
                    for r in rows:
                        ts_val = float(r["ts"])
                        if ts_val < start_ts or ts_val > now:
                            continue
                        u = float(r["quota_units"])
                        toks = int(r["input_tokens"]) + int(r["cache_read_tokens"]) + int(r["output_tokens"])
                        fam_units += u
                        fam_tokens += toks
                        fam_calls += 1
                        if account_row and r["account_id"] == account_row["id"]:
                            acc_units += u
                            acc_tokens += toks
                            acc_calls += 1
                            ml = str(r["model_label"] or "Unknown")
                            m = by_model.setdefault(ml, {"model": ml, "calls": 0, "tokens": 0, "units": 0.0})
                            m["calls"] += 1
                            m["tokens"] += toks
                            m["units"] += u

                cycle_iso = utc_iso(start_ts) if start_ts is not None else None
                active_offset = float(baseline_offset or 0.0) if (cycle_iso and baseline_cycle_iso == cycle_iso) else 0.0
                effective_fam_units = fam_units + active_offset

                personal_limit = max(0.001, (limit_total * (share_pct / 100.0)) + bonus_units)
                fam_pct = round((effective_fam_units / limit_total) * 100.0, 1) if limit_total > 0 else 0.0
                personal_pct = round((acc_units / personal_limit) * 100.0, 1) if account_row else fam_pct
                plan_pct = round((acc_units / limit_total) * 100.0, 1) if (account_row and limit_total > 0) else fam_pct

                models_sorted = sorted(by_model.values(), key=lambda x: x["units"], reverse=True)
                for m in models_sorted:
                    m["units"] = round(m["units"], 3)

                return {
                    "familyUsedUnits": round(effective_fam_units, 3),
                    "familyTrackedUnits": round(fam_units, 3),
                    "baselineOffsetUnits": round(active_offset, 3),
                    "confidence": int(confidence or 0),
                    "sampleCount": int(sample_count or 0),
                    "familyLimitUnits": round(limit_total, 3),
                    "familyPct": min(999.9, fam_pct),
                    "familyRemainingPct": max(0.0, round(100.0 - fam_pct, 1)),
                    "familyTokens": fam_tokens,
                    "familyCalls": fam_calls,
                    "usedUnits": round(acc_units, 3),
                    "personalLimitUnits": round(personal_limit, 3),
                    "sharePct": round(share_pct, 1),
                    "bonusUnits": round(bonus_units, 3),
                    "personalPct": personal_pct,
                    "personalRemainingPct": max(0.0, round(100.0 - personal_pct, 1)),
                    "planPct": plan_pct,
                    "tokens": acc_tokens,
                    "calls": acc_calls,
                    "byModel": models_sorted[:8],
                }

            if account_row:
                if bucket == "gemini":
                    sh5 = float(account_row["gemini_5h_pct"])
                    sh7 = float(account_row["gemini_7d_pct"])
                    b5 = float(account_row["bonus_gemini_5h"])
                    b7 = float(account_row["bonus_gemini_7d"])
                else:
                    sh5 = float(account_row["claude_5h_pct"])
                    sh7 = float(account_row["claude_7d_pct"])
                    b5 = float(account_row["bonus_claude_5h"])
                    b7 = float(account_row["bonus_claude_7d"])
            else:
                sh5 = sh7 = 100.0
                b5 = b7 = 0.0

            d5 = _agg(
                s5_start,
                limit_5h,
                sh5,
                b5,
                float(b_sub.get("baselineOffset5h") or 0.0),
                b_sub.get("baselineCycle5hStart"),
                int(b_sub.get("confidence5h") or 0),
                len(b_sub.get("samples5h") or []),
            )
            d5["resetInSec"] = s5_reset
            d5["active"] = s5_active
            d5["cycleStartIso"] = utc_iso(s5_start) if s5_start else None

            d7 = _agg(
                w7_start,
                limit_7d,
                sh7,
                b7,
                float(b_sub.get("baselineOffset7d") or 0.0),
                b_sub.get("baselineCycle7dStart"),
                int(b_sub.get("confidence7d") or 0),
                len(b_sub.get("samples7d") or []),
            )
            d7["resetInSec"] = w7_reset
            d7["active"] = w7_active
            d7["cycleStartIso"] = utc_iso(w7_start) if w7_start else None

            out[bucket] = {
                "label": "Claude / GPT" if bucket == "claudeGpt" else "Gemini",
                "session5h": d5,
                "weekly7d": d7,
                "lastRealRemaining5h": b_sub.get("lastRealRemaining5h"),
                "lastRealRemaining7d": b_sub.get("lastRealRemaining7d"),
            }
        return out

    def build_account_status(self, account_row: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        cur_now = time.time() if now is None else now
        with self._lock:
            sub = self._get_setting("subscription") or {}
            buckets = self._compute_bucket_stats(sub, cur_now, account_row)
            return {
                "id": account_row["id"],
                "displayName": account_row["display_name"],
                "email": account_row["email"],
                "tokenPreview": account_row["token_preview"],
                "isAdmin": bool(account_row["is_admin"]),
                "enabled": bool(account_row["enabled"]),
                "enforcementMode": account_row["enforcement_mode"],
                "warnPct1": float(account_row["warn_pct_1"]),
                "warnPct2": float(account_row["warn_pct_2"]),
                "blockHeavySubagents": bool(account_row["block_heavy_subagents"]),
                "gemini5hPct": float(account_row["gemini_5h_pct"]),
                "gemini7dPct": float(account_row["gemini_7d_pct"]),
                "claude5hPct": float(account_row["claude_5h_pct"]),
                "claude7dPct": float(account_row["claude_7d_pct"]),
                "bonusGemini5h": float(account_row["bonus_gemini_5h"]),
                "bonusGemini7d": float(account_row["bonus_gemini_7d"]),
                "bonusClaude5h": float(account_row["bonus_claude_5h"]),
                "bonusClaude7d": float(account_row["bonus_claude_7d"]),
                "lastSeenAt": account_row["last_seen_at"],
                "lastHostname": account_row["last_hostname"],
                "lastModel": account_row["last_model"],
                "createdAt": account_row["created_at"],
                "gemini": buckets["gemini"],
                "claudeGpt": buckets["claudeGpt"],
                "subscription": {
                    "plan": sub.get("plan", "ultra_5x"),
                    "planLabel": sub.get("planLabel", "Google AI Ultra (5x)"),
                    "calibrated": bool(sub.get("calibrated", False)),
                    "autoCalibrateOnExhausted": bool(sub.get("autoCalibrateOnExhausted", True)),
                    "lastCalibratedAt": sub.get("lastCalibratedAt"),
                },
            }

    def build_admin_overview(self, now: float | None = None) -> dict[str, Any]:
        cur_now = time.time() if now is None else now
        with self._lock:
            sub = self._get_setting("subscription") or {}
            defaults = self._get_setting("defaults") or {}
            auth = self._get_setting("auth") or {}
            family_pool = self._compute_bucket_stats(sub, cur_now, None)
            rows = self._conn.execute("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC").fetchall()
            accounts = [self.build_account_status(dict(r), cur_now) for r in rows]

            audit_rows = self._conn.execute(
                "SELECT id, ts, account_id, event_type, details_json FROM audit_log ORDER BY id DESC LIMIT 50"
            ).fetchall()
            audit = []
            for ar in audit_rows:
                try:
                    det = json.loads(ar["details_json"])
                except Exception:
                    det = {}
                audit.append(
                    {
                        "id": ar["id"],
                        "ts": ar["ts"],
                        "accountId": ar["account_id"],
                        "eventType": ar["event_type"],
                        "details": det,
                    }
                )

            return {
                "generatedAt": utc_iso(cur_now),
                "subscription": sub,
                "defaults": defaults,
                "hasAdminPin": bool(auth.get("hasPin", False)),
                "familyPool": family_pool,
                "accounts": accounts,
                "auditLog": audit,
            }

    def create_account(self, data: dict[str, Any]) -> tuple[dict[str, Any], str]:
        with self._lock:
            defaults = self._get_setting("defaults") or {}
            display_name = str(data.get("displayName") or "").strip()
            if not display_name:
                raise ValueError("displayName is required")

            base_id = _slugify(str(data.get("id") or display_name))
            cand_id = base_id
            idx = 2
            while self._conn.execute("SELECT 1 FROM accounts WHERE id = ?", (cand_id,)).fetchone():
                cand_id = f"{base_id}-{idx}"
                idx += 1

            raw_token = "fqg_usr_" + secrets.token_hex(16)
            default_pct = float(defaults.get("defaultSharePct") or 50.0)
            g5 = float(data.get("gemini5hPct", default_pct))
            g7 = float(data.get("gemini7dPct", default_pct))
            c5 = float(data.get("claude5hPct", default_pct))
            c7 = float(data.get("claude7dPct", default_pct))
            mode = str(data.get("enforcementMode") or defaults.get("defaultEnforcementMode") or "hard_block")
            if mode not in ENFORCEMENT_MODES:
                mode = "hard_block"

            warn1 = float(data.get("warnPct1", defaults.get("warnPct1") or 80.0))
            warn2 = float(data.get("warnPct2", defaults.get("warnPct2") or 95.0))
            block_sub = 1 if data.get("blockHeavySubagents", defaults.get("blockHeavySubagents", True)) else 0
            email = str(data.get("email") or "").strip()
            is_admin = 1 if data.get("isAdmin") else 0
            enabled = 1 if data.get("enabled", True) else 0

            self._conn.execute(
                """
                INSERT INTO accounts(
                    id, display_name, email, token_hash, token_preview,
                    is_admin, enabled, gemini_5h_pct, gemini_7d_pct,
                    claude_5h_pct, claude_7d_pct, enforcement_mode,
                    warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cand_id,
                    display_name,
                    email,
                    _hash_account_token(raw_token),
                    raw_token[:12] + "...",
                    is_admin,
                    enabled,
                    max(0.0, min(100.0, g5)),
                    max(0.0, min(100.0, g7)),
                    max(0.0, min(100.0, c5)),
                    max(0.0, min(100.0, c7)),
                    mode,
                    warn1,
                    warn2,
                    block_sub,
                    utc_iso(),
                ),
            )
            self._log_audit(cand_id, "account_created", {"displayName": display_name, "sharePct": g5, "mode": mode})
            self._conn.commit()
            row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (cand_id,)).fetchone())
            return self.build_account_status(row), raw_token

    def update_account(self, account_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")

            updates: dict[str, Any] = {}
            if "displayName" in data and str(data["displayName"]).strip():
                updates["display_name"] = str(data["displayName"]).strip()
            if "email" in data:
                updates["email"] = str(data["email"] or "").strip()
            if "enabled" in data:
                updates["enabled"] = 1 if data["enabled"] else 0
            for js_k, col in (
                ("gemini5hPct", "gemini_5h_pct"),
                ("gemini7dPct", "gemini_7d_pct"),
                ("claude5hPct", "claude_5h_pct"),
                ("claude7dPct", "claude_7d_pct"),
            ):
                if js_k in data:
                    updates[col] = max(0.0, min(100.0, float(data[js_k])))
            if "enforcementMode" in data and data["enforcementMode"] in ENFORCEMENT_MODES:
                updates["enforcement_mode"] = data["enforcementMode"]
            if "warnPct1" in data:
                updates["warn_pct_1"] = max(1.0, min(99.0, float(data["warnPct1"])))
            if "warnPct2" in data:
                updates["warn_pct_2"] = max(1.0, min(99.0, float(data["warnPct2"])))
            if "blockHeavySubagents" in data:
                updates["block_heavy_subagents"] = 1 if data["blockHeavySubagents"] else 0
            for js_k, col in (
                ("bonusGemini5h", "bonus_gemini_5h"),
                ("bonusGemini7d", "bonus_gemini_7d"),
                ("bonusClaude5h", "bonus_claude_5h"),
                ("bonusClaude7d", "bonus_claude_7d"),
            ):
                if js_k in data:
                    updates[col] = max(0.0, float(data[js_k]))

            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                vals = list(updates.values()) + [account_id]
                self._conn.execute(f"UPDATE accounts SET {set_clause} WHERE id = ?", vals)
                self._log_audit(account_id, "admin_update", {"fields": list(updates.keys())})
                self._conn.commit()

            new_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(new_row)

    def rotate_account_token(self, account_id: str) -> tuple[dict[str, Any], str]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            new_tok = "fqg_usr_" + secrets.token_hex(16)
            self._conn.execute(
                "UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?",
                (_hash_account_token(new_tok), new_tok[:12] + "...", account_id),
            )
            self._log_audit(account_id, "token_rotated", {})
            self._conn.commit()
            new_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(new_row), new_tok

    def reset_account_usage(self, account_id: str, bucket: str = "both") -> dict[str, Any]:
        """Clear recent usage events for a single account (admin reset)."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            if bucket in ("gemini", "claudeGpt"):
                self._conn.execute("DELETE FROM usage_events WHERE account_id = ? AND bucket = ?", (account_id, bucket))
            else:
                self._conn.execute("DELETE FROM usage_events WHERE account_id = ?", (account_id,))
            self._log_audit(account_id, "usage_reset", {"bucket": bucket})
            self._conn.commit()
            new_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(new_row)

    def delete_account(self, account_id: str) -> None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            if row["is_admin"]:
                raise ValueError("Cannot delete admin account")
            self._conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            self._log_audit(account_id, "account_deleted", {"displayName": row["display_name"]})
            self._conn.commit()

    def update_subscription(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            sub = self._get_setting("subscription") or {}
            defaults = self._get_setting("defaults") or {}
            auth = self._get_setting("auth") or {}

            plan = data.get("plan")
            if isinstance(plan, str) and plan in SUBSCRIPTION_PRESETS:
                preset = SUBSCRIPTION_PRESETS[plan]
                sub["plan"] = plan
                sub["planLabel"] = preset["label"]
                if plan != "custom":
                    for bk in ("gemini", "claudeGpt"):
                        sub[bk]["limit5h"] = preset["limit5h"]
                        sub[bk]["limit7d"] = preset["limit7d"]
                    sub["calibrated"] = False

            for bk in ("gemini", "claudeGpt"):
                b_in = data.get(bk)
                if isinstance(b_in, dict):
                    if "limit5h" in b_in and float(b_in["limit5h"]) > 0:
                        sub[bk]["limit5h"] = round(float(b_in["limit5h"]), 3)
                        sub["plan"] = "custom"
                        sub["planLabel"] = SUBSCRIPTION_PRESETS["custom"]["label"]
                    if "limit7d" in b_in and float(b_in["limit7d"]) > 0:
                        sub[bk]["limit7d"] = round(float(b_in["limit7d"]), 3)
                        sub["plan"] = "custom"
                        sub["planLabel"] = SUBSCRIPTION_PRESETS["custom"]["label"]

            if isinstance(data.get("defaults"), dict):
                din = data["defaults"]
                if "defaultSharePct" in din:
                    defaults["defaultSharePct"] = max(1.0, min(100.0, float(din["defaultSharePct"])))
                if "defaultEnforcementMode" in din and din["defaultEnforcementMode"] in ENFORCEMENT_MODES:
                    defaults["defaultEnforcementMode"] = din["defaultEnforcementMode"]
                if "offlineBehavior" in din and din["offlineBehavior"] in ("use_cache", "fail_closed", "fail_open"):
                    defaults["offlineBehavior"] = din["offlineBehavior"]
                self._set_setting("defaults", defaults)

            if "newAdminPin" in data:
                pin_val = str(data["newAdminPin"] or "").strip()
                if pin_val:
                    ps, ph = _hash_secret(pin_val)
                    auth["adminPinSalt"] = ps
                    auth["adminPinHash"] = ph
                    auth["hasPin"] = True
                else:
                    auth["adminPinSalt"] = ""
                    auth["adminPinHash"] = ""
                    auth["hasPin"] = False
                self._set_setting("auth", auth)

            if "autoCalibrateOnExhausted" in data:
                sub["autoCalibrateOnExhausted"] = bool(data["autoCalibrateOnExhausted"])

            self._set_setting("subscription", sub)
            self._log_audit("admin", "subscription_updated", {"plan": sub.get("plan")})
            self._conn.commit()
            return sub

    def calibrate_subscription(self, data: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        cur_now = time.time() if now is None else now
        with self._lock:
            sub = self._get_setting("subscription") or {}

            if data.get("resetCalibration"):
                plan = sub.get("plan") if sub.get("plan") in SUBSCRIPTION_PRESETS and sub.get("plan") != "custom" else "ultra_5x"
                preset = SUBSCRIPTION_PRESETS[plan]
                for bk in ("gemini", "claudeGpt"):
                    b = sub.setdefault(bk, {})
                    b["limit5h"] = preset["limit5h"]
                    b["limit7d"] = preset["limit7d"]
                    for k in (
                        "baselineOffset5h", "baselineCycle5hStart", "baselineOffset7d", "baselineCycle7dStart",
                        "lastObs5h", "lastObs7d", "samples5h", "samples7d", "confidence5h", "confidence7d",
                        "lastRealRemaining5h", "lastRealRemaining7d",
                    ):
                        b.pop(k, None)
                sub["calibrated"] = False
                sub["lastCalibratedAt"] = None
                self._set_setting("subscription", sub)
                self._log_audit("admin", "calibrate_reset", {"plan": plan})
                self._conn.commit()
                return sub

            bucket = "claudeGpt" if data.get("bucket") == "claudeGpt" else "gemini"
            b_sub = sub.setdefault(bucket, {})

            reset_anchor = data.get("resetAnchorWindow")
            if reset_anchor in ("5h", "both"):
                b_sub["session5hStart"] = utc_iso(cur_now)
            if reset_anchor in ("7d", "both"):
                b_sub["weekly7dStart"] = utc_iso(cur_now)

            r5_in = data.get("reset5hInSec")
            if r5_in is None and data.get("reset5hText"):
                r5_in = parse_duration_to_sec(str(data["reset5hText"]))
            if r5_in is not None:
                r5_sec = max(0, min(WINDOW_5H_SEC, int(r5_in)))
                b_sub["session5hStart"] = utc_iso(cur_now - (WINDOW_5H_SEC - r5_sec))

            r7_in = data.get("reset7dInSec")
            if r7_in is None and data.get("reset7dText"):
                r7_in = parse_duration_to_sec(str(data["reset7dText"]))
            if r7_in is not None:
                r7_sec = max(0, min(WINDOW_7D_SEC, int(r7_in)))
                b_sub["weekly7dStart"] = utc_iso(cur_now - (WINDOW_7D_SEC - r7_sec))

            pool = self._compute_bucket_stats(sub, cur_now, None)[bucket]
            source = str(data.get("source") or "manual")
            force_abs = bool(data.get("forceAbsolute", False))
            cal_results: list[dict[str, Any]] = []

            rem5 = data.get("remaining5hPct")
            if rem5 is not None:
                fam5_tracked = float(pool["session5h"].get("familyTrackedUnits", pool["session5h"]["familyUsedUnits"]))
                res5 = apply_smart_calibration(
                    b_sub,
                    "5h",
                    fam5_tracked,
                    pool["session5h"].get("cycleStartIso"),
                    float(rem5),
                    cur_now,
                    source=source,
                    force_absolute=force_abs,
                )
                cal_results.append(res5)
                if res5["updatedCapacity"] or res5["baselineOffset"] > 0:
                    sub["calibrated"] = True
                    sub["lastCalibratedAt"] = utc_iso(cur_now)

            rem7 = data.get("remaining7dPct")
            if rem7 is not None:
                fam7_tracked = float(pool["weekly7d"].get("familyTrackedUnits", pool["weekly7d"]["familyUsedUnits"]))
                res7 = apply_smart_calibration(
                    b_sub,
                    "7d",
                    fam7_tracked,
                    pool["weekly7d"].get("cycleStartIso"),
                    float(rem7),
                    cur_now,
                    source=source,
                    force_absolute=force_abs,
                )
                cal_results.append(res7)
                if res7["updatedCapacity"] or res7["baselineOffset"] > 0:
                    sub["calibrated"] = True
                    sub["lastCalibratedAt"] = utc_iso(cur_now)

            sub["lastCalibrationResult"] = cal_results
            self._set_setting("subscription", sub)
            self._log_audit(
                "admin",
                "calibrate",
                {
                    "bucket": bucket,
                    "remaining5hPct": rem5,
                    "remaining7dPct": rem7,
                    "newLimit5h": b_sub.get("limit5h"),
                    "newLimit7d": b_sub.get("limit7d"),
                    "results": cal_results,
                },
            )
            self._conn.commit()
            return sub

    def record_client_event(self, account_id: str, event_type: str, details: dict[str, Any]) -> None:
        with self._lock:
            self._log_audit(account_id, event_type, details)
            if event_type == "quota_exhausted":
                now_ts = time.time()
                sub = self._get_setting("subscription") or {}
                bucket = "claudeGpt" if details.get("bucket") == "claudeGpt" else "gemini"
                b_sub = sub.setdefault(bucket, {})
                pool = self._compute_bucket_stats(sub, now_ts, None)[bucket]
                fam5_tracked = float(pool["session5h"].get("familyTrackedUnits", pool["session5h"]["familyUsedUnits"]))
                fam7_tracked = float(pool["weekly7d"].get("familyTrackedUnits", pool["weekly7d"]["familyUsedUnits"]))
                lim5 = float(b_sub.get("limit5h") or 47.6)
                lim7 = float(b_sub.get("limit7d") or 247.1)

                sub["lastExhaustedAlert"] = {
                    "ts": utc_iso(now_ts),
                    "accountId": account_id,
                    "bucket": bucket,
                    "rawModel": details.get("rawModel", ""),
                    "observed5hUnits": fam5_tracked,
                    "observed7dUnits": fam7_tracked,
                }

                if sub.get("autoCalibrateOnExhausted", True):
                    auto_res = None
                    if fam5_tracked >= 0.20 * lim5:
                        auto_res = apply_smart_calibration(
                            b_sub,
                            "5h",
                            fam5_tracked,
                            pool["session5h"].get("cycleStartIso"),
                            0.0,
                            now_ts,
                            source="auto_exhausted",
                        )
                    elif fam7_tracked >= 0.20 * lim7:
                        auto_res = apply_smart_calibration(
                            b_sub,
                            "7d",
                            fam7_tracked,
                            pool["weekly7d"].get("cycleStartIso"),
                            0.0,
                            now_ts,
                            source="auto_exhausted",
                        )
                    if auto_res and auto_res.get("updatedCapacity"):
                        sub["calibrated"] = True
                        sub["lastCalibratedAt"] = utc_iso(now_ts)
                        sub["lastCalibrationResult"] = [auto_res]
                        self._log_audit(
                            account_id,
                            "auto_calibrate",
                            {
                                "bucket": bucket,
                                "window": auto_res["window"],
                                "newLimit": auto_res["newLimit"],
                                "confidence": auto_res["confidence"],
                            },
                        )

                self._set_setting("subscription", sub)
            self._conn.commit()
