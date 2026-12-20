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
    apply_ls_snapshot_to_sub,
    apply_smart_calibration,
    compute_cycle_bounds,
    parse_duration_to_sec,
    parse_iso_ts,
    preview_sub_with_ls_bounds,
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
                    reset_gemini_ts REAL NOT NULL DEFAULT 0.0,
                    reset_claude_ts REAL NOT NULL DEFAULT 0.0,
                    last_seen_at TEXT,
                    last_hostname TEXT,
                    last_model TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS account_devices (
                    device_id TEXT NOT NULL,
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    device_name TEXT NOT NULL DEFAULT '',
                    hostname TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    plugin_version TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_model TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (account_id, device_id)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_devices_account ON account_devices(account_id, last_seen_at DESC);")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    event_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    conv_id TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT '',
                    hostname TEXT NOT NULL DEFAULT '',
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
            self._migrate_schema(cur)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_acc_bucket_ts ON usage_events(account_id, bucket, ts);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_acc_dev_bucket_ts ON usage_events(account_id, device_id, bucket, ts);")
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

    def _migrate_schema(self, cur: sqlite3.Cursor) -> None:
        acc_cols = {r["name"] for r in cur.execute("PRAGMA table_info(accounts)").fetchall()}
        if "reset_gemini_ts" not in acc_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN reset_gemini_ts REAL NOT NULL DEFAULT 0.0")
        if "reset_claude_ts" not in acc_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN reset_claude_ts REAL NOT NULL DEFAULT 0.0")

        ev_cols = {r["name"] for r in cur.execute("PRAGMA table_info(usage_events)").fetchall()}
        if "device_id" not in ev_cols:
            cur.execute("ALTER TABLE usage_events ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
        if "hostname" not in ev_cols:
            cur.execute("ALTER TABLE usage_events ADD COLUMN hostname TEXT NOT NULL DEFAULT ''")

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

    def ingest_events(
        self,
        account_id: str,
        events: list[dict[str, Any]],
        device_id: str = "",
        hostname: str = "",
    ) -> int:
        if not events:
            return 0
        inserted = 0
        with self._lock:
            for ev in events:
                eid = str(ev.get("event_id") or "")
                if not eid:
                    continue
                ev_dev = str(ev.get("device_id") or device_id or "")
                ev_host = str(ev.get("hostname") or hostname or "")
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO usage_events(
                        event_id, account_id, conv_id, device_id, hostname, ts, raw_model, model_label,
                        bucket, input_tokens, cache_read_tokens, output_tokens, quota_units
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eid,
                        account_id,
                        str(ev.get("conv_id") or ""),
                        ev_dev,
                        ev_host,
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

    def touch_device(
        self,
        account_id: str,
        device_id: str = "",
        device_name: str = "",
        hostname: str = "",
        platform: str = "",
        plugin_version: str = "",
        model_name: str = "",
    ) -> bool:
        """Upsert device row and return whether device is enabled."""
        dev_id = (device_id or "").strip() or f"legacy_{(hostname or 'default').lower()}"
        dname = (device_name or hostname or dev_id).strip()
        now_iso = utc_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE accounts
                SET last_seen_at = ?,
                    last_hostname = CASE WHEN ? != '' THEN ? ELSE last_hostname END,
                    last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
                WHERE id = ?
                """,
                (now_iso, hostname, hostname, model_name, model_name, account_id),
            )
            existing = self._conn.execute(
                "SELECT device_name, enabled FROM account_devices WHERE account_id = ? AND device_id = ?",
                (account_id, dev_id),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO account_devices(
                        device_id, account_id, device_name, hostname, platform,
                        plugin_version, enabled, first_seen_at, last_seen_at, last_model
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (dev_id, account_id, dname, hostname, platform, plugin_version, now_iso, now_iso, model_name),
                )
                enabled = True
            else:
                self._conn.execute(
                    """
                    UPDATE account_devices
                    SET hostname = CASE WHEN ? != '' THEN ? ELSE hostname END,
                        platform = CASE WHEN ? != '' THEN ? ELSE platform END,
                        plugin_version = CASE WHEN ? != '' THEN ? ELSE plugin_version END,
                        last_seen_at = ?,
                        last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
                    WHERE account_id = ? AND device_id = ?
                    """,
                    (hostname, hostname, platform, platform, plugin_version, plugin_version, now_iso, model_name, model_name, account_id, dev_id),
                )
                enabled = bool(existing["enabled"])
            self._conn.commit()
            return enabled

    def touch_account(self, account_id: str, hostname: str = "", model_name: str = "") -> None:
        self.touch_device(account_id, hostname=hostname, model_name=model_name)

    def apply_ls_snapshot(
        self,
        account_row: dict[str, Any],
        ls_snapshot: dict[str, Any] | None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(ls_snapshot, dict):
            return {"applied": False}
        cur_now = time.time() if now is None else now
        with self._lock:
            sub = self._get_setting("subscription") or {}
            preview_sub = preview_sub_with_ls_bounds(sub, ls_snapshot, cur_now)
            pool = self._compute_bucket_stats(preview_sub, cur_now, None)
            tracked = {
                bk: {
                    "tracked5h": float(pool[bk]["session5h"].get("familyTrackedUnits", 0.0)),
                    "tracked7d": float(pool[bk]["weekly7d"].get("familyTrackedUnits", 0.0)),
                }
                for bk in ("gemini", "claudeGpt")
            }
            res = apply_ls_snapshot_to_sub(
                sub,
                ls_snapshot,
                bool(account_row.get("is_admin")),
                tracked,
                now_ts=cur_now,
            )
            if res.get("applied"):
                self._set_setting("subscription", sub)
                self._conn.commit()
            return res

    def _compute_bucket_stats(
        self,
        sub: dict[str, Any],
        now: float,
        account_row: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute family pool stats AND optionally personal account + per-device stats."""
        out: dict[str, Any] = {}
        for bucket in ("gemini", "claudeGpt"):
            b_sub = sub.get(bucket) or {}
            limit_5h = float(b_sub.get("limit5h") or 96.0)
            limit_7d = float(b_sub.get("limit7d") or 320.0)
            acc_reset_ts = float(
                (account_row.get("reset_claude_ts") if bucket == "claudeGpt" else account_row.get("reset_gemini_ts"))
                or 0.0
            ) if account_row else 0.0

            cutoff_fetch = now - (WINDOW_7D_SEC + 86400)
            rows = self._conn.execute(
                """
                SELECT account_id, device_id, hostname, ts, model_label,
                       input_tokens, cache_read_tokens, output_tokens, quota_units
                FROM usage_events
                WHERE bucket = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (bucket, cutoff_fetch),
            ).fetchall()

            all_ts = [float(r["ts"]) for r in rows]
            s5_start, s5_reset, s5_active = compute_cycle_bounds(
                all_ts, b_sub.get("session5hStart"), WINDOW_5H_SEC, now, end_iso=b_sub.get("session5hEnd")
            )
            w7_start, w7_reset, w7_active = compute_cycle_bounds(
                all_ts, b_sub.get("weekly7dStart"), WINDOW_7D_SEC, now, end_iso=b_sub.get("weekly7dEnd")
            )

            def _agg(
                start_ts: float | None,
                end_ts_limit: float | None,
                limit_total: float,
                share_pct: float,
                bonus_units: float,
                baseline_offset: float,
                baseline_cycle_iso: str | None,
                confidence: int,
                sample_count: int,
                live_rem_pct: float | None,
                live_reset_iso: str | None,
                live_updated_iso: str | None,
                cycle_end_iso: str | None,
                baseline_split: dict[str, Any] | None = None,
                manual_override: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                cycle_iso = utc_iso(start_ts) if start_ts is not None else None
                live_updated_ts = parse_iso_ts(live_updated_iso) if live_updated_iso else 0.0
                live_reset_ts = parse_iso_ts(live_reset_iso) if live_reset_iso else 0.0
                latest_ev_ts = float(rows[-1]["ts"]) if rows else 0.0
                has_live_ls = False
                if live_rem_pct is not None and live_updated_ts > 0.0:
                    if live_reset_ts > 0.0:
                        has_live_ls = (
                            live_reset_ts > now
                            and (start_ts is None or live_updated_ts >= start_ts - 60.0)
                            and (not cycle_end_iso or live_reset_iso == cycle_end_iso)
                        )
                    else:
                        has_live_ls = (now - live_updated_ts) <= 43200.0 and latest_ev_ts <= live_updated_ts + 2.0

                split_active = False
                if (
                    isinstance(baseline_split, dict)
                    and float(baseline_split.get("anchorTs") or 0.0) > 0.0
                    and float(baseline_split.get("initialUsedPct") or 0.0) > 0.0
                ):
                    if baseline_split.get("cycleEndIso"):
                        split_active = parse_iso_ts(baseline_split["cycleEndIso"]) > now and (
                            not cycle_end_iso or cycle_end_iso == baseline_split["cycleEndIso"]
                        )
                    elif baseline_split.get("cycleStartIso"):
                        split_active = cycle_iso == baseline_split["cycleStartIso"]
                anchor_ts = float(baseline_split["anchorTs"]) if split_active else 0.0

                fam_units = 0.0
                conf_fam_units = 0.0
                unconf_fam_units = 0.0
                fam_uncached = 0
                fam_cache = 0
                fam_calls = 0
                acc_units = 0.0
                conf_acc_units = 0.0
                unconf_acc_units = 0.0
                acc_uncached = 0
                acc_cache = 0
                acc_calls = 0
                post_manual_units = 0.0
                manual_set_at = (
                    float(manual_override.get("setAtTs") or 0.0)
                    if (account_row and isinstance(manual_override, dict))
                    else 0.0
                )
                by_model: dict[str, dict[str, Any]] = {}
                by_dev: dict[str, dict[str, Any]] = {}

                if start_ts is not None:
                    for r in rows:
                        ts_val = float(r["ts"])
                        if ts_val < start_ts or ts_val > now:
                            continue
                        if end_ts_limit is not None and ts_val > end_ts_limit:
                            continue
                        if split_active and ts_val <= anchor_ts:
                            continue
                        u = float(r["quota_units"])
                        uncached = int(r["input_tokens"]) + int(r["output_tokens"])
                        cache = int(r["cache_read_tokens"])
                        fam_units += u
                        if split_active:
                            if ts_val <= live_updated_ts:
                                conf_fam_units += u
                            else:
                                unconf_fam_units += u
                        fam_uncached += uncached
                        fam_cache += cache
                        fam_calls += 1
                        if account_row and r["account_id"] == account_row["id"] and ts_val > acc_reset_ts:
                            acc_units += u
                            if manual_set_at > 0.0 and ts_val > manual_set_at:
                                post_manual_units += u
                            if split_active:
                                if ts_val <= live_updated_ts:
                                    conf_acc_units += u
                                else:
                                    unconf_acc_units += u
                            acc_uncached += uncached
                            acc_cache += cache
                            acc_calls += 1
                            ml = str(r["model_label"] or "Unknown")
                            m = by_model.setdefault(
                                ml, {"model": ml, "calls": 0, "tokens": 0, "uncachedTokens": 0, "cacheTokens": 0, "units": 0.0}
                            )
                            m["calls"] += 1
                            m["tokens"] += uncached + cache
                            m["uncachedTokens"] += uncached
                            m["cacheTokens"] += cache
                            m["units"] += u

                            did = str(r["device_id"] or "") or f"legacy_{(r['hostname'] or 'default').lower()}"
                            d = by_dev.setdefault(
                                did, {"deviceId": did, "calls": 0, "uncachedTokens": 0, "cacheTokens": 0, "units": 0.0}
                            )
                            d["calls"] += 1
                            d["uncachedTokens"] += uncached
                            d["cacheTokens"] += cache
                            d["units"] += u

                personal_limit = max(0.001, (limit_total * (share_pct / 100.0)) + bonus_units)

                if split_active:
                    init_used_pct = float(baseline_split["initialUsedPct"])
                    if not account_row:
                        acc_init_share = 1.0
                    elif acc_reset_ts > anchor_ts:
                        acc_init_share = 0.0
                    else:
                        acc_init_share = float((baseline_split.get("accountShares") or {}).get(account_row["id"]) or 0.0)
                    acc_init_plan_pct = init_used_pct * acc_init_share
                    if has_live_ls:
                        live_used_pct = max(0.0, 100.0 - float(live_rem_pct))
                        quota_source = "google_ls"
                        fam_pct = round(live_used_pct, 1)
                        fam_rem_pct = max(0.0, round(float(live_rem_pct), 1))
                        effective_fam_units = limit_total * (live_used_pct / 100.0)
                        active_offset = round(effective_fam_units - fam_units, 3)
                        live_delta_pct = max(0.0, live_used_pct - init_used_pct)
                        if conf_fam_units > 0:
                            if live_delta_pct > 0:
                                conf_acc_plan_pct = live_delta_pct * (conf_acc_units / conf_fam_units)
                            else:
                                conf_acc_plan_pct = (conf_acc_units / limit_total) * 100.0 if limit_total > 0 else 0.0
                        else:
                            conf_acc_plan_pct = 0.0
                        unconf_acc_plan_pct = (unconf_acc_units / limit_total) * 100.0 if limit_total > 0 else 0.0
                        acc_delta_plan_pct = conf_acc_plan_pct + unconf_acc_plan_pct
                        if fam_units > 0:
                            if conf_fam_units > 0 and live_delta_pct > 0:
                                scale_ratio = ((live_delta_pct / 100.0) * limit_total + unconf_fam_units) / fam_units
                            else:
                                scale_ratio = 1.0
                        else:
                            scale_ratio = 1.0
                    else:
                        quota_source = "token_tracker"
                        fam_delta_pct = (fam_units / limit_total) * 100.0 if limit_total > 0 else 0.0
                        total_used_pct = init_used_pct + fam_delta_pct
                        effective_fam_units = limit_total * (total_used_pct / 100.0)
                        active_offset = round(limit_total * (init_used_pct / 100.0), 3)
                        fam_pct = round(total_used_pct, 1)
                        fam_rem_pct = max(0.0, round(100.0 - fam_pct, 1))
                        acc_delta_plan_pct = (acc_units / limit_total) * 100.0 if limit_total > 0 else 0.0
                        scale_ratio = 1.0
                    raw_acc_plan_pct = acc_init_plan_pct + acc_delta_plan_pct
                    eff_acc_units = limit_total * (raw_acc_plan_pct / 100.0)
                    plan_pct = round(raw_acc_plan_pct, 1) if account_row else fam_pct
                    personal_pct = round((eff_acc_units / personal_limit) * 100.0, 1) if account_row else fam_pct
                    out_used_units = round(eff_acc_units, 3)
                elif has_live_ls:
                    live_used_pct = max(0.0, 100.0 - float(live_rem_pct))
                    real_fam_units = limit_total * (live_used_pct / 100.0)
                    quota_source = "google_ls"
                    fam_pct = round(live_used_pct, 1)
                    fam_rem_pct = max(0.0, round(float(live_rem_pct), 1))
                    effective_fam_units = real_fam_units
                    active_offset = round(real_fam_units - fam_units, 3)
                    if fam_units > 0.0:
                        raw_acc_plan_pct = live_used_pct * (acc_units / fam_units)
                        plan_pct = round(raw_acc_plan_pct, 1) if account_row else fam_pct
                        eff_share_pct = min(100.0, share_pct + (bonus_units / max(0.001, limit_total)) * 100.0)
                        personal_pct = round((raw_acc_plan_pct / max(0.1, eff_share_pct)) * 100.0, 1) if account_row else fam_pct
                        scale_ratio = real_fam_units / fam_units
                        out_used_units = round(limit_total * (raw_acc_plan_pct / 100.0), 3) if account_row else round(real_fam_units, 3)
                    else:
                        plan_pct = 0.0 if account_row else fam_pct
                        personal_pct = 0.0 if account_row else fam_pct
                        scale_ratio = 1.0
                        out_used_units = 0.0 if account_row else round(real_fam_units, 3)
                else:
                    quota_source = "token_tracker"
                    active_offset = float(baseline_offset or 0.0) if (cycle_iso and baseline_cycle_iso == cycle_iso) else 0.0
                    effective_fam_units = max(0.0, fam_units + active_offset)
                    fam_pct = round((effective_fam_units / limit_total) * 100.0, 1) if limit_total > 0 else 0.0
                    fam_rem_pct = max(0.0, round(100.0 - fam_pct, 1))
                    plan_pct = round((acc_units / limit_total) * 100.0, 1) if (account_row and limit_total > 0) else fam_pct
                    personal_pct = round((acc_units / personal_limit) * 100.0, 1) if account_row else fam_pct
                    scale_ratio = 1.0
                    out_used_units = round(acc_units, 3)

                if (
                    account_row
                    and isinstance(manual_override, dict)
                    and manual_override.get("planPct") is not None
                    and acc_reset_ts <= manual_set_at
                ):
                    ov_end_iso = str(manual_override.get("cycleEndIso") or "")
                    ov_active = (not ov_end_iso) or (
                        parse_iso_ts(ov_end_iso) > now and (not cycle_end_iso or cycle_end_iso == ov_end_iso)
                    )
                    if ov_active:
                        delta_pct = (post_manual_units / limit_total) * 100.0 if limit_total > 0 else 0.0
                        raw_manual_pct = max(0.0, float(manual_override["planPct"]) + delta_pct)
                        eff_share_pct = min(100.0, share_pct + (bonus_units / max(0.001, limit_total)) * 100.0)
                        plan_pct = round(raw_manual_pct, 1)
                        personal_pct = round((raw_manual_pct / max(0.1, eff_share_pct)) * 100.0, 1)
                        out_used_units = round(limit_total * (raw_manual_pct / 100.0), 3)

                models_sorted = sorted(by_model.values(), key=lambda x: x["units"], reverse=True)
                for m in models_sorted:
                    m["units"] = round(m["units"], 3)

                dev_stats: dict[str, dict[str, Any]] = {}
                for did, ds in by_dev.items():
                    du = ds["units"] * scale_ratio
                    d_plan = round((du / limit_total) * 100.0, 1) if limit_total > 0 else 0.0
                    d_pers = round((du / personal_limit) * 100.0, 1) if personal_limit > 0 else 0.0
                    dev_stats[did] = {
                        "deviceId": did,
                        "calls": ds["calls"],
                        "uncachedTokens": ds["uncachedTokens"],
                        "cacheTokens": ds["cacheTokens"],
                        "units": round(ds["units"], 3),
                        "planPct": d_plan,
                        "personalPct": d_pers,
                    }

                return {
                    "familyUsedUnits": round(effective_fam_units, 3),
                    "familyTrackedUnits": round(fam_units, 3),
                    "baselineOffsetUnits": round(active_offset, 3),
                    "confidence": int(confidence or 0),
                    "sampleCount": int(sample_count or 0),
                    "familyLimitUnits": round(limit_total, 3),
                    "familyPct": min(999.9, fam_pct),
                    "familyRemainingPct": fam_rem_pct,
                    "familyTokens": fam_uncached + fam_cache,
                    "uncachedFamilyTokens": fam_uncached,
                    "cacheFamilyTokens": fam_cache,
                    "familyCalls": fam_calls,
                    "quotaSource": quota_source,
                    "liveUpdatedAt": live_updated_iso if has_live_ls else None,
                    "usedUnits": out_used_units,
                    "personalLimitUnits": round(personal_limit, 3),
                    "sharePct": round(share_pct, 1),
                    "bonusUnits": round(bonus_units, 3),
                    "personalPct": personal_pct,
                    "personalRemainingPct": max(0.0, round(100.0 - personal_pct, 1)),
                    "planPct": plan_pct,
                    "tokens": acc_uncached + acc_cache,
                    "uncachedTokens": acc_uncached,
                    "cacheTokens": acc_cache,
                    "calls": acc_calls,
                    "byModel": models_sorted[:8],
                    "byDevice": dev_stats,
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

            manual_ov_all = b_sub.get("manualAccountOverrides") or {}
            manual_5h = (manual_ov_all.get("5h") or {}).get(account_row["id"]) if account_row else None
            manual_7d = (manual_ov_all.get("7d") or {}).get(account_row["id"]) if account_row else None

            d5 = _agg(
                s5_start,
                (s5_start + WINDOW_5H_SEC) if s5_start is not None else None,
                limit_5h,
                sh5,
                b5,
                float(b_sub.get("baselineOffset5h") or 0.0),
                b_sub.get("baselineCycle5hStart"),
                int(b_sub.get("confidence5h") or 0),
                len(b_sub.get("samples5h") or []),
                b_sub.get("live5hRemainingPct"),
                b_sub.get("live5hResetIso"),
                b_sub.get("live5hUpdatedAt"),
                b_sub.get("session5hEnd"),
                b_sub.get("baselineSplit5h"),
                manual_5h,
            )
            d5["resetInSec"] = s5_reset
            d5["active"] = s5_active
            d5["cycleStartIso"] = utc_iso(s5_start) if s5_start else None
            d5["pctPerUnit"] = float(b_sub.get("pctPerUnit5h") or 1.05)

            d7 = _agg(
                w7_start,
                (w7_start + WINDOW_7D_SEC) if w7_start is not None else None,
                limit_7d,
                sh7,
                b7,
                float(b_sub.get("baselineOffset7d") or 0.0),
                b_sub.get("baselineCycle7dStart"),
                int(b_sub.get("confidence7d") or 0),
                len(b_sub.get("samples7d") or []),
                b_sub.get("live7dRemainingPct"),
                b_sub.get("live7dResetIso"),
                b_sub.get("live7dUpdatedAt"),
                b_sub.get("weekly7dEnd"),
                b_sub.get("baselineSplit7d"),
                manual_7d,
            )
            d7["resetInSec"] = w7_reset
            d7["active"] = w7_active
            d7["cycleStartIso"] = utc_iso(w7_start) if w7_start else None
            d7["pctPerUnit"] = float(b_sub.get("pctPerUnit7d") or 0.32)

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
            dev_rows = self._conn.execute(
                "SELECT * FROM account_devices WHERE account_id = ? ORDER BY last_seen_at DESC",
                (account_row["id"],),
            ).fetchall()

            devices_by_id: dict[str, dict[str, Any]] = {}
            for dr in dev_rows:
                did = str(dr["device_id"])
                devices_by_id[did] = {
                    "deviceId": did,
                    "deviceName": str(dr["device_name"] or dr["hostname"] or did),
                    "hostname": str(dr["hostname"] or ""),
                    "platform": str(dr["platform"] or ""),
                    "pluginVersion": str(dr["plugin_version"] or ""),
                    "enabled": bool(dr["enabled"]),
                    "firstSeenAt": dr["first_seen_at"],
                    "lastSeenAt": dr["last_seen_at"],
                    "lastModel": dr["last_model"],
                    "gemini5h": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                    "gemini7d": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                    "claude5h": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                    "claude7d": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                }

            for bkey, wkey, dst_key in (
                ("gemini", "session5h", "gemini5h"),
                ("gemini", "weekly7d", "gemini7d"),
                ("claudeGpt", "session5h", "claude5h"),
                ("claudeGpt", "weekly7d", "claude7d"),
            ):
                by_dev = buckets[bkey][wkey].pop("byDevice", {})
                for did, st in by_dev.items():
                    if did not in devices_by_id:
                        devices_by_id[did] = {
                            "deviceId": did,
                            "deviceName": did,
                            "hostname": "",
                            "platform": "",
                            "pluginVersion": "",
                            "enabled": True,
                            "firstSeenAt": None,
                            "lastSeenAt": account_row.get("last_seen_at"),
                            "lastModel": "",
                            "gemini5h": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                            "gemini7d": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                            "claude5h": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                            "claude7d": {"units": 0.0, "planPct": 0.0, "personalPct": 0.0, "calls": 0, "uncachedTokens": 0},
                        }
                    devices_by_id[did][dst_key] = {
                        "units": st["units"],
                        "planPct": st["planPct"],
                        "personalPct": st["personalPct"],
                        "calls": st["calls"],
                        "uncachedTokens": st["uncachedTokens"],
                    }

            devices_list = list(devices_by_id.values())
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
                "deviceCount": len(devices_list),
                "activeDeviceCount": sum(1 for d in devices_list if d.get("enabled", True)),
                "devices": devices_list,
                "gemini": buckets["gemini"],
                "claudeGpt": buckets["claudeGpt"],
                "subscription": {
                    "plan": sub.get("plan", "ultra_5x"),
                    "planLabel": sub.get("planLabel", "Google AI Ultra (5x)"),
                    "calibrated": bool(sub.get("calibrated", False)),
                    "autoCalibrateOnExhausted": bool(sub.get("autoCalibrateOnExhausted", True)),
                    "lastCalibratedAt": sub.get("lastCalibratedAt"),
                    "lastLsSyncAt": sub.get("lastLsSyncAt"),
                    "primaryGoogleEmail": sub.get("primaryGoogleEmail"),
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
        """Reset personal usage counters for one account without corrupting family pool totals."""
        now_ts = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            if bucket == "gemini":
                self._conn.execute("UPDATE accounts SET reset_gemini_ts = ? WHERE id = ?", (now_ts, account_id))
            elif bucket == "claudeGpt":
                self._conn.execute("UPDATE accounts SET reset_claude_ts = ? WHERE id = ?", (now_ts, account_id))
            else:
                self._conn.execute(
                    "UPDATE accounts SET reset_gemini_ts = ?, reset_claude_ts = ? WHERE id = ?",
                    (now_ts, now_ts, account_id),
                )
            sub_reset = self._get_setting("subscription") or {}
            reset_buckets = ["gemini"] if bucket == "gemini" else (["claudeGpt"] if bucket == "claudeGpt" else ["gemini", "claudeGpt"])
            touched = False
            for bk in reset_buckets:
                ov = (sub_reset.get(bk) or {}).get("manualAccountOverrides")
                if isinstance(ov, dict):
                    for wk in ("5h", "7d"):
                        if isinstance(ov.get(wk), dict) and account_id in ov[wk]:
                            del ov[wk][account_id]
                            touched = True
            if touched:
                self._set_setting("subscription", sub_reset)
            self._log_audit(account_id, "usage_reset", {"bucket": bucket})
            self._conn.commit()
            new_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(new_row)

    def set_account_usage(self, account_id: str, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Manually set account spent % (of total plan) with proportional pool rebalance across others."""
        now_ts = time.time()
        rebalance = data.get("rebalance") is not False
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            overview_before = self.build_admin_overview() if rebalance else None
            sub = self._get_setting("subscription") or {}
            fields = [
                ("gemini5hPlanPct", "gemini", "5h", "session5h", "session5hEnd", "gemini5hPct"),
                ("gemini7dPlanPct", "gemini", "7d", "weekly7d", "weekly7dEnd", "gemini7dPct"),
                ("claude5hPlanPct", "claudeGpt", "5h", "session5h", "session5hEnd", "claude5hPct"),
                ("claude7dPlanPct", "claudeGpt", "7d", "weekly7d", "weekly7dEnd", "claude7dPct"),
            ]
            applied: dict[str, Any] = {}
            rebalanced: dict[str, Any] = {}
            for key, bk, wk, win_prop, end_key, share_prop in fields:
                if key not in data:
                    continue
                raw_val = data[key]
                sub.setdefault(bk, {}).setdefault("manualAccountOverrides", {}).setdefault(wk, {})
                if raw_val is None or raw_val == "":
                    sub[bk]["manualAccountOverrides"][wk].pop(account_id, None)
                    applied[key] = None
                else:
                    num = float(raw_val)
                    if num < 0.0 or num > 100.0:
                        raise ValueError(f"Invalid {key}: must be 0..100")
                    target_pct = round(num, 1)
                    cycle_end_iso = sub[bk].get(end_key)
                    sub[bk]["manualAccountOverrides"][wk][account_id] = {
                        "planPct": target_pct,
                        "setAtTs": now_ts,
                        "cycleEndIso": cycle_end_iso,
                    }
                    applied[key] = target_pct

                    if rebalance and overview_before:
                        pool_used = float(((overview_before.get("familyPool") or {}).get(bk) or {}).get(win_prop, {}).get("familyPct") or 0.0)
                        others = [a for a in (overview_before.get("accounts") or []) if a.get("id") != account_id and a.get("enabled")]
                        if others and pool_used > 0.0:
                            rem_pool = max(0.0, round(pool_used - target_pct, 1))
                            other_used = [float(((a.get(bk) or {}).get(win_prop) or {}).get("planPct") or 0.0) for a in others]
                            sum_used = sum(other_used)
                            other_shares = [max(0.1, float(a.get(share_prop) or 50.0)) for a in others]
                            sum_shares = sum(other_shares)
                            allocated = 0.0
                            for idx, o in enumerate(others):
                                if idx == len(others) - 1:
                                    o_pct = max(0.0, round(rem_pool - allocated, 1))
                                else:
                                    w = (other_used[idx] / sum_used) if sum_used > 0.0 else (other_shares[idx] / sum_shares)
                                    o_pct = max(0.0, round(rem_pool * w, 1))
                                    allocated = round(allocated + o_pct, 1)
                                sub[bk]["manualAccountOverrides"][wk][o["id"]] = {
                                    "planPct": o_pct,
                                    "setAtTs": now_ts,
                                    "cycleEndIso": cycle_end_iso,
                                }
                                rebalanced[f"{o['id']}.{key}"] = o_pct

            self._set_setting("subscription", sub)
            self._log_audit(account_id, "usage_manual_set", {"applied": applied, "rebalanced": rebalanced})
            self._conn.commit()
            new_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(new_row), applied, rebalanced

    def update_device(self, account_id: str, device_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM account_devices WHERE account_id = ? AND device_id = ?",
                (account_id, device_id),
            ).fetchone()
            if not row:
                raise KeyError("Device not found")
            updates: dict[str, Any] = {}
            if "deviceName" in data and str(data["deviceName"]).strip():
                updates["device_name"] = str(data["deviceName"]).strip()
            if "enabled" in data:
                updates["enabled"] = 1 if data["enabled"] else 0
            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                vals = list(updates.values()) + [account_id, device_id]
                self._conn.execute(
                    f"UPDATE account_devices SET {set_clause} WHERE account_id = ? AND device_id = ?",
                    vals,
                )
                self._log_audit(account_id, "device_updated", {"deviceId": device_id, **updates})
                self._conn.commit()
            acc_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(acc_row)

    def delete_device(self, account_id: str, device_id: str) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM account_devices WHERE account_id = ? AND device_id = ?",
                (account_id, device_id),
            )
            if cur.rowcount == 0:
                raise KeyError("Device not found")
            self._log_audit(account_id, "device_deleted", {"deviceId": device_id})
            self._conn.commit()
            acc_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
            return self.build_account_status(acc_row)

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
                        b = sub.setdefault(bk, {})
                        b["limit5h"] = preset["limit5h"]
                        b["limit7d"] = preset["limit7d"]
                        for k in (
                            "baselineOffset5h", "baselineCycle5hStart", "baselineOffset7d", "baselineCycle7dStart",
                            "lastObs5h", "lastObs7d", "samples5h", "samples7d", "confidence5h", "confidence7d",
                        ):
                            b.pop(k, None)
                    sub["calibrated"] = False

            for bk in ("gemini", "claudeGpt"):
                b_in = data.get(bk)
                if isinstance(b_in, dict):
                    b = sub.setdefault(bk, {})
                    if "limit5h" in b_in and float(b_in["limit5h"]) > 0:
                        b["limit5h"] = round(float(b_in["limit5h"]), 3)
                        b.pop("samples5h", None)
                        b.pop("lastObs5h", None)
                        sub["plan"] = "custom"
                        sub["planLabel"] = SUBSCRIPTION_PRESETS["custom"]["label"]
                    if "limit7d" in b_in and float(b_in["limit7d"]) > 0:
                        b["limit7d"] = round(float(b_in["limit7d"]), 3)
                        b.pop("samples7d", None)
                        b.pop("lastObs7d", None)
                        sub["plan"] = "custom"
                        sub["planLabel"] = SUBSCRIPTION_PRESETS["custom"]["label"]

            if "primaryGoogleEmail" in data:
                sub["primaryGoogleEmail"] = str(data["primaryGoogleEmail"] or "").strip().lower()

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
                        "live5hRemainingPct", "live5hResetIso", "live5hUpdatedAt",
                        "live7dRemainingPct", "live7dResetIso", "live7dUpdatedAt",
                        "session5hEnd", "weekly7dEnd", "baselineSplit5h", "baselineSplit7d",
                        "pctPerUnit5h", "pctPerUnit7d",
                    ):
                        b.pop(k, None)
                sub["calibrated"] = False
                sub["lastCalibratedAt"] = None
                sub["lastExhaustedAlert"] = None
                self._set_setting("subscription", sub)
                self._log_audit("admin", "calibrate_reset", {"plan": plan})
                self._conn.commit()
                return sub

            if isinstance(data.get("lsSnapshot"), dict):
                preview_sub = preview_sub_with_ls_bounds(sub, data["lsSnapshot"], cur_now)
                pool = self._compute_bucket_stats(preview_sub, cur_now, None)
                tracked = {
                    bk: {
                        "tracked5h": float(pool[bk]["session5h"].get("familyTrackedUnits", 0.0)),
                        "tracked7d": float(pool[bk]["weekly7d"].get("familyTrackedUnits", 0.0)),
                    }
                    for bk in ("gemini", "claudeGpt")
                }
                ls_res = apply_ls_snapshot_to_sub(sub, data["lsSnapshot"], True, tracked, now_ts=cur_now)
                self._set_setting("subscription", sub)
                self._log_audit("admin", "calibrate_ls", ls_res)
                self._conn.commit()
                return sub

            if isinstance(data.get("seedBaselineSplit"), dict):
                sp = data["seedBaselineSplit"]
                bkey = "claudeGpt" if sp.get("bucket") == "claudeGpt" else "gemini"
                wkey = "5h" if sp.get("window") == "5h" else "7d"
                b_sub = sub.setdefault(bkey, {})
                rem_val = (
                    (b_sub.get("live5hRemainingPct") if b_sub.get("live5hRemainingPct") is not None else b_sub.get("lastRealRemaining5h"))
                    if wkey == "5h"
                    else (b_sub.get("live7dRemainingPct") if b_sub.get("live7dRemainingPct") is not None else b_sub.get("lastRealRemaining7d"))
                )
                if sp.get("initialUsedPct") is not None:
                    initial_used_pct = float(sp["initialUsedPct"])
                else:
                    initial_used_pct = max(0.0, round(100.0 - float(rem_val if rem_val is not None else 100.0), 4))
                account_shares: dict[str, float] = {}
                if isinstance(sp.get("accountShares"), dict):
                    account_shares = {str(k): float(v) for k, v in sp["accountShares"].items()}
                else:
                    ids = [str(x) for x in (sp.get("accountIds") or []) if x]
                    if not ids:
                        rows_acc = self._conn.execute("SELECT id FROM accounts WHERE enabled = 1").fetchall()
                        ids = [str(r["id"]) for r in rows_acc]
                    if ids:
                        w = 1.0 / len(ids)
                        account_shares = {aid: w for aid in ids}
                split_key = "baselineSplit5h" if wkey == "5h" else "baselineSplit7d"
                anchor_ts = float(sp["anchorTs"]) if sp.get("anchorTs") is not None else cur_now
                b_sub[split_key] = {
                    "anchorTs": anchor_ts,
                    "anchorIso": sp.get("anchorIso") or utc_iso(anchor_ts),
                    "cycleStartIso": sp.get("cycleStartIso") or b_sub.get("session5hStart" if wkey == "5h" else "weekly7dStart"),
                    "cycleEndIso": sp.get("cycleEndIso")
                    or (
                        (b_sub.get("session5hEnd") or b_sub.get("live5hResetIso"))
                        if wkey == "5h"
                        else (b_sub.get("weekly7dEnd") or b_sub.get("live7dResetIso"))
                    ),
                    "initialUsedPct": initial_used_pct,
                    "accountShares": account_shares,
                }
                self._set_setting("subscription", sub)
                self._log_audit(
                    "admin",
                    "seed_baseline_split",
                    {
                        "bucket": bkey,
                        "window": wkey,
                        "initialUsedPct": initial_used_pct,
                        "accountShares": account_shares,
                    },
                )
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

                if sub.get("autoCalibrateOnExhausted", True) and details.get("lsConfirmed"):
                    auto_res = None
                    if fam5_tracked >= 0.65 * lim5:
                        auto_res = apply_smart_calibration(
                            b_sub,
                            "5h",
                            fam5_tracked,
                            pool["session5h"].get("cycleStartIso"),
                            0.0,
                            now_ts,
                            source="auto_exhausted",
                        )
                    elif fam7_tracked >= 0.65 * lim7:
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
