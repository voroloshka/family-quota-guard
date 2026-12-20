PRAGMA foreign_keys = ON;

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

CREATE INDEX IF NOT EXISTS idx_devices_account ON account_devices(account_id, last_seen_at DESC);

ALTER TABLE accounts ADD COLUMN reset_gemini_ts REAL NOT NULL DEFAULT 0.0;
ALTER TABLE accounts ADD COLUMN reset_claude_ts REAL NOT NULL DEFAULT 0.0;

ALTER TABLE usage_events ADD COLUMN device_id TEXT NOT NULL DEFAULT '';
ALTER TABLE usage_events ADD COLUMN hostname TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_usage_acc_dev_bucket_ts ON usage_events(account_id, device_id, bucket, ts);
