#!/usr/bin/env bash
# Family Quota Guard v4.0.0 — Cloudflare Workers + D1 deploy helper (Linux/macOS)
# Usage:
#   bash cloudflare/deploy-cloudflare.sh [--admin-login admin] [--admin-password secret] [--backup-url https://...] [--config wrangler.toml] [--db-name family-quota-guard-db] [--deploy-backup] [--skip-login]

set -euo pipefail

ADMIN_LOGIN="admin"
ADMIN_PASSWORD=""
BACKUP_URL=""
CONFIG_PATH=""
DB_NAME="family-quota-guard-db"
DEPLOY_BACKUP=0
SKIP_LOGIN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --admin-login) ADMIN_LOGIN="$2"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="$2"; shift 2 ;;
    --backup-url) BACKUP_URL="$2"; shift 2 ;;
    --config) CONFIG_PATH="$2"; shift 2 ;;
    --db-name) DB_NAME="$2"; shift 2 ;;
    --deploy-backup) DEPLOY_BACKUP=1; shift ;;
    --skip-login) SKIP_LOGIN=1; shift ;;
    -h|--help)
      echo "Usage: $0 [--admin-login admin] [--admin-password PASS] [--backup-url URL] [--config FILE] [--db-name NAME] [--deploy-backup] [--skip-login]"
      exit 0
      ;;
    *) echo "Unknown flag: $1"; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export WRANGLER_HIDE_BANNER=true
CREDS_FILE="${SCRIPT_DIR}/cloudflare-credentials.json"
WRANGLER_ARGS=()
if [[ -n "${CONFIG_PATH}" ]]; then
  WRANGLER_ARGS=(-c "${CONFIG_PATH}")
fi

cd "${SCRIPT_DIR}"

if [[ ! -d node_modules ]]; then
  echo "[1/7] Installing Wrangler dependencies..."
  npm install
fi

echo "[2/7] Syncing Web Admin UI..."
node scripts/sync_web_admin.mjs

if [[ "${SKIP_LOGIN}" -eq 0 ]]; then
  echo "[3/7] Checking Cloudflare authentication..."
  if ! npx wrangler whoami >/dev/null 2>&1; then
    npx wrangler login
  fi
fi

echo "[4/7] Applying schema.sql to remote D1 (${DB_NAME})..."
npx wrangler d1 execute "${DB_NAME}" "${WRANGLER_ARGS[@]}" --remote --file=schema.sql --yes

echo "[5/7] Configuring QUOTA_ADMIN_TOKEN cluster secret..."
ADMIN_TOKEN=""
if [[ -f "${CREDS_FILE}" ]]; then
  ADMIN_TOKEN="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("adminToken",""))' "${CREDS_FILE}" 2>/dev/null || true)"
fi
if [[ -z "${ADMIN_TOKEN}" ]]; then
  ADMIN_TOKEN="fqg_adm_$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
fi
printf "%s" "${ADMIN_TOKEN}" | npx wrangler secret put QUOTA_ADMIN_TOKEN "${WRANGLER_ARGS[@]}"

echo "[6/7] Deploying Worker v4.0.0..."
DEPLOY_OUT="$(npx wrangler deploy "${WRANGLER_ARGS[@]}" 2>&1)"
echo "${DEPLOY_OUT}"
WORKER_URL="$(echo "${DEPLOY_OUT}" | grep -Eo 'https://[a-zA-Z0-9._-]+\.workers\.dev' | head -n1 || true)"
if [[ -z "${WORKER_URL}" ]]; then
  echo "[!] Could not extract *.workers.dev URL from wrangler output."
  exit 1
fi
WORKER_URL="${WORKER_URL%/}"

if [[ -z "${ADMIN_PASSWORD}" && "${DEPLOY_BACKUP}" -eq 0 ]]; then
  NEEDS_SETUP="$(curl -fsSL "${WORKER_URL}/api/v1/auth/status" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin).get("needsAdminSetup") else "0")' 2>/dev/null || echo "0")"
  if [[ "${NEEDS_SETUP}" == "1" ]]; then
    read -r -s -p "Set admin password for '${ADMIN_LOGIN}' (min 6 chars): " ADMIN_PASSWORD
    echo ""
  fi
fi

echo "[7/7] Bootstrapping admin account at ${WORKER_URL}..."
BOOT_PAYLOAD="$(python3 -c 'import json,sys; d={"login":sys.argv[1],"displayName":"Администратор"}; sys.argv[2] and d.update({"password":sys.argv[2]}); print(json.dumps(d))' "${ADMIN_LOGIN}" "${ADMIN_PASSWORD}")"
curl -fsSL -X POST "${WORKER_URL}/api/v1/admin/bootstrap" \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: ${ADMIN_TOKEN}" \
  -d "${BOOT_PAYLOAD}" >/dev/null

if [[ "${DEPLOY_BACKUP}" -eq 0 && -n "${BACKUP_URL}" ]]; then
  BACKUP_URL="${BACKUP_URL%/}"
  CLUSTER_PAYLOAD="$(python3 -c 'import json,sys; print(json.dumps({"backupServerUrl":sys.argv[1],"backupSyncSecret":sys.argv[2]}))' "${BACKUP_URL}" "${ADMIN_TOKEN}")"
  curl -fsSL -X PATCH "${WORKER_URL}/api/v1/admin/cluster" \
    -H "Content-Type: application/json" \
    -H "X-Admin-Token: ${ADMIN_TOKEN}" \
    -d "${CLUSTER_PAYLOAD}" >/dev/null || true
fi

if [[ "${DEPLOY_BACKUP}" -eq 0 ]]; then
  python3 - "${CREDS_FILE}" "${WORKER_URL}" "${BACKUP_URL}" "${ADMIN_LOGIN}" "${ADMIN_TOKEN}" <<'PY'
import json, sys, time
path, worker_url, backup_url, login, adm_tok = sys.argv[1:6]
obj = {
    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "workerUrl": worker_url,
    "backupServerUrl": backup_url,
    "adminLogin": login,
    "adminToken": adm_tok,
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(obj, f, indent=2, ensure_ascii=False)
PY
  chmod 600 "${CREDS_FILE}"
fi

echo ""
echo "=========================================================="
echo "Family Quota Guard v4.0.0 deployed!"
echo "Web Admin UI : ${WORKER_URL}/"
echo "Admin Login  : ${ADMIN_LOGIN}"
echo "=========================================================="
