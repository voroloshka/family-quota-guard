PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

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

CREATE INDEX IF NOT EXISTS idx_devices_account ON account_devices(account_id, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS quota_ledger (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    bucket TEXT NOT NULL,
    window_key TEXT NOT NULL,
    spent_plan_pct REAL NOT NULL DEFAULT 0.0,
    cycle_reset_iso TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, bucket, window_key)
);

-- Legacy table kept only so older migrations succeed; v4.0 never scans it.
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

CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    account_id TEXT,
    event_type TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(id DESC);
