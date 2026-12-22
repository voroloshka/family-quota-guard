#!/usr/bin/env python3
"""SQLite (WAL mode) persistence & direct-Google quota accounting for Family Quota Guard v4.0.

100% API- and hash-compatible with Cloudflare Workers backend (PBKDF2 100k + HMAC session token).
"""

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
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.quota_core import (  # noqa: E402
    BUCKETS,
    ENFORCEMENT_MODES,
    SUBSCRIPTION_PRESETS,
    WINDOWS,
    clean_reset_iso,
    compute_google_sync_deltas,
    is_cycle_expired,
    parse_duration_to_sec,
    parse_iso_ts,
    utc_iso,
)

APP_VERSION = "4.0.0"
MIRROR_MIN_INTERVAL_SEC = 60.0


def _hash_secret(secret: str, salt: str | None = None) -> tuple[str, str]:
    s = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), s.encode("utf-8"), 100_000).hex()
    return s, digest


def _verify_secret(secret: str, salt: str, expected_hash: str) -> bool:
    if not secret or not salt or not expected_hash:
        return False
    _, digest = _hash_secret(secret, salt)
    return hmac.compare_digest(digest, expected_hash)


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(str(val or "").encode("utf-8")).hexdigest()


def _derive_session_token(account_id: str, password_salt: str, password_hash: str) -> str:
    mac = hmac.new(
        password_hash.encode("utf-8"),
        f"{account_id}:{password_salt}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return "fqg_ses_" + mac[:40]


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return (s or "member")[:24]


def _normalize_login(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9._@-]+", "", s)
    return s[:48]


def _r1(v: float) -> float:
    return round(float(v or 0.0), 1)


def _r4(v: float) -> float:
    return round(float(v or 0.0), 4)


def _parse_json_safe(raw: Any, fallback: Any) -> Any:
    if not raw:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        v = json.loads(raw)
        return v if isinstance(v, type(fallback)) else fallback
    except Exception:
        return fallback


def default_subscription() -> dict[str, Any]:
    return {
        "plan": "ultra_5x",
        "planLabel": SUBSCRIPTION_PRESETS["ultra_5x"]["label"],
        "calibrated": False,
        "autoCalibrateOnExhausted": True,
        "lastLsSyncAt": None,
        "primaryGoogleEmail": "",
        "lastExhaustedAlert": None,
        "gemini": {
            "live5hRemainingPct": None,
            "live5hResetIso": None,
            "live5hUpdatedAt": None,
            "initialBaseline5hPct": 0.0,
            "live7dRemainingPct": None,
            "live7dResetIso": None,
            "live7dUpdatedAt": None,
            "initialBaseline7dPct": 0.0,
        },
        "claudeGpt": {
            "live5hRemainingPct": None,
            "live5hResetIso": None,
            "live5hUpdatedAt": None,
            "initialBaseline5hPct": 0.0,
            "live7dRemainingPct": None,
            "live7dResetIso": None,
            "live7dUpdatedAt": None,
            "initialBaseline7dPct": 0.0,
        },
    }


def default_defaults() -> dict[str, Any]:
    return {
        "defaultSharePct": 50.0,
        "defaultEnforcementMode": "hard_block",
        "warnPct1": 80.0,
        "warnPct2": 95.0,
        "blockHeavySubagents": True,
        "offlineBehavior": "use_cache",
    }


ALLOWED_PLUGIN_UPDATE_PREFIX = "https://github.com/voroloshka/family-quota-guard/releases/"


def default_plugin_update() -> dict[str, Any]:
    return {
        "enabled": False,
        "latestVersion": "",
        "downloadUrl": "",
        "sha256": "",
        "notes": "",
        "updatedAt": None,
    }


def normalize_plugin_update(raw: dict[str, Any], prev: dict[str, Any] | None = None) -> dict[str, Any]:
    cur = {**default_plugin_update(), **(prev if isinstance(prev, dict) else {})}
    if "enabled" in raw:
        cur["enabled"] = bool(raw["enabled"])
    if "latestVersion" in raw:
        cur["latestVersion"] = str(raw["latestVersion"] or "").strip().lstrip("vV")
    if "downloadUrl" in raw:
        url = str(raw["downloadUrl"] or "").strip()
        if url and not url.startswith(ALLOWED_PLUGIN_UPDATE_PREFIX):
            raise ValueError("downloadUrl must start with https://github.com/voroloshka/family-quota-guard/releases/")
        cur["downloadUrl"] = url
    if "sha256" in raw:
        sha = str(raw["sha256"] or "").strip().lower()
        if sha and (len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha)):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        cur["sha256"] = sha
    if "notes" in raw:
        cur["notes"] = str(raw["notes"] or "").strip()[:500]
    cur["updatedAt"] = utc_iso()
    return cur


