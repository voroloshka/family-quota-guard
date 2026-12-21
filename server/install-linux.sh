#!/usr/bin/env bash
# Family Quota Guard v4.0.0 — 1-command Dedicated Linux VM / ARM64 systemd installer
# Supports clean setup AND instant migration ("jump") from Cloudflare Workers or another server.
#
# Examples:
#   # Clean install:
#   sudo bash server/install-linux.sh --port 8787 --admin-login admin --admin-password "StrongPassword"
#
#   # 1-command jump from Cloudflare Worker (imports accounts, passwords, devices, quotas, ledger):
#   sudo bash server/install-linux.sh --port 8787 \
#     --import-from "https://family-quota-guard.b14meequotares.workers.dev" \
#     --source-login admin --source-password "YourAdminPassword" \
#     --public-url "https://quota.example.com" --set-redirect

set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "[!] Run with sudo: sudo bash $0 [options]"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
INSTALL_DIR="${INSTALL_DIR:-/opt/family-quota-guard}"
DATA_DIR="${DATA_DIR:-/var/lib/family-quota-guard}"
PORT="${PORT:-8787}"
HOST="${HOST:-0.0.0.0}"
ADMIN_LOGIN="${QUOTA_ADMIN_LOGIN:-admin}"
ADMIN_PASSWORD="${QUOTA_ADMIN_PASSWORD:-}"
QUOTA_ADMIN_TOKEN="${QUOTA_ADMIN_TOKEN:-}"
IMPORT_FROM=""
SOURCE_LOGIN=""
SOURCE_PASSWORD=""
SOURCE_ADMIN_TOKEN=""
PUBLIC_URL=""
SET_REDIRECT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --admin-login) ADMIN_LOGIN="$2"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="$2"; shift 2 ;;
    --admin-token) QUOTA_ADMIN_TOKEN="$2"; shift 2 ;;
    --import-from) IMPORT_FROM="$2"; shift 2 ;;
    --source-login) SOURCE_LOGIN="$2"; shift 2 ;;
    --source-password) SOURCE_PASSWORD="$2"; shift 2 ;;
    --source-admin-token) SOURCE_ADMIN_TOKEN="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    --set-redirect) SET_REDIRECT=1; shift ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *) echo "[!] Unknown option: $1"; exit 1 ;;
  esac
done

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
QUOTA_ADMIN_LOGIN=${ADMIN_LOGIN}
QUOTA_ADMIN_TOKEN=${QUOTA_ADMIN_TOKEN}
EOF
chmod 600 "${ENV_FILE}"

echo "[*] Initializing SQLite DB in ${DATA_DIR}..."
python3 - "${INSTALL_DIR}" "${DATA_DIR}" "${ADMIN_LOGIN}" "${ADMIN_PASSWORD}" "${IMPORT_FROM}" "${SOURCE_LOGIN}" "${SOURCE_PASSWORD}" "${SOURCE_ADMIN_TOKEN}" "${PUBLIC_URL}" "${SET_REDIRECT}" <<'PY'
import json, sys, urllib.error, urllib.request
from pathlib import Path

(
    install_dir,
    data_dir,
    admin_login,
    admin_password,
    import_from,
    source_login,
    source_password,
    source_admin_token,
    public_url,
    set_redirect_flag,
) = sys.argv[1:11]

sys.path.insert(0, install_dir)
from server.db import QuotaDatabase

db = QuotaDatabase(Path(data_dir))
set_redirect = set_redirect_flag == "1"

if import_from:
    src = import_from.rstrip("/")
    headers = {"User-Agent": "FamilyQuotaGuard/4.0", "Content-Type": "application/json"}
    adm_tok = source_admin_token.strip()
    if not adm_tok and source_login and source_password:
        req = urllib.request.Request(
            f"{src}/api/v1/auth/login",
            data=json.dumps({"login": source_login, "password": source_password}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            login_data = json.loads(resp.read().decode("utf-8"))
        if not login_data.get("isAdmin"):
            raise SystemExit("[!] source login is not an administrator account")
        adm_tok = str(login_data.get("sessionToken") or login_data.get("adminToken") or login_data.get("accountToken") or "")
    if not adm_tok:
        raise SystemExit("[!] Provide --source-admin-token OR --source-login + --source-password for --import-from")

    b_headers = {"User-Agent": "FamilyQuotaGuard/4.0", "X-Admin-Token": adm_tok}
    req = urllib.request.Request(f"{src}/api/v1/admin/state-bundle", headers=b_headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp_data = json.loads(resp.read().decode("utf-8"))
    bundle = resp_data["bundle"] if isinstance(resp_data.get("bundle"), dict) else resp_data
    imported = db.import_state_bundle(bundle, apply_cluster=False)
    print(f"[*] Imported state-bundle from {src} ({imported} account(s)).")

    if set_redirect and public_url:
        p_req = urllib.request.Request(
            f"{src}/api/v1/admin/cluster",
            data=json.dumps({"redirectServerUrl": public_url.rstrip("/")}).encode("utf-8"),
            headers={**headers, "X-Admin-Token": adm_tok},
            method="PATCH",
        )
        with urllib.request.urlopen(p_req, timeout=20) as resp:
            resp.read()
        print(f"[*] Set redirectServerUrl on {src} -> {public_url.rstrip('/')}")
elif admin_password:
    res = db.bootstrap_admin({"login": admin_login or "admin", "password": admin_password, "displayName": "Администратор"})
    print(f"[*] Admin account ready: login={res.get('login')}")
else:
    print("[*] No password/import supplied; complete first-time setup in Web UI after start.")

print("SQLite DB ready:", Path(data_dir) / "quota_guard.db")
PY

SERVICE_FILE="/etc/systemd/system/family-quota-guard.service"
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=Family Quota Guard Server v4.0.0 (SQLite)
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
echo " Family Quota Guard v4.0.0 is running on :${PORT}"
echo " Health: http://127.0.0.1:${PORT}/api/v1/health"
echo " Web UI: http://<YOUR_VM_IP>:${PORT}/"
echo "=========================================="
