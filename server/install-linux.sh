#!/usr/bin/env bash
# Family Quota Guard — 1-command Linux / ASUS Tinker Board 2 (ARM64) systemd installer
# Usage:
#   sudo PORT=8787 \
#     QUOTA_ADMIN_TOKEN="fqg_adm_..." \
#     ADMIN_ACCOUNT_TOKEN="fqg_usr_..." \
#     DELLSIN_ACCOUNT_TOKEN="fqg_usr_..." \
#     bash server/install-linux.sh

set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "[!] Run with sudo: sudo bash $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
INSTALL_DIR="${INSTALL_DIR:-/opt/family-quota-guard}"
DATA_DIR="${DATA_DIR:-/var/lib/family-quota-guard}"
PORT="${PORT:-8787}"
HOST="${HOST:-0.0.0.0}"
QUOTA_ADMIN_TOKEN="${QUOTA_ADMIN_TOKEN:-}"
ADMIN_ACCOUNT_TOKEN="${ADMIN_ACCOUNT_TOKEN:-}"
DELLSIN_ACCOUNT_TOKEN="${DELLSIN_ACCOUNT_TOKEN:-}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[*] Installing python3..."
  apt-get update -y && apt-get install -y python3
fi

echo "[*] Copying server files to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${DATA_DIR}"
cp -rf "${REPO_ROOT}/server" "${INSTALL_DIR}/"
cp -rf "${REPO_ROOT}/shared" "${INSTALL_DIR}/"

ENV_FILE="/etc/family-quota-guard.env"
cat > "${ENV_FILE}" <<EOF
QUOTA_HOST=${HOST}
QUOTA_PORT=${PORT}
QUOTA_DATA_DIR=${DATA_DIR}
QUOTA_ADMIN_TOKEN=${QUOTA_ADMIN_TOKEN}
EOF
chmod 600 "${ENV_FILE}"

# Pre-seed SQLite DB and align tokens if provided
echo "[*] Initializing SQLite DB in ${DATA_DIR}..."
python3 - "${INSTALL_DIR}" "${DATA_DIR}" "${ADMIN_ACCOUNT_TOKEN}" "${DELLSIN_ACCOUNT_TOKEN}" <<'PY'
import hashlib, sys, time
from pathlib import Path

install_dir, data_dir, admin_tok, dellsin_tok = sys.argv[1:5]
sys.path.insert(0, install_dir)
from server.db import QuotaDatabase

db = QuotaDatabase(Path(data_dir))
now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

with db._lock:
    if admin_tok:
        db._conn.execute(
            "UPDATE accounts SET token_hash = ?, token_preview = ?, enforcement_mode = 'warn_only', "
            "gemini_5h_pct = 50.0, gemini_7d_pct = 50.0, claude_5h_pct = 50.0, claude_7d_pct = 50.0, "
            "block_heavy_subagents = 0 WHERE id = 'admin'",
            (sha256_hex(admin_tok), admin_tok[:12] + "..."),
        )
    if dellsin_tok:
        existing = db._conn.execute("SELECT id FROM accounts WHERE id = 'dellsin'").fetchone()
        if existing:
            db._conn.execute(
                "UPDATE accounts SET token_hash = ?, token_preview = ?, enabled = 1, enforcement_mode = 'warn_only', "
                "gemini_5h_pct = 50.0, gemini_7d_pct = 50.0, claude_5h_pct = 50.0, claude_7d_pct = 50.0, "
                "block_heavy_subagents = 0 WHERE id = 'dellsin'",
                (sha256_hex(dellsin_tok), dellsin_tok[:12] + "..."),
            )
        else:
            db._conn.execute(
                """INSERT INTO accounts (
                     id, display_name, email, token_hash, token_preview,
                     is_admin, enabled, gemini_5h_pct, gemini_7d_pct,
                     claude_5h_pct, claude_7d_pct, enforcement_mode,
                     warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                   ) VALUES ('dellsin', 'DELLSIN', '', ?, ?, 0, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)""",
                (sha256_hex(dellsin_tok), dellsin_tok[:12] + "...", now_iso),
            )
    db._conn.commit()
print("SQLite DB ready:", Path(data_dir) / "quota_guard.db")
PY

SERVICE_FILE="/etc/systemd/system/family-quota-guard.service"
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=Family Quota Guard Server (SQLite)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 -u ${INSTALL_DIR}/server/server.py --host \${QUOTA_HOST} --port \${QUOTA_PORT} --data-dir \${QUOTA_DATA_DIR}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now family-quota-guard.service
sleep 1
systemctl --no-pager --full status family-quota-guard.service || true

echo ""
echo "=========================================="
echo " Family Quota Guard is running on :${PORT}"
echo " Health: http://127.0.0.1:${PORT}/api/v1/health"
echo " Web UI: http://<YOUR_IP>:${PORT}/"
echo "=========================================="