def default_cluster() -> dict[str, Any]:
    return {
        "backupServerUrl": "",
        "backupSyncSecret": "",
        "redirectServerUrl": "",
        "lastMirrorAt": None,
        "lastMirrorTs": 0.0,
        "lastMirrorStatus": "",
        "pluginUpdate": default_plugin_update(),
    }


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
                    login TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL,
                    email TEXT NOT NULL DEFAULT '',
                    password_salt TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL DEFAULT '',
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
                    usage_json TEXT NOT NULL DEFAULT '{}',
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
                CREATE TABLE IF NOT EXISTS quota_ledger (
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    bucket TEXT NOT NULL,
                    window_key TEXT NOT NULL,
                    spent_plan_pct REAL NOT NULL DEFAULT 0.0,
                    cycle_reset_iso TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, bucket, window_key)
                );
                """
            )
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
            self._migrate_schema(cur)
            self._conn.commit()

    def _migrate_schema(self, cur: sqlite3.Cursor) -> None:
        acc_cols = {r["name"] for r in cur.execute("PRAGMA table_info(accounts)").fetchall()}
        if "login" not in acc_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN login TEXT NOT NULL DEFAULT ''")
        if "password_salt" not in acc_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN password_salt TEXT NOT NULL DEFAULT ''")
        if "password_hash" not in acc_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''")
        cur.execute("UPDATE accounts SET login = LOWER(id) WHERE login = '' OR login IS NULL")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_login ON accounts(login) WHERE login != ''")

        dev_cols = {r["name"] for r in cur.execute("PRAGMA table_info(account_devices)").fetchall()}
        if "usage_json" not in dev_cols:
            cur.execute("ALTER TABLE account_devices ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'")

    def _get_setting(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        val = _parse_json_safe(row["value_json"], {})
        return val if isinstance(val, dict) else None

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
                self._set_setting("subscription", default_subscription())
            if self._get_setting("defaults") is None:
                self._set_setting("defaults", default_defaults())
            if self._get_setting("cluster") is None:
                self._set_setting("cluster", default_cluster())

            env_admin_token = os.environ.get("QUOTA_ADMIN_TOKEN", "").strip()
            env_admin_login = _normalize_login(os.environ.get("QUOTA_ADMIN_LOGIN", ""))
            env_admin_password = os.environ.get("QUOTA_ADMIN_PASSWORD", "")

            if self._get_setting("auth") is None:
                auth_obj: dict[str, Any] = {}
                if env_admin_token:
                    s, h = _hash_secret(env_admin_token)
                    auth_obj["adminTokenSalt"] = s
                    auth_obj["adminTokenHash"] = h
                self._set_setting("auth", auth_obj)

            existing = self._conn.execute("SELECT COUNT(*) AS cnt FROM accounts").fetchone()["cnt"]
            if existing == 0 and env_admin_login and env_admin_password:
                salt, pw_hash = _hash_secret(env_admin_password)
                ses_tok = _derive_session_token("admin", salt, pw_hash)
                self._conn.execute(
                    """
                    INSERT INTO accounts(
                        id, login, display_name, email, password_salt, password_hash,
                        token_hash, token_preview, is_admin, enabled,
                        gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                        enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                    ) VALUES ('admin', ?, 'Администратор', '', ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)
                    """,
                    (env_admin_login, salt, pw_hash, _sha256_hex(ses_tok), f"login:{env_admin_login}", now_iso),
                )
                self._log_audit("admin", "admin_setup", {"login": env_admin_login})
            self._conn.commit()

    def get_subscription(self) -> dict[str, Any]:
        with self._lock:
            base = default_subscription()
            saved = self._get_setting("subscription") or {}
            base.update(saved)
            for bk in BUCKETS:
                b = default_subscription()[bk]
                b.update(base.get(bk) or {})
                base[bk] = b
            return base

    def get_defaults(self) -> dict[str, Any]:
        with self._lock:
            base = default_defaults()
            base.update(self._get_setting("defaults") or {})
            return base

    def get_cluster(self) -> dict[str, Any]:
        with self._lock:
            base = default_cluster()
            base.update(self._get_setting("cluster") or {})
            return base

    def public_cluster(self) -> dict[str, Any]:
        c = self.get_cluster()
        pu = {**default_plugin_update(), **(c.get("pluginUpdate") if isinstance(c.get("pluginUpdate"), dict) else {})}
        return {
            "backupServerUrl": str(c.get("backupServerUrl") or ""),
            "hasBackupSecret": bool(c.get("backupSyncSecret")),
            "redirectServerUrl": str(c.get("redirectServerUrl") or ""),
            "lastMirrorAt": c.get("lastMirrorAt"),
            "lastMirrorStatus": str(c.get("lastMirrorStatus") or ""),
            "pluginUpdate": pu,
        }

    def needs_admin_setup(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM accounts WHERE is_admin = 1 AND password_hash != '' LIMIT 1"
            ).fetchone()
            return row is None

    def has_any_accounts(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM accounts").fetchone()
            return int(row["cnt"] or 0) > 0

    def verify_admin(self, cred: str) -> bool:
        token = str(cred or "").strip()
        if not token:
            return False
        env_tok = os.environ.get("QUOTA_ADMIN_TOKEN", "").strip()
        if env_tok and hmac.compare_digest(_sha256_hex(token), _sha256_hex(env_tok)):
            return True
        th = _sha256_hex(token)
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM accounts WHERE is_admin = 1 AND enabled = 1 AND token_hash = ?",
                (th,),
            ).fetchone()
            if row is not None:
                return True
            auth = self._get_setting("auth") or {}
            if auth.get("adminTokenSalt") and auth.get("adminTokenHash"):
                return _verify_secret(token, auth["adminTokenSalt"], auth["adminTokenHash"])
            return False

    def verify_cluster_secret(self, secret: str) -> bool:
        sec = str(secret or "").strip()
        if not sec:
            return False
        candidates = [
            os.environ.get("QUOTA_ADMIN_TOKEN", "").strip(),
            str(self.get_cluster().get("backupSyncSecret") or "").strip(),
        ]
        for cand in candidates:
            if cand and hmac.compare_digest(_sha256_hex(sec), _sha256_hex(cand)):
                return True
        return False

    def authenticate_account(self, token: str) -> dict[str, Any] | None:
        clean = str(token or "").strip()
        if not clean:
            return None
        th = _sha256_hex(clean)
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE token_hash = ?", (th,)).fetchone()
            return dict(row) if row else None

    def setup_admin(self, login_raw: str, password: str, display_name: str = "Администратор", setup_token: str = "") -> dict[str, Any]:
        with self._lock:
            if not self.needs_admin_setup():
                raise PermissionError("Администратор уже настроен")
            env_tok = os.environ.get("QUOTA_ADMIN_TOKEN", "").strip()
            if env_tok and self.has_any_accounts():
                if not setup_token or not hmac.compare_digest(_sha256_hex(setup_token), _sha256_hex(env_tok)):
                    raise ValueError("auth_required")
            login = _normalize_login(login_raw or "admin")
            if len(login) < 2:
                raise ValueError("Логин должен быть минимум 2 символа")
            if len(password) < 4:
                raise ValueError("Пароль должен быть минимум 4 символа")
            salt, pw_hash = _hash_secret(password)
            existing_adm = self._conn.execute("SELECT * FROM accounts WHERE is_admin = 1 LIMIT 1").fetchone()
            acc_id = existing_adm["id"] if existing_adm else "admin"
            ses_tok = _derive_session_token(acc_id, salt, pw_hash)
            th = _sha256_hex(ses_tok)
            if existing_adm:
                self._conn.execute(
                    "UPDATE accounts SET login = ?, password_salt = ?, password_hash = ?, token_hash = ?, token_preview = ?, enabled = 1 WHERE id = ?",
                    (login, salt, pw_hash, th, f"login:{login}", acc_id),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO accounts(
                        id, login, display_name, email, password_salt, password_hash,
                        token_hash, token_preview, is_admin, enabled,
                        gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                        enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                    ) VALUES (?, ?, ?, '', ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)
                    """,
                    (acc_id, login, display_name or "Администратор", salt, pw_hash, th, f"login:{login}", utc_iso()),
                )
            self._log_audit(acc_id, "admin_setup", {"login": login})
            self._conn.commit()
            acc_row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            cl = self.public_cluster()
            return {
                "ok": True,
                "sessionToken": ses_tok,
                "login": login,
                "isAdmin": True,
                "account": self.build_account_status(acc_row),
                "overview": self.build_admin_overview(),
                "redirectServerUrl": cl["redirectServerUrl"],
                "backupServerUrl": cl["backupServerUrl"],
            }

    def login_with_password(self, login_raw: str, password: str) -> dict[str, Any]:
        login = _normalize_login(login_raw)
        if not login or not password:
            raise ValueError("Введите логин и пароль")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE LOWER(login) = ? OR LOWER(id) = ? LIMIT 1",
                (login, login),
            ).fetchone()
            if not row:
                raise PermissionError("Неверный логин или пароль")
            acc = dict(row)
            if not acc.get("password_hash") or not acc.get("password_salt"):
                raise PermissionError("Для этого аккаунта пароль ещё не задан администратором")
            if not _verify_secret(password, acc["password_salt"], acc["password_hash"]):
                raise PermissionError("Неверный логин или пароль")
            ses_tok = _derive_session_token(acc["id"], acc["password_salt"], acc["password_hash"])
            cl = self.public_cluster()
            out: dict[str, Any] = {
                "ok": True,
                "sessionToken": ses_tok,
                "login": str(acc.get("login") or acc["id"]).lower(),
                "isAdmin": bool(acc["is_admin"]),
                "account": self.build_account_status(acc),
                "redirectServerUrl": cl["redirectServerUrl"],
                "backupServerUrl": cl["backupServerUrl"],
            }
            if acc["is_admin"]:
                out["overview"] = self.build_admin_overview()
            return out

    def bootstrap_admin(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            login = _normalize_login(body.get("login") or "admin")
            password = str(body.get("password") or "")
            display_name = str(body.get("displayName") or "Администратор").strip()
            ses_tok = str(body.get("adminAccountToken") or "").strip()
            adm = self._conn.execute("SELECT * FROM accounts WHERE is_admin = 1 LIMIT 1").fetchone()
            if not adm:
                salt, pw_hash = ("", "")
                if password:
                    salt, pw_hash = _hash_secret(password)
                    ses_tok = _derive_session_token("admin", salt, pw_hash)
                elif not ses_tok:
                    ses_tok = "fqg_usr_" + secrets.token_hex(16)
                self._conn.execute(
                    """
                    INSERT INTO accounts(
                        id, login, display_name, email, password_salt, password_hash,
                        token_hash, token_preview, is_admin, enabled,
                        gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                        enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                    ) VALUES ('admin', ?, ?, '', ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)
                    """,
                    (login, display_name, salt, pw_hash, _sha256_hex(ses_tok), f"login:{login}" if password else ses_tok[:12] + "...", utc_iso()),
                )
                self._log_audit("admin", "account_created", {"login": login, "isAdmin": True})
                self._conn.commit()
                return {"ok": True, "created": True, "adminAccountId": "admin", "login": login, "adminAccountToken": ses_tok}

            if password:
                salt, pw_hash = _hash_secret(password)
                ses_tok = _derive_session_token(adm["id"], salt, pw_hash)
                self._conn.execute(
                    "UPDATE accounts SET login = ?, password_salt = ?, password_hash = ?, token_hash = ?, token_preview = ? WHERE id = ?",
                    (login, salt, pw_hash, _sha256_hex(ses_tok), f"login:{login}", adm["id"]),
                )
                self._conn.commit()
                return {"ok": True, "created": False, "updated": True, "adminAccountId": adm["id"], "login": login, "adminAccountToken": ses_tok}
            if body.get("forceSyncToken") and ses_tok:
                self._conn.execute(
                    "UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?",
                    (_sha256_hex(ses_tok), ses_tok[:12] + "...", adm["id"]),
                )
                self._conn.commit()
                return {"ok": True, "created": False, "updated": True, "adminAccountId": adm["id"], "login": adm["login"] or adm["id"], "adminAccountToken": ses_tok}
            return {"ok": True, "created": False, "adminAccountId": adm["id"], "login": adm["login"] or adm["id"]}

    def _load_ledger_map(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM quota_ledger").fetchall()
        return {(str(r["account_id"]), str(r["bucket"]), str(r["window_key"])): dict(r) for r in rows}

    def _window_view(
        self,
        sub: dict[str, Any],
        ledger_map: dict[tuple[str, str, str], dict[str, Any]],
        bucket: str,
        win_key: str,
        account_row: dict[str, Any] | None,
        now_sec: float,
    ) -> dict[str, Any]:
        b_sub = sub.get(bucket) or {}
        is_5h = win_key == "5h"
        live_rem_raw = b_sub.get("live5hRemainingPct" if is_5h else "live7dRemainingPct")
        live_rst_iso = clean_reset_iso(b_sub.get("live5hResetIso" if is_5h else "live7dResetIso"))
        live_upd_iso = b_sub.get("live5hUpdatedAt" if is_5h else "live7dUpdatedAt")
        expired = is_cycle_expired(live_rst_iso, now_sec)
        has_live = live_rem_raw is not None

        share_pct = 100.0
        if account_row:
            if bucket == "gemini":
                share_pct = float(account_row["gemini_5h_pct" if is_5h else "gemini_7d_pct"])
            else:
                share_pct = float(account_row["claude_5h_pct" if is_5h else "claude_7d_pct"])
        eff_share = max(0.1, share_pct)

        if expired:
            return {
                "familyUsedUnits": 0.0,
                "familyLimitUnits": 100.0,
                "familyPct": 0.0,
                "familyRemainingPct": 100.0,
                "quotaSource": "google_ls",
                "liveUpdatedAt": live_upd_iso,
                "usedUnits": 0.0,
                "personalLimitUnits": _r1(share_pct),
                "sharePct": _r1(share_pct),
                "personalPct": 0.0,
                "personalRemainingPct": 100.0,
                "planPct": 0.0,
                "resetInSec": 0,
                "resetIso": None,
                "active": False,
                "calls": 0,
                "tokens": 0,
                "uncachedTokens": 0,
                "cacheTokens": 0,
            }

        if not has_live:
            return {
                "familyUsedUnits": 0.0,
                "familyLimitUnits": 100.0,
                "familyPct": 0.0,
                "familyRemainingPct": 100.0,
                "quotaSource": "awaiting_ls",
                "liveUpdatedAt": None,
                "usedUnits": 0.0,
                "personalLimitUnits": _r1(share_pct),
                "sharePct": _r1(share_pct),
                "personalPct": 0.0,
                "personalRemainingPct": 100.0,
                "planPct": 0.0,
                "resetInSec": 0,
                "resetIso": None,
                "active": False,
                "calls": 0,
                "tokens": 0,
                "uncachedTokens": 0,
                "cacheTokens": 0,
            }

        fam_rem = _r1(max(0.0, min(100.0, float(live_rem_raw))))
        fam_pct = _r1(max(0.0, 100.0 - fam_rem))
        live_rst_ts = parse_iso_ts(live_rst_iso) if live_rst_iso else 0.0
        reset_in_sec = max(0, int(live_rst_ts - now_sec)) if live_rst_ts > now_sec else 0

        raw_plan_pct = 0.0
        if account_row:
            lr = ledger_map.get((account_row["id"], bucket, win_key))
            if lr:
                lr_rst = clean_reset_iso(lr.get("cycle_reset_iso"))
                if not live_rst_iso or not lr_rst or abs(parse_iso_ts(lr_rst) - live_rst_ts) <= 1800.0:
                    raw_plan_pct = max(0.0, float(lr.get("spent_plan_pct") or 0.0))
        else:
            raw_plan_pct = fam_pct

        sum_accounts_raw = 0.0
        for (_, lbk, lwk), lr in ledger_map.items():
            if lbk != bucket or lwk != win_key:
                continue
            lr_rst = clean_reset_iso(lr.get("cycle_reset_iso"))
            if not live_rst_iso or not lr_rst or abs(parse_iso_ts(lr_rst) - live_rst_ts) <= 1800.0:
                sum_accounts_raw += max(0.0, float(lr.get("spent_plan_pct") or 0.0))
        sum_accounts_plan_pct = _r1(sum_accounts_raw)
        unattributed_plan_pct = max(0.0, _r1(fam_pct - sum_accounts_raw))
        init_base_k = "initialBaseline5hPct" if is_5h else "initialBaseline7dPct"
        initial_baseline_pct = _r1(max(0.0, float(b_sub.get(init_base_k) or 0.0)))
        live_upd_ts = parse_iso_ts(live_upd_iso) if live_upd_iso else 0.0
        stale_after_sec = 7200.0 if is_5h else 21600.0
        stale = live_upd_ts > 0.0 and (now_sec - live_upd_ts) > stale_after_sec

        plan_pct = _r1(raw_plan_pct) if account_row else fam_pct
        personal_pct = _r1((raw_plan_pct / eff_share) * 100.0) if account_row else fam_pct
        return {
            "familyUsedUnits": fam_pct,
            "familyLimitUnits": 100.0,
            "familyPct": fam_pct,
            "familyRemainingPct": fam_rem,
            "quotaSource": "google_ls",
            "liveUpdatedAt": live_upd_iso,
            "stale": stale,
            "sumAccountsPlanPct": sum_accounts_plan_pct,
            "unattributedPlanPct": unattributed_plan_pct,
            "initialBaselinePct": initial_baseline_pct,
            "usedUnits": plan_pct,
            "personalLimitUnits": _r1(share_pct),
            "sharePct": _r1(share_pct),
            "personalPct": personal_pct,
            "personalRemainingPct": max(0.0, _r1(100.0 - personal_pct)),
            "planPct": plan_pct,
            "resetInSec": reset_in_sec,
            "resetIso": live_rst_iso or None,
            "active": fam_pct > 0 or reset_in_sec > 0,
            "calls": 0,
            "tokens": 0,
            "uncachedTokens": 0,
            "cacheTokens": 0,
        }

    def _build_buckets_view(
        self,
        sub: dict[str, Any],
        ledger_map: dict[tuple[str, str, str], dict[str, Any]],
        account_row: dict[str, Any] | None,
        now_sec: float,
    ) -> dict[str, Any]:
        return {
            bk: {
                "label": "Claude / GPT" if bk == "claudeGpt" else "Gemini",
                "session5h": self._window_view(sub, ledger_map, bk, "5h", account_row, now_sec),
                "weekly7d": self._window_view(sub, ledger_map, bk, "7d", account_row, now_sec),
            }
            for bk in BUCKETS
        }

    def _format_device(self, sub: dict[str, Any], dr: dict[str, Any], shares: dict[str, float], now_sec: float) -> dict[str, Any]:
        usage = _parse_json_safe(dr.get("usage_json"), {})

        def fmt_win(bk: str, wk: str, sh: float) -> dict[str, Any]:
            b_sub = sub.get(bk) or {}
            live_rst = clean_reset_iso(b_sub.get("live5hResetIso" if wk == "5h" else "live7dResetIso"))
            if is_cycle_expired(live_rst, now_sec):
                return {"planPct": 0.0, "personalPct": 0.0, "turns": 0}
            entry = usage.get(f"{bk}_{wk}") if isinstance(usage.get(f"{bk}_{wk}"), dict) else {}
            e_rst = clean_reset_iso(entry.get("resetIso"))
            if live_rst and e_rst and abs(parse_iso_ts(e_rst) - parse_iso_ts(live_rst)) > 1800.0:
                return {"planPct": 0.0, "personalPct": 0.0, "turns": 0}
            pct = max(0.0, float(entry.get("pct") or 0.0))
            turns = int(entry.get("turns") or 0)
            return {"planPct": _r1(pct), "personalPct": _r1((pct / max(0.1, sh)) * 100.0), "turns": turns}

        return {
            "deviceId": str(dr["device_id"]),
            "deviceName": str(dr.get("device_name") or dr.get("hostname") or dr["device_id"]),
            "hostname": str(dr.get("hostname") or ""),
            "platform": str(dr.get("platform") or ""),
            "pluginVersion": str(dr.get("plugin_version") or ""),
            "enabled": bool(dr.get("enabled", 1)),
            "firstSeenAt": dr.get("first_seen_at"),
            "lastSeenAt": dr.get("last_seen_at"),
            "lastModel": dr.get("last_model") or "",
            "gemini5h": fmt_win("gemini", "5h", shares["g5"]),
            "gemini7d": fmt_win("gemini", "7d", shares["g7"]),
            "claude5h": fmt_win("claudeGpt", "5h", shares["c5"]),
            "claude7d": fmt_win("claudeGpt", "7d", shares["c7"]),
        }

    def build_account_status(
        self,
        acc_row: dict[str, Any],
        now_sec: float | None = None,
        sub: dict[str, Any] | None = None,
        ledger_map: dict[tuple[str, str, str], dict[str, Any]] | None = None,
        dev_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            cur_now = time.time() if now_sec is None else float(now_sec)
            eff_sub = sub if sub is not None else self.get_subscription()
            eff_ledger = ledger_map if ledger_map is not None else self._load_ledger_map()
            if dev_rows is None:
                rows = self._conn.execute(
                    "SELECT * FROM account_devices WHERE account_id = ? ORDER BY last_seen_at DESC",
                    (acc_row["id"],),
                ).fetchall()
                dev_rows = [dict(r) for r in rows]

            shares = {
                "g5": float(acc_row["gemini_5h_pct"]),
                "g7": float(acc_row["gemini_7d_pct"]),
                "c5": float(acc_row["claude_5h_pct"]),
                "c7": float(acc_row["claude_7d_pct"]),
            }
            buckets = self._build_buckets_view(eff_sub, eff_ledger, acc_row, cur_now)
            devs = [self._format_device(eff_sub, d, shares, cur_now) for d in dev_rows]
            return {
                "id": acc_row["id"],
                "login": str(acc_row.get("login") or acc_row["id"]).lower(),
                "displayName": acc_row["display_name"],
                "email": acc_row.get("email") or "",
                "hasPassword": bool(acc_row.get("password_hash")),
                "tokenPreview": acc_row.get("token_preview") or "",
                "isAdmin": bool(acc_row["is_admin"]),
                "enabled": bool(acc_row["enabled"]),
                "enforcementMode": acc_row.get("enforcement_mode") or "hard_block",
                "warnPct1": float(acc_row.get("warn_pct_1") or 80.0),
                "warnPct2": float(acc_row.get("warn_pct_2") or 95.0),
                "blockHeavySubagents": bool(acc_row.get("block_heavy_subagents", 1)),
                "gemini5hPct": shares["g5"],
                "gemini7dPct": shares["g7"],
                "claude5hPct": shares["c5"],
                "claude7dPct": shares["c7"],
                "lastSeenAt": acc_row.get("last_seen_at"),
                "lastHostname": acc_row.get("last_hostname"),
                "lastModel": acc_row.get("last_model"),
                "createdAt": acc_row.get("created_at"),
                "deviceCount": len(devs),
                "activeDeviceCount": sum(1 for d in devs if d["enabled"]),
                "devices": devs,
                "gemini": buckets["gemini"],
                "claudeGpt": buckets["claudeGpt"],
                "subscription": {
                    "plan": eff_sub.get("plan", "ultra_5x"),
                    "planLabel": eff_sub.get("planLabel", "Google AI Ultra (5x)"),
                    "calibrated": bool(eff_sub.get("calibrated")),
                    "lastLsSyncAt": eff_sub.get("lastLsSyncAt"),
                    "primaryGoogleEmail": eff_sub.get("primaryGoogleEmail") or None,
                },
            }

    def build_admin_overview(self, now_sec: float | None = None) -> dict[str, Any]:
        with self._lock:
            cur_now = time.time() if now_sec is None else float(now_sec)
            sub = self.get_subscription()
            defaults = self.get_defaults()
            ledger_map = self._load_ledger_map()
            family_pool = self._build_buckets_view(sub, ledger_map, None, cur_now)

            acc_rows = [dict(r) for r in self._conn.execute("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC").fetchall()]
            dev_rows = [dict(r) for r in self._conn.execute("SELECT * FROM account_devices ORDER BY last_seen_at DESC").fetchall()]
            devs_by_acc: dict[str, list[dict[str, Any]]] = {}
            for dr in dev_rows:
                devs_by_acc.setdefault(str(dr["account_id"]), []).append(dr)

            accounts = [
                self.build_account_status(a, cur_now, sub=sub, ledger_map=ledger_map, dev_rows=devs_by_acc.get(a["id"], []))
                for a in acc_rows
            ]
            audit_rows = self._conn.execute("SELECT id, ts, account_id, event_type, details_json FROM audit_log ORDER BY id DESC LIMIT 50").fetchall()
            audit_log = [
                {
                    "id": ar["id"],
                    "ts": ar["ts"],
                    "accountId": ar["account_id"],
                    "eventType": ar["event_type"],
                    "details": _parse_json_safe(ar["details_json"], {}),
                }
                for ar in audit_rows
            ]
            return {
                "generatedAt": utc_iso(cur_now),
                "version": APP_VERSION,
                "subscription": sub,
                "defaults": defaults,
                "cluster": self.public_cluster(),
                "familyPool": family_pool,
                "accounts": accounts,
                "auditLog": audit_log,
            }

    def touch_device(
        self,
        account_id: str,
        device_id: str,
        device_name: str = "",
        hostname: str = "",
        platform: str = "",
        plugin_version: str = "",
        model_name: str = "",
    ) -> bool:
        now_iso = utc_iso()
        did = (device_id or "").strip() or f"legacy_{(hostname or 'default').lower()}"
        dname = (device_name or hostname or did).strip()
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
                "SELECT enabled FROM account_devices WHERE account_id = ? AND device_id = ?",
                (account_id, did),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO account_devices(
                        device_id, account_id, device_name, hostname, platform,
                        plugin_version, enabled, usage_json, first_seen_at, last_seen_at, last_model
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, '{}', ?, ?, ?)
                    """,
                    (did, account_id, dname, hostname, platform, plugin_version, now_iso, now_iso, model_name),
                )
                enabled = True
            else:
                enabled = bool(existing["enabled"])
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
                    (hostname, hostname, platform, platform, plugin_version, plugin_version, now_iso, model_name, model_name, account_id, did),
                )
            self._conn.commit()
            return enabled

    def apply_google_sync(
        self,
        acc_row: dict[str, Any],
        device_id: str,
        ls_snapshot: dict[str, Any] | None,
        *,
        is_turn_sync: bool = False,
        client_deltas: dict[str, Any] | None = None,
        client_pre_ts: float = 0.0,
        active_bucket: str = "",
        now_sec: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            cur_now = time.time() if now_sec is None else float(now_sec)
            now_iso = utc_iso(cur_now)
            sub = self.get_subscription()
            res = compute_google_sync_deltas(
                sub,
                ls_snapshot,
                acc_row["id"],
                bool(acc_row["is_admin"]),
                client_deltas=client_deltas,
                client_pre_ts=client_pre_ts,
                is_turn_sync=is_turn_sync,
                active_bucket=active_bucket,
                now_ts=cur_now,
            )
            if not res["applied"]:
                return res

            reset_keys = {f"{bk}_{wk}" for bk, wk, _ in res["resetWindows"]}
            for bk, wk, _ in res["resetWindows"]:
                self._conn.execute("DELETE FROM quota_ledger WHERE bucket = ? AND window_key = ?", (bk, wk))
                for dr in self._conn.execute("SELECT account_id, device_id, usage_json FROM account_devices").fetchall():
                    u = _parse_json_safe(dr["usage_json"], {})
                    if f"{bk}_{wk}" in u:
                        del u[f"{bk}_{wk}"]
                        self._conn.execute(
                            "UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?",
                            (json.dumps(u, ensure_ascii=False), dr["account_id"], dr["device_id"]),
                        )

            dev_usage: dict[str, Any] | None = None
            dev_dirty = False
            if device_id:
                drow = self._conn.execute(
                    "SELECT usage_json FROM account_devices WHERE account_id = ? AND device_id = ?",
                    (acc_row["id"], device_id),
                ).fetchone()
                if drow:
                    dev_usage = _parse_json_safe(drow["usage_json"], {})

            for item in res["deltas"]:
                delta = float(item["deltaPlanPct"] or 0.0)
                if delta <= 0.0:
                    continue
                bk = item["bucket"]
                wk = item["window"]
                prev_row = self._conn.execute(
                    "SELECT spent_plan_pct FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                    (acc_row["id"], bk, wk),
                ).fetchone()
                prev_val = float(prev_row["spent_plan_pct"]) if (prev_row and f"{bk}_{wk}" not in reset_keys) else 0.0
                next_val = _r4(prev_val + delta)
                self._conn.execute(
                    """
                    INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, bucket, window_key) DO UPDATE SET
                        spent_plan_pct=excluded.spent_plan_pct,
                        cycle_reset_iso=excluded.cycle_reset_iso,
                        updated_at=excluded.updated_at
                    """,
                    (acc_row["id"], bk, wk, next_val, item["resetIso"] or "", now_iso),
                )
                if dev_usage is not None:
                    dk = f"{bk}_{wk}"
                    prev_d = dev_usage.get(dk) if isinstance(dev_usage.get(dk), dict) else {}
                    dev_usage[dk] = {
                        "pct": _r4(float(prev_d.get("pct") or 0.0) + delta),
                        "turns": int(prev_d.get("turns") or 0) + 1,
                        "resetIso": item["resetIso"] or "",
                    }
                    dev_dirty = True

            if dev_dirty and dev_usage is not None and device_id:
                self._conn.execute(
                    "UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?",
                    (json.dumps(dev_usage, ensure_ascii=False), acc_row["id"], device_id),
                )

            # Reconcile initialBaseline directly against real Google used minus sum of ledger rows
            for item in res["deltas"]:
                bk = item["bucket"]
                wk = item["window"]
                rst_iso = clean_reset_iso(item.get("resetIso"))
                rst_ts = parse_iso_ts(rst_iso) if rst_iso else 0.0
                rem_pct = max(0.0, min(100.0, float(item.get("remainingPct", 100.0))))
                google_used = max(0.0, 100.0 - rem_pct)
                sum_users = 0.0
                for lr in self._conn.execute(
                    "SELECT spent_plan_pct, cycle_reset_iso FROM quota_ledger WHERE bucket = ? AND window_key = ?",
                    (bk, wk),
                ).fetchall():
                    lr_rst = clean_reset_iso(lr["cycle_reset_iso"])
                    if not rst_iso or not lr_rst or abs(parse_iso_ts(lr_rst) - rst_ts) <= 1800.0:
                        sum_users += max(0.0, float(lr["spent_plan_pct"] or 0.0))
                base_k = "initialBaseline5hPct" if wk == "5h" else "initialBaseline7dPct"
                sub.setdefault(bk, {})[base_k] = _r4(max(0.0, google_used - sum_users))

            self._set_setting("subscription", sub)
            self._conn.commit()
            return res

    def record_exhausted(self, account_id: str, bucket: str, model_name: str, device_id: str = "") -> None:
        with self._lock:
            sub = self.get_subscription()
            b = "claudeGpt" if bucket == "claudeGpt" else "gemini"
            sub["lastExhaustedAlert"] = {"ts": utc_iso(), "accountId": account_id, "bucket": b, "rawModel": model_name}
            self._set_setting("subscription", sub)
            self._log_audit(account_id, "quota_exhausted", {"bucket": b, "modelName": model_name, "deviceId": device_id})
            self._conn.commit()

    def record_client_event(self, account_id: str, event_type: str, details: dict[str, Any]) -> None:
        with self._lock:
            self._log_audit(account_id, event_type, details)
            self._conn.commit()

    def create_account(self, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        with self._lock:
            display_name = str(body.get("displayName") or body.get("login") or "").strip()
            login = _normalize_login(body.get("login") or display_name)
            if not display_name or not login:
                raise ValueError("Укажите имя и логин")
            if not body.get("upsert"):
                dup = self._conn.execute("SELECT 1 FROM accounts WHERE LOWER(login) = ?", (login,)).fetchone()
                if dup:
                    raise ValueError(f"Логин «{login}» уже занят")
            cand_id = _slugify(str(body.get("id") or login))
            if not body.get("upsert"):
                base_id = cand_id
                idx = 2
                while self._conn.execute("SELECT 1 FROM accounts WHERE id = ?", (cand_id,)).fetchone():
                    cand_id = f"{base_id}-{idx}"
                    idx += 1

            password = str(body.get("password") or "")
            raw_token = str(body.get("accountToken") or "").strip()
            salt, pw_hash = ("", "")
            if password:
                salt, pw_hash = _hash_secret(password)
                raw_token = _derive_session_token(cand_id, salt, pw_hash)
            elif not raw_token:
                raw_token = "fqg_usr_" + secrets.token_hex(16)

            defs = self.get_defaults()
            def_pct = float(defs.get("defaultSharePct") or 50.0)
            clamp = lambda v: max(0.0, min(100.0, float(v)))
            mode = str(body.get("enforcementMode") or defs.get("defaultEnforcementMode") or "hard_block")
            if mode not in ENFORCEMENT_MODES:
                mode = "hard_block"

            self._conn.execute(
                """
                INSERT INTO accounts(
                    id, login, display_name, email, password_salt, password_hash,
                    token_hash, token_preview, is_admin, enabled,
                    gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                    enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    login=excluded.login, display_name=excluded.display_name, email=excluded.email,
                    password_salt=CASE WHEN excluded.password_salt != '' THEN excluded.password_salt ELSE accounts.password_salt END,
                    password_hash=CASE WHEN excluded.password_hash != '' THEN excluded.password_hash ELSE accounts.password_hash END,
                    token_hash=excluded.token_hash, token_preview=excluded.token_preview,
                    enabled=excluded.enabled, gemini_5h_pct=excluded.gemini_5h_pct,
                    gemini_7d_pct=excluded.gemini_7d_pct, claude_5h_pct=excluded.claude_5h_pct,
                    claude_7d_pct=excluded.claude_7d_pct, enforcement_mode=excluded.enforcement_mode,
                    warn_pct_1=excluded.warn_pct_1, warn_pct_2=excluded.warn_pct_2,
                    block_heavy_subagents=excluded.block_heavy_subagents
                """,
                (
                    cand_id,
                    login,
                    display_name,
                    str(body.get("email") or "").strip(),
                    salt,
                    pw_hash,
                    _sha256_hex(raw_token),
                    f"login:{login}" if password else raw_token[:12] + "...",
                    1 if body.get("isAdmin") else 0,
                    1 if body.get("enabled", True) else 0,
                    clamp(body.get("gemini5hPct", def_pct)),
                    clamp(body.get("gemini7dPct", def_pct)),
                    clamp(body.get("claude5hPct", def_pct)),
                    clamp(body.get("claude7dPct", def_pct)),
                    mode,
                    float(body.get("warnPct1", defs.get("warnPct1", 80.0))),
                    float(body.get("warnPct2", defs.get("warnPct2", 95.0))),
                    1 if body.get("blockHeavySubagents", defs.get("blockHeavySubagents", True)) else 0,
                    utc_iso(),
                ),
            )
            self._log_audit(cand_id, "account_created", {"login": login, "displayName": display_name, "mode": mode})
            self._conn.commit()
            row = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (cand_id,)).fetchone())
            return self.build_account_status(row), raw_token

    def update_account(self, acc_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            updates: list[str] = []
            vals: list[Any] = []
            if "displayName" in body and str(body["displayName"] or "").strip():
                updates.append("display_name = ?")
                vals.append(str(body["displayName"]).strip())
            eff_login = str(row["login"] or acc_id).lower()
            if "login" in body and _normalize_login(body["login"]):
                nl = _normalize_login(body["login"])
                dup = self._conn.execute("SELECT 1 FROM accounts WHERE LOWER(login) = ? AND id != ?", (nl, acc_id)).fetchone()
                if dup:
                    raise ValueError(f"Логин «{nl}» уже занят")
                eff_login = nl
                updates.append("login = ?")
                vals.append(nl)
                if row["password_hash"]:
                    updates.append("token_preview = ?")
                    vals.append(f"login:{nl}")
            if "password" in body and str(body.get("password") or ""):
                pw = str(body["password"])
                if len(pw) < 4:
                    raise ValueError("Пароль должен быть минимум 4 символа")
                salt, pw_hash = _hash_secret(pw)
                ses_tok = _derive_session_token(acc_id, salt, pw_hash)
                updates.extend(["password_salt = ?", "password_hash = ?", "token_hash = ?", "token_preview = ?"])
                vals.extend([salt, pw_hash, _sha256_hex(ses_tok), f"login:{eff_login}"])
            if "email" in body:
                updates.append("email = ?")
                vals.append(str(body["email"] or "").strip())
            if "enabled" in body:
                updates.append("enabled = ?")
                vals.append(1 if body["enabled"] else 0)
            for jk, col in (
                ("gemini5hPct", "gemini_5h_pct"),
                ("gemini7dPct", "gemini_7d_pct"),
                ("claude5hPct", "claude_5h_pct"),
                ("claude7dPct", "claude_7d_pct"),
            ):
                if jk in body:
                    updates.append(f"{col} = ?")
                    vals.append(max(0.0, min(100.0, float(body[jk]))))
            if "enforcementMode" in body and body["enforcementMode"] in ENFORCEMENT_MODES:
                updates.append("enforcement_mode = ?")
                vals.append(body["enforcementMode"])
            if "warnPct1" in body:
                updates.append("warn_pct_1 = ?")
                vals.append(max(1.0, min(99.0, float(body["warnPct1"]))))
            if "warnPct2" in body:
                updates.append("warn_pct_2 = ?")
                vals.append(max(1.0, min(99.0, float(body["warnPct2"]))))
            if "blockHeavySubagents" in body:
                updates.append("block_heavy_subagents = ?")
                vals.append(1 if body["blockHeavySubagents"] else 0)
            if updates:
                vals.append(acc_id)
                self._conn.execute(f"UPDATE accounts SET {', '.join(updates)} WHERE id = ?", vals)
                self._log_audit(acc_id, "admin_update", {"fields": [u.split(" ")[0] for u in updates]})
                self._conn.commit()
            fresh = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            return self.build_account_status(fresh)

    def delete_account(self, acc_id: str) -> None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            if row["is_admin"]:
                raise ValueError("Нельзя удалить администратора")
            self._conn.execute("DELETE FROM accounts WHERE id = ?", (acc_id,))
            self._log_audit(acc_id, "account_deleted", {"displayName": row["display_name"]})
            self._conn.commit()

    def rotate_account_token(self, acc_id: str) -> tuple[dict[str, Any], str]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            new_tok = "fqg_usr_" + secrets.token_hex(16)
            self._conn.execute(
                "UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?",
                (_sha256_hex(new_tok), new_tok[:12] + "...", acc_id),
            )
            self._log_audit(acc_id, "token_rotated", {})
            self._conn.commit()
            fresh = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            return self.build_account_status(fresh), new_tok

    def reset_account_usage(self, acc_id: str, bucket: str = "both") -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            sub = self.get_subscription()
            reset_buckets = ("gemini",) if bucket == "gemini" else (("claudeGpt",) if bucket == "claudeGpt" else BUCKETS)
            for bk in reset_buckets:
                for wk in WINDOWS:
                    lr = self._conn.execute(
                        "SELECT spent_plan_pct FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                        (acc_id, bk, wk),
                    ).fetchone()
                    if lr and float(lr["spent_plan_pct"]) > 0:
                        base_k = "initialBaseline5hPct" if wk == "5h" else "initialBaseline7dPct"
                        sub[bk][base_k] = _r4(float(sub[bk].get(base_k) or 0.0) + float(lr["spent_plan_pct"]))
                    self._conn.execute(
                        "DELETE FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                        (acc_id, bk, wk),
                    )
            for dr in self._conn.execute("SELECT device_id, usage_json FROM account_devices WHERE account_id = ?", (acc_id,)).fetchall():
                u = _parse_json_safe(dr["usage_json"], {})
                changed = False
                for bk in reset_buckets:
                    for wk in WINDOWS:
                        if f"{bk}_{wk}" in u:
                            del u[f"{bk}_{wk}"]
                            changed = True
                if changed:
                    self._conn.execute(
                        "UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?",
                        (json.dumps(u, ensure_ascii=False), acc_id, dr["device_id"]),
                    )
            self._set_setting("subscription", sub)
            self._log_audit(acc_id, "usage_reset", {"bucket": bucket})
            self._conn.commit()
            return self.build_account_status(dict(row))

    def set_account_usage(self, acc_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if not row:
                raise KeyError("Account not found")
            rebalance = body.get("rebalance", True) is not False
            sub = self.get_subscription()
            now_iso = utc_iso()
            fields = (
                ("gemini5hPlanPct", "gemini", "5h", "gemini_5h_pct"),
                ("gemini7dPlanPct", "gemini", "7d", "gemini_7d_pct"),
                ("claude5hPlanPct", "claudeGpt", "5h", "claude_5h_pct"),
                ("claude7dPlanPct", "claudeGpt", "7d", "claude_7d_pct"),
            )
            applied: dict[str, Any] = {}
            rebalanced: dict[str, Any] = {}
            all_accs = [dict(r) for r in self._conn.execute("SELECT * FROM accounts WHERE enabled = 1").fetchall()]

            now_sec = time.time()
            for key, bk, wk, share_col in fields:
                if key not in body:
                    continue
                raw_val = body[key]
                b_sub = sub.get(bk) or {}
                rst_iso = clean_reset_iso(b_sub.get("live5hResetIso" if wk == "5h" else "live7dResetIso"))
                cycle_expired = is_cycle_expired(rst_iso, now_sec)
                rem_raw = b_sub.get("live5hRemainingPct" if wk == "5h" else "live7dRemainingPct")
                base_k = "initialBaseline5hPct" if wk == "5h" else "initialBaseline7dPct"
                google_used = max(0.0, 100.0 - float(rem_raw)) if (not cycle_expired and rem_raw is not None) else 0.0

                if raw_val is None or raw_val == "":
                    prev_lr = self._conn.execute(
                        "SELECT spent_plan_pct FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                        (acc_id, bk, wk),
                    ).fetchone()
                    if prev_lr and not cycle_expired and float(prev_lr["spent_plan_pct"] or 0.0) > 0:
                        sub.setdefault(bk, {})[base_k] = _r4(float(sub.get(bk, {}).get(base_k) or 0.0) + float(prev_lr["spent_plan_pct"]))
                    self._conn.execute(
                        "DELETE FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                        (acc_id, bk, wk),
                    )
                    applied[key] = None
                    continue
                target = float(raw_val)
                if not (0.0 <= target <= 100.0):
                    raise ValueError(f"Invalid {key}: must be 0..100")
                target_r = _r1(target)
                self._conn.execute(
                    """
                    INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, bucket, window_key) DO UPDATE SET
                        spent_plan_pct=excluded.spent_plan_pct, cycle_reset_iso=excluded.cycle_reset_iso, updated_at=excluded.updated_at
                    """,
                    (acc_id, bk, wk, target_r, "" if cycle_expired else rst_iso, now_iso),
                )
                applied[key] = target_r

                if rebalance:
                    others = [a for a in all_accs if a["id"] != acc_id]
                    if others and google_used > 0.0:
                        rem_pool = max(0.0, _r1(google_used - target_r))
                        prev_w = []
                        for o in others:
                            lr = self._conn.execute(
                                "SELECT spent_plan_pct FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?",
                                (o["id"], bk, wk),
                            ).fetchone()
                            prev_w.append(float(lr["spent_plan_pct"]) if lr else 0.0)
                        sum_prev = sum(prev_w)
                        sh_w = [max(0.1, float(o[share_col] or 50.0)) for o in others]
                        sum_sh = sum(sh_w)
                        alloc = 0.0
                        for idx, o in enumerate(others):
                            if idx == len(others) - 1:
                                o_pct = max(0.0, _r1(rem_pool - alloc))
                            else:
                                w = (prev_w[idx] / sum_prev) if sum_prev > 0 else (sh_w[idx] / sum_sh)
                                o_pct = max(0.0, _r1(rem_pool * w))
                                alloc = _r1(alloc + o_pct)
                            self._conn.execute(
                                """
                                INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(account_id, bucket, window_key) DO UPDATE SET
                                    spent_plan_pct=excluded.spent_plan_pct, cycle_reset_iso=excluded.cycle_reset_iso, updated_at=excluded.updated_at
                                """,
                                (o["id"], bk, wk, o_pct, rst_iso, now_iso),
                            )
                            rebalanced[f"{o['id']}.{key}"] = o_pct
                        sub.setdefault(bk, {})[base_k] = 0.0
                else:
                    rst_ts = parse_iso_ts(rst_iso) if rst_iso else 0.0
                    sum_users = 0.0
                    for lr in self._conn.execute(
                        "SELECT spent_plan_pct, cycle_reset_iso FROM quota_ledger WHERE bucket = ? AND window_key = ?",
                        (bk, wk),
                    ).fetchall():
                        lr_rst = clean_reset_iso(lr["cycle_reset_iso"])
                        if not rst_iso or not lr_rst or abs(parse_iso_ts(lr_rst) - rst_ts) <= 1800.0:
                            sum_users += max(0.0, float(lr["spent_plan_pct"] or 0.0))
                    sub.setdefault(bk, {})[base_k] = _r4(max(0.0, google_used - sum_users))

            self._set_setting("subscription", sub)
            self._log_audit(acc_id, "usage_manual_set", {"applied": applied, "rebalanced": rebalanced})
            self._conn.commit()
            return self.build_account_status(dict(row)), applied, rebalanced

    def update_device(self, acc_id: str, dev_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            dr = self._conn.execute("SELECT * FROM account_devices WHERE account_id = ? AND device_id = ?", (acc_id, dev_id)).fetchone()
            if not dr:
                raise KeyError("Device not found")
            updates: list[str] = []
            vals: list[Any] = []
            if "deviceName" in body and str(body["deviceName"] or "").strip():
                updates.append("device_name = ?")
                vals.append(str(body["deviceName"]).strip())
            if "enabled" in body:
                updates.append("enabled = ?")
                vals.append(1 if body["enabled"] else 0)
            if updates:
                vals.extend([acc_id, dev_id])
                self._conn.execute(f"UPDATE account_devices SET {', '.join(updates)} WHERE account_id = ? AND device_id = ?", vals)
                self._log_audit(acc_id, "device_updated", {"deviceId": dev_id})
                self._conn.commit()
            acc = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            return self.build_account_status(acc)

    def delete_device(self, acc_id: str, dev_id: str) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute("DELETE FROM account_devices WHERE account_id = ? AND device_id = ?", (acc_id, dev_id))
            if cur.rowcount == 0:
                raise KeyError("Device not found")
            self._log_audit(acc_id, "device_deleted", {"deviceId": dev_id})
            self._conn.commit()
            acc = dict(self._conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            return self.build_account_status(acc)

    def update_subscription(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            sub = self.get_subscription()
            defaults = self.get_defaults()
            if isinstance(body.get("plan"), str) and body["plan"] in SUBSCRIPTION_PRESETS:
                sub["plan"] = body["plan"]
                sub["planLabel"] = SUBSCRIPTION_PRESETS[body["plan"]]["label"]
            if "primaryGoogleEmail" in body:
                sub["primaryGoogleEmail"] = str(body.get("primaryGoogleEmail") or "").strip().lower()
            if "autoCalibrateOnExhausted" in body:
                sub["autoCalibrateOnExhausted"] = bool(body["autoCalibrateOnExhausted"])
            if isinstance(body.get("defaults"), dict):
                d = body["defaults"]
                if "defaultSharePct" in d:
                    defaults["defaultSharePct"] = max(1.0, min(100.0, float(d["defaultSharePct"])))
                if d.get("defaultEnforcementMode") in ENFORCEMENT_MODES:
                    defaults["defaultEnforcementMode"] = d["defaultEnforcementMode"]
                if d.get("offlineBehavior") in ("use_cache", "fail_closed", "fail_open"):
                    defaults["offlineBehavior"] = d["offlineBehavior"]
                self._set_setting("defaults", defaults)
            self._set_setting("subscription", sub)
            self._log_audit("admin", "subscription_updated", {"plan": sub["plan"]})
            self._conn.commit()
            return sub

    def update_cluster(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cl = self.get_cluster()
            if "backupServerUrl" in body:
                cl["backupServerUrl"] = str(body.get("backupServerUrl") or "").strip().rstrip("/")
            if "backupSyncSecret" in body and str(body.get("backupSyncSecret") or "").strip():
                cl["backupSyncSecret"] = str(body["backupSyncSecret"]).strip()
            if "redirectServerUrl" in body:
                cl["redirectServerUrl"] = str(body.get("redirectServerUrl") or "").strip().rstrip("/")
            if "pluginUpdate" in body and isinstance(body["pluginUpdate"], dict):
                cl["pluginUpdate"] = normalize_plugin_update(body["pluginUpdate"], cl.get("pluginUpdate"))
            self._set_setting("cluster", cl)
            self._log_audit("admin", "cluster_updated", {"backupServerUrl": cl["backupServerUrl"], "redirectServerUrl": cl["redirectServerUrl"]})
            self._conn.commit()
            return cl

    def calibrate_subscription(self, body: dict[str, Any]) -> dict[str, Any]:
        now_sec = time.time()
        with self._lock:
            if body.get("resetCalibration"):
                sub = self.get_subscription()
                fresh = default_subscription()
                fresh["plan"] = sub.get("plan", "ultra_5x")
                fresh["planLabel"] = sub.get("planLabel", "Google AI Ultra (5x)")
                self._conn.execute("DELETE FROM quota_ledger")
                self._set_setting("subscription", fresh)
                self._log_audit("admin", "calibrate_reset", {})
                self._conn.commit()
                return fresh

            adm_row = self._conn.execute("SELECT * FROM accounts WHERE is_admin = 1 LIMIT 1").fetchone()
            adm = dict(adm_row) if adm_row else {"id": "admin", "is_admin": 1}
            if isinstance(body.get("lsSnapshot"), dict):
                self.apply_google_sync(adm, "", body["lsSnapshot"], is_turn_sync=False, now_sec=now_sec)
                return self.get_subscription()

            bk = "claudeGpt" if body.get("bucket") == "claudeGpt" else "gemini"
            buckets: dict[str, Any] = {}
            for wk, rem_k, rst_s_k, rst_t_k in (
                ("5h", "remaining5hPct", "reset5hInSec", "reset5hText"),
                ("7d", "remaining7dPct", "reset7dInSec", "reset7dText"),
            ):
                if body.get(rem_k) is None or body.get(rem_k) == "":
                    continue
                rf = max(0.0, min(1.0, float(body[rem_k]) / 100.0))
                rst_sec = body.get(rst_s_k)
                if rst_sec is None and body.get(rst_t_k):
                    rst_sec = parse_duration_to_sec(str(body[rst_t_k]))
                rst_iso = utc_iso(now_sec + max(0, int(rst_sec))) if rst_sec is not None else ""
                buckets.setdefault(bk, {})[wk] = {"remainingFraction": rf, "resetTime": rst_iso}
            if buckets:
                self.apply_google_sync(adm, "", {"buckets": buckets}, is_turn_sync=False, now_sec=now_sec)
            return self.get_subscription()

    def export_state_bundle(self) -> dict[str, Any]:
        with self._lock:
            cl = self.get_cluster()
            accs = [dict(r) for r in self._conn.execute("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC").fetchall()]
            devs = [dict(r) for r in self._conn.execute("SELECT * FROM account_devices ORDER BY last_seen_at DESC").fetchall()]
            ledger = [dict(r) for r in self._conn.execute("SELECT * FROM quota_ledger").fetchall()]
            return {
                "version": APP_VERSION,
                "exportedAt": utc_iso(),
                "subscription": self.get_subscription(),
                "defaults": self.get_defaults(),
                "cluster": {
                    "backupServerUrl": cl.get("backupServerUrl", ""),
                    "redirectServerUrl": cl.get("redirectServerUrl", ""),
                },
                "accounts": [
                    {
                        "id": a["id"],
                        "login": str(a.get("login") or a["id"]).lower(),
                        "displayName": a["display_name"],
                        "email": a.get("email") or "",
                        "passwordSalt": a.get("password_salt") or "",
                        "passwordHash": a.get("password_hash") or "",
                        "tokenHash": a["token_hash"],
                        "tokenPreview": a.get("token_preview") or "",
                        "isAdmin": bool(a["is_admin"]),
                        "enabled": bool(a["enabled"]),
                        "gemini5hPct": float(a["gemini_5h_pct"]),
                        "gemini7dPct": float(a["gemini_7d_pct"]),
                        "claude5hPct": float(a["claude_5h_pct"]),
                        "claude7dPct": float(a["claude_7d_pct"]),
                        "enforcementMode": a.get("enforcement_mode") or "hard_block",
                        "warnPct1": float(a.get("warn_pct_1") or 80.0),
                        "warnPct2": float(a.get("warn_pct_2") or 95.0),
                        "blockHeavySubagents": bool(a.get("block_heavy_subagents", 1)),
                        "lastSeenAt": a.get("last_seen_at"),
                        "lastHostname": a.get("last_hostname"),
                        "lastModel": a.get("last_model"),
                        "createdAt": a.get("created_at") or utc_iso(),
                    }
                    for a in accs
                ],
                "devices": [
                    {
                        "deviceId": d["device_id"],
                        "accountId": d["account_id"],
                        "deviceName": d.get("device_name") or "",
                        "hostname": d.get("hostname") or "",
                        "platform": d.get("platform") or "",
                        "pluginVersion": d.get("plugin_version") or "",
                        "enabled": bool(d.get("enabled", 1)),
                        "usageJson": d.get("usage_json") or "{}",
                        "firstSeenAt": d.get("first_seen_at") or utc_iso(),
                        "lastSeenAt": d.get("last_seen_at") or utc_iso(),
                        "lastModel": d.get("last_model") or "",
                    }
                    for d in devs
                ],
                "quotaLedger": [
                    {
                        "accountId": lr["account_id"],
                        "bucket": lr["bucket"],
                        "windowKey": lr["window_key"],
                        "spentPlanPct": float(lr["spent_plan_pct"] or 0.0),
                        "cycleResetIso": lr.get("cycle_reset_iso") or "",
                        "updatedAt": lr.get("updated_at") or utc_iso(),
                    }
                    for lr in ledger
                ],
            }

    def import_state_bundle(self, bundle: dict[str, Any], apply_cluster: bool = False) -> int:
        with self._lock:
            now_iso = utc_iso()
            if isinstance(bundle.get("subscription"), dict):
                self._set_setting("subscription", bundle["subscription"])
            if isinstance(bundle.get("defaults"), dict):
                self._set_setting("defaults", bundle["defaults"])
            if apply_cluster and isinstance(bundle.get("cluster"), dict):
                cl = self.get_cluster()
                cl["backupServerUrl"] = str(bundle["cluster"].get("backupServerUrl") or cl.get("backupServerUrl") or "")
                cl["redirectServerUrl"] = str(bundle["cluster"].get("redirectServerUrl") or cl.get("redirectServerUrl") or "")
                self._set_setting("cluster", cl)

            incoming_accs = bundle.get("accounts") or []
            incoming_ids: set[str] = set()
            for a in incoming_accs:
                if not isinstance(a, dict) or not a.get("id") or not a.get("tokenHash"):
                    continue
                aid = str(a["id"])
                incoming_ids.add(aid)
                login = _normalize_login(a.get("login") or aid)
                self._conn.execute(
                    """
                    INSERT INTO accounts(
                        id, login, display_name, email, password_salt, password_hash,
                        token_hash, token_preview, is_admin, enabled,
                        gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                        enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents,
                        last_seen_at, last_hostname, last_model, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        login=excluded.login, display_name=excluded.display_name, email=excluded.email,
                        password_salt=excluded.password_salt, password_hash=excluded.password_hash,
                        token_hash=excluded.token_hash, token_preview=excluded.token_preview,
                        is_admin=excluded.is_admin, enabled=excluded.enabled,
                        gemini_5h_pct=excluded.gemini_5h_pct, gemini_7d_pct=excluded.gemini_7d_pct,
                        claude_5h_pct=excluded.claude_5h_pct, claude_7d_pct=excluded.claude_7d_pct,
                        enforcement_mode=excluded.enforcement_mode, warn_pct_1=excluded.warn_pct_1,
                        warn_pct_2=excluded.warn_pct_2, block_heavy_subagents=excluded.block_heavy_subagents,
                        last_seen_at=excluded.last_seen_at, last_hostname=excluded.last_hostname,
                        last_model=excluded.last_model
                    """,
                    (
                        aid,
                        login,
                        str(a.get("displayName") or aid),
                        str(a.get("email") or ""),
                        str(a.get("passwordSalt") or ""),
                        str(a.get("passwordHash") or ""),
                        str(a["tokenHash"]),
                        str(a.get("tokenPreview") or f"login:{login}"),
                        1 if a.get("isAdmin") else 0,
                        0 if a.get("enabled") is False else 1,
                        float(a.get("gemini5hPct", 50.0)),
                        float(a.get("gemini7dPct", 50.0)),
                        float(a.get("claude5hPct", 50.0)),
                        float(a.get("claude7dPct", 50.0)),
                        a.get("enforcementMode") if a.get("enforcementMode") in ENFORCEMENT_MODES else "hard_block",
                        float(a.get("warnPct1", 80.0)),
                        float(a.get("warnPct2", 95.0)),
                        0 if a.get("blockHeavySubagents") is False else 1,
                        a.get("lastSeenAt"),
                        a.get("lastHostname"),
                        a.get("lastModel"),
                        str(a.get("createdAt") or now_iso),
                    ),
                )

            if isinstance(bundle.get("devices"), list):
                self._conn.execute("DELETE FROM account_devices")
                for d in bundle["devices"]:
                    if not isinstance(d, dict) or not d.get("deviceId") or str(d.get("accountId")) not in incoming_ids:
                        continue
                    uj = d.get("usageJson")
                    uj_str = uj if isinstance(uj, str) else json.dumps(uj or {}, ensure_ascii=False)
                    self._conn.execute(
                        """
                        INSERT INTO account_devices(
                            device_id, account_id, device_name, hostname, platform, plugin_version,
                            enabled, usage_json, first_seen_at, last_seen_at, last_model
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(d["deviceId"]),
                            str(d["accountId"]),
                            str(d.get("deviceName") or ""),
                            str(d.get("hostname") or ""),
                            str(d.get("platform") or ""),
                            str(d.get("pluginVersion") or ""),
                            0 if d.get("enabled") is False else 1,
                            uj_str,
                            str(d.get("firstSeenAt") or now_iso),
                            str(d.get("lastSeenAt") or now_iso),
                            str(d.get("lastModel") or ""),
                        ),
                    )

            if isinstance(bundle.get("quotaLedger"), list):
                self._conn.execute("DELETE FROM quota_ledger")
                for lr in bundle["quotaLedger"]:
                    if not isinstance(lr, dict) or str(lr.get("accountId")) not in incoming_ids:
                        continue
                    self._conn.execute(
                        """
                        INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(lr["accountId"]),
                            "claudeGpt" if lr.get("bucket") == "claudeGpt" else "gemini",
                            "7d" if lr.get("windowKey") == "7d" else "5h",
                            float(lr.get("spentPlanPct") or 0.0),
                            str(lr.get("cycleResetIso") or ""),
                            str(lr.get("updatedAt") or now_iso),
                        ),
                    )

            self._log_audit("admin", "state_bundle_imported", {"accounts": len(incoming_ids)})
            self._conn.commit()
            return len(incoming_ids)

    def mirror_to_backup(self, force: bool = False) -> dict[str, Any]:
        cl = self.get_cluster()
        backup_url = str(cl.get("backupServerUrl") or "").strip().rstrip("/")
        secret = str(cl.get("backupSyncSecret") or os.environ.get("QUOTA_ADMIN_TOKEN") or "").strip()
        if not backup_url or not secret:
            return {"ok": False, "skipped": True}
        now_sec = time.time()
        if not force and (now_sec - float(cl.get("lastMirrorTs") or 0.0)) < MIRROR_MIN_INTERVAL_SEC:
            return {"ok": False, "throttled": True}
        with self._lock:
            cl["lastMirrorTs"] = now_sec
            self._set_setting("cluster", cl)
            self._conn.commit()
        bundle = self.export_state_bundle()
        data = json.dumps(bundle, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{backup_url}/api/v1/admin/state-bundle",
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Cluster-Secret": secret,
                "X-Mirror-Source": "primary",
                "User-Agent": f"FamilyQuotaGuard/{APP_VERSION}",
            },
            method="POST",
        )
        ok = False
        status = ""
        try:
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                ok = 200 <= resp.status < 300
                status = "ok" if ok else f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            status = f"HTTP {exc.code}"
        except Exception as exc:
            status = str(exc)[:120]
        with self._lock:
            cl2 = self.get_cluster()
            cl2["lastMirrorAt"] = utc_iso(now_sec)
            cl2["lastMirrorStatus"] = status
            self._set_setting("cluster", cl2)
            self._conn.commit()
        return {"ok": ok, "status": status}

    def schedule_mirror(self) -> None:
        cl = self.get_cluster()
        if not cl.get("backupServerUrl") or not (cl.get("backupSyncSecret") or os.environ.get("QUOTA_ADMIN_TOKEN")):
            return
        if (time.time() - float(cl.get("lastMirrorTs") or 0.0)) < MIRROR_MIN_INTERVAL_SEC:
            return
        t = threading.Thread(target=self.mirror_to_backup, kwargs={"force": False}, daemon=True)
        t.start()
