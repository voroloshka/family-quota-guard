/**
 * Family Quota Guard v4.0 — Cloudflare Workers + D1 Backend
 *
 * Key architecture:
 * - Zero D1 reads on /healthz, /api/v1/health, and warm cache hits (60s isolate cache).
 * - Compact quota_ledger (max 4 rows per user) instead of scanning raw usage_events.
 * - Login + Password (PBKDF2-HMAC-SHA256 100k iters + deterministic multi-device HMAC token).
 * - 100% direct Google quota % from Antigravity Language Server.
 * - Primary + 1 Backup server mirroring + 1-click Dedicated VM state-bundle & redirectServerUrl.
 */

import {
  BUCKETS,
  ENFORCEMENT_MODES,
  SUBSCRIPTION_PRESETS,
  WINDOWS,
  cleanResetIso,
  computeGoogleSyncDeltas,
  evaluatePolicy,
  isCycleExpired,
  parseDurationToSec,
  parseIsoTs,
  parseUsageText,
  utcIso,
} from "./quota_core.js";
import { WEB_ADMIN_HTML } from "./web_admin_html.js";

const APP_VERSION = "4.1.0";
const STATE_CACHE_TTL_SEC = 60.0;
const MIRROR_MIN_INTERVAL_SEC = 60.0;
const ALLOWED_PLUGIN_UPDATE_PREFIX = "https://github.com/voroloshka/family-quota-guard/releases/";
const SHA256_HEX_RE = /^[0-9a-f]{64}$/;

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Account-Token, X-Admin-Token, X-Cluster-Secret",
  "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
};

const enc = new TextEncoder();

function toHex(buf) {
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function randomHex(byteLen = 16) {
  const bytes = new Uint8Array(byteLen);
  crypto.getRandomValues(bytes);
  return toHex(bytes);
}

async function sha256Hex(str) {
  const digest = await crypto.subtle.digest("SHA-256", enc.encode(String(str || "")));
  return toHex(digest);
}

async function hmacSha256Hex(keyStr, msgStr) {
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(String(keyStr)),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(String(msgStr)));
  return toHex(sig);
}

function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length || a.length === 0) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function hashSecret(secret, saltHex = null) {
  const salt = saltHex || randomHex(16);
  const keyMaterial = await crypto.subtle.importKey(
    "raw",
    enc.encode(String(secret)),
    { name: "PBKDF2" },
    false,
    ["deriveBits"]
  );
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt: enc.encode(salt), iterations: 100000, hash: "SHA-256" },
    keyMaterial,
    256
  );
  return [salt, toHex(bits)];
}

async function verifySecret(secret, salt, expectedHash) {
  if (!secret || !salt || !expectedHash) return false;
  const [, digest] = await hashSecret(secret, salt);
  return timingSafeEqualStr(digest, expectedHash);
}

async function deriveSessionToken(accountId, passwordSalt, passwordHash) {
  const mac = await hmacSha256Hex(passwordHash, `${accountId}:${passwordSalt}`);
  return "fqg_ses_" + mac.slice(0, 40);
}

function slugifyId(name) {
  let s = String(name || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (!s) s = "member";
  return s.slice(0, 24);
}

function normalizeLogin(raw) {
  return String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._@-]+/g, "")
    .slice(0, 48);
}

function r1(v) {
  return Math.round(Number(v || 0) * 10) / 10;
}

function r4(v) {
  return Math.round(Number(v || 0) * 10000) / 10000;
}

function jsonResponse(status, payload) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...CORS_HEADERS,
    },
  });
}

function htmlResponse(status, html) {
  return new Response(html, {
    status,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

async function readJsonBody(request) {
  const text = await request.text();
  if (!text || !text.trim()) return {};
  const data = JSON.parse(text);
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error("JSON body must be an object");
  }
  return data;
}

function extractBearer(request, headerName) {
  const direct = String(request.headers.get(headerName) || "").trim();
  if (direct) return direct;
  const auth = String(request.headers.get("Authorization") || "").trim();
  if (auth.toLowerCase().startsWith("bearer ")) {
    return auth.slice(7).trim();
  }
  return "";
}

function defaultSubscription() {
  return {
    plan: "ultra_5x",
    planLabel: SUBSCRIPTION_PRESETS.ultra_5x.label,
    calibrated: false,
    autoCalibrateOnExhausted: true,
    lastLsSyncAt: null,
    primaryGoogleEmail: "",
    lastExhaustedAlert: null,
    gemini: {
      live5hRemainingPct: null,
      live5hResetIso: null,
      live5hUpdatedAt: null,
      initialBaseline5hPct: 0.0,
      live7dRemainingPct: null,
      live7dResetIso: null,
      live7dUpdatedAt: null,
      initialBaseline7dPct: 0.0,
    },
    claudeGpt: {
      live5hRemainingPct: null,
      live5hResetIso: null,
      live5hUpdatedAt: null,
      initialBaseline5hPct: 0.0,
      live7dRemainingPct: null,
      live7dResetIso: null,
      live7dUpdatedAt: null,
      initialBaseline7dPct: 0.0,
    },
  };
}

function defaultDefaults() {
  return {
    defaultSharePct: 50.0,
    defaultEnforcementMode: "hard_block",
    warnPct1: 80.0,
    warnPct2: 95.0,
    blockHeavySubagents: true,
    offlineBehavior: "use_cache",
  };
}

function defaultPluginUpdate() {
  return {
    enabled: false,
    latestVersion: "",
    downloadUrl: "",
    sha256: "",
    notes: "",
    updatedAt: null,
  };
}

function normalizePluginUpdate(raw, prev = null) {
  const cur = { ...defaultPluginUpdate(), ...(prev && typeof prev === "object" ? prev : {}) };
  if ("enabled" in raw) cur.enabled = Boolean(raw.enabled);
  if ("latestVersion" in raw) cur.latestVersion = String(raw.latestVersion || "").trim().replace(/^v/i, "");
  if ("downloadUrl" in raw) {
    const url = String(raw.downloadUrl || "").trim();
    if (url && !url.startsWith(ALLOWED_PLUGIN_UPDATE_PREFIX)) {
      throw new Error("downloadUrl must start with https://github.com/voroloshka/family-quota-guard/releases/");
    }
    cur.downloadUrl = url;
  }
  if ("sha256" in raw) {
    const sha = String(raw.sha256 || "").trim().toLowerCase();
    if (sha && !SHA256_HEX_RE.test(sha)) {
      throw new Error("sha256 must be 64 lowercase hex characters");
    }
    cur.sha256 = sha;
  }
  if ("notes" in raw) cur.notes = String(raw.notes || "").trim().slice(0, 500);
  cur.updatedAt = utcIso();
  return cur;
}

function defaultCluster() {
  return {
    backupServerUrl: "",
    backupSyncSecret: "",
    redirectServerUrl: "",
    lastMirrorAt: null,
    lastMirrorTs: 0,
    lastMirrorStatus: "",
    pluginUpdate: defaultPluginUpdate(),
  };
}

function ledgerKey(accountId, bucket, winKey) {
  return `${accountId}|${bucket}|${winKey}`;
}

function parseJsonSafe(raw, fallback) {
  if (!raw) return fallback;
  try {
    const v = JSON.parse(raw);
    return v && typeof v === "object" ? v : fallback;
  } catch {
    return fallback;
  }
}

// ---------------------------------------------------------------------------
// Isolate-level schema guard + 60s single-batch state cache
// ---------------------------------------------------------------------------

let _schemaReady = false;
let _memState = null;

function invalidateStateCache() {
  _memState = null;
}

async function ensureSchema(db) {
  if (_schemaReady) return;
  try {
    const accInfo = await db.prepare("PRAGMA table_info(accounts)").all();
    const accCols = new Set((accInfo.results || []).map((r) => String(r.name)));
    if (accCols.size > 0) {
      if (!accCols.has("login")) {
        await db.prepare("ALTER TABLE accounts ADD COLUMN login TEXT NOT NULL DEFAULT ''").run();
      }
      if (!accCols.has("password_salt")) {
        await db.prepare("ALTER TABLE accounts ADD COLUMN password_salt TEXT NOT NULL DEFAULT ''").run();
      }
      if (!accCols.has("password_hash")) {
        await db.prepare("ALTER TABLE accounts ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''").run();
      }
      await db.prepare("UPDATE accounts SET login = LOWER(id) WHERE login = '' OR login IS NULL").run();
      await db.prepare("CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_login ON accounts(login) WHERE login != ''").run();
    }

    const devInfo = await db.prepare("PRAGMA table_info(account_devices)").all();
    const devCols = new Set((devInfo.results || []).map((r) => String(r.name)));
    if (devCols.size > 0 && !devCols.has("usage_json")) {
      await db.prepare("ALTER TABLE account_devices ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'").run();
    }

    await db
      .prepare(
        `CREATE TABLE IF NOT EXISTS quota_ledger (
           account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
           bucket TEXT NOT NULL,
           window_key TEXT NOT NULL,
           spent_plan_pct REAL NOT NULL DEFAULT 0.0,
           cycle_reset_iso TEXT NOT NULL DEFAULT '',
           updated_at TEXT NOT NULL,
           PRIMARY KEY (account_id, bucket, window_key)
         )`
      )
      .run();
    await db.prepare("CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts)").run();
  } catch {
    // Non-fatal on fresh schema or concurrent isolate migration
  }
  _schemaReady = true;
}

async function loadState(db, force = false) {
  const nowSec = Date.now() / 1000.0;
  if (!force && _memState && nowSec - _memState.fetchedAt < STATE_CACHE_TTL_SEC) {
    return _memState;
  }
  await ensureSchema(db);
  const results = await db.batch([
    db.prepare("SELECT key, value_json FROM settings"),
    db.prepare("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC"),
    db.prepare("SELECT * FROM account_devices ORDER BY last_seen_at DESC"),
    db.prepare("SELECT * FROM quota_ledger"),
  ]);

  const settingsMap = {};
  for (const row of results[0].results || []) {
    settingsMap[row.key] = parseJsonSafe(row.value_json, {});
  }
  const sub = { ...defaultSubscription(), ...(settingsMap.subscription || {}) };
  sub.gemini = { ...defaultSubscription().gemini, ...(sub.gemini || {}) };
  sub.claudeGpt = { ...defaultSubscription().claudeGpt, ...(sub.claudeGpt || {}) };
  const defaults = { ...defaultDefaults(), ...(settingsMap.defaults || {}) };
  const cluster = { ...defaultCluster(), ...(settingsMap.cluster || {}) };
  const auth = settingsMap.auth || {};

  const accounts = (results[1].results || []).map((r) => ({ ...r }));
  const devices = (results[2].results || []).map((r) => ({ ...r }));
  const ledger = new Map();
  for (const lr of results[3].results || []) {
    ledger.set(ledgerKey(lr.account_id, lr.bucket, lr.window_key), {
      account_id: String(lr.account_id),
      bucket: String(lr.bucket),
      window_key: String(lr.window_key),
      spent_plan_pct: Number(lr.spent_plan_pct || 0.0),
      cycle_reset_iso: String(lr.cycle_reset_iso || ""),
      updated_at: String(lr.updated_at || ""),
    });
  }

  _memState = { fetchedAt: nowSec, sub, defaults, cluster, auth, accounts, devices, ledger };
  return _memState;
}

async function setSetting(db, key, value) {
  await db
    .prepare(
      `INSERT INTO settings(key, value_json, updated_at)
       VALUES (?, ?, ?)
       ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
    )
    .bind(key, JSON.stringify(value), utcIso())
    .run();
}

async function logAudit(db, accountId, eventType, details) {
  try {
    await db
      .prepare("INSERT INTO audit_log(ts, account_id, event_type, details_json) VALUES (?, ?, ?, ?)")
      .bind(utcIso(), accountId, eventType, JSON.stringify(details || {}))
      .run();
  } catch {
    // Non-fatal
  }
}

// ---------------------------------------------------------------------------
// Auth helpers
// ---------------------------------------------------------------------------

async function verifyAdminCred(env, state, cred) {
  const token = String(cred || "").trim();
  if (!token) return false;

  const envToken = String(env.QUOTA_ADMIN_TOKEN || "").trim();
  if (envToken) {
    const [h1, h2] = await Promise.all([sha256Hex(token), sha256Hex(envToken)]);
    if (timingSafeEqualStr(h1, h2)) return true;
  }

  const th = await sha256Hex(token);
  for (const acc of state.accounts) {
    if (acc.is_admin && acc.enabled && acc.token_hash && timingSafeEqualStr(th, acc.token_hash)) {
      return true;
    }
  }

  const auth = state.auth || {};
  if (auth.adminTokenSalt && auth.adminTokenHash) {
    if (await verifySecret(token, auth.adminTokenSalt, auth.adminTokenHash)) return true;
  }
  return false;
}

async function verifyClusterSecret(env, state, request) {
  const sec = String(request.headers.get("X-Cluster-Secret") || "").trim();
  if (!sec) return false;
  const candidates = [
    String(env.QUOTA_ADMIN_TOKEN || "").trim(),
    String(state.cluster?.backupSyncSecret || "").trim(),
  ].filter(Boolean);
  for (const cand of candidates) {
    const [h1, h2] = await Promise.all([sha256Hex(sec), sha256Hex(cand)]);
    if (timingSafeEqualStr(h1, h2)) return true;
  }
  return false;
}

async function authenticateAccountFromState(state, token) {
  const clean = String(token || "").trim();
  if (!clean) return null;
  const th = await sha256Hex(clean);
  return state.accounts.find((a) => a.token_hash && timingSafeEqualStr(th, a.token_hash)) || null;
}

function needsAdminSetup(state) {
  return !state.accounts.some((a) => Boolean(a.is_admin) && Boolean(a.password_hash));
}

// ---------------------------------------------------------------------------
// Direct-Google quota status formatting (0 DB reads!)
// ---------------------------------------------------------------------------

function computeWindowView(state, bucket, winKey, accountRow, nowSec) {
  const bSub = state.sub[bucket] || {};
  const is5h = winKey === "5h";
  const liveRemRaw = is5h ? bSub.live5hRemainingPct : bSub.live7dRemainingPct;
  const liveRstIso = cleanResetIso(is5h ? bSub.live5hResetIso : bSub.live7dResetIso);
  const liveUpdIso = is5h ? bSub.live5hUpdatedAt : bSub.live7dUpdatedAt;
  const expired = isCycleExpired(liveRstIso, nowSec);
  const hasLive = liveRemRaw !== undefined && liveRemRaw !== null;

  let sharePct = 100.0;
  if (accountRow) {
    if (bucket === "gemini") sharePct = Number(is5h ? accountRow.gemini_5h_pct : accountRow.gemini_7d_pct);
    else sharePct = Number(is5h ? accountRow.claude_5h_pct : accountRow.claude_7d_pct);
  }
  const effShare = Math.max(0.1, sharePct);

  if (expired) {
    return {
      familyUsedUnits: 0.0,
      familyLimitUnits: 100.0,
      familyPct: 0.0,
      familyRemainingPct: 100.0,
      quotaSource: "google_ls",
      liveUpdatedAt: liveUpdIso || null,
      usedUnits: 0.0,
      personalLimitUnits: r1(sharePct),
      sharePct: r1(sharePct),
      personalPct: 0.0,
      personalRemainingPct: 100.0,
      planPct: 0.0,
      resetInSec: 0,
      resetIso: null,
      active: false,
      calls: 0,
      tokens: 0,
      uncachedTokens: 0,
      cacheTokens: 0,
    };
  }

  if (!hasLive) {
    return {
      familyUsedUnits: 0.0,
      familyLimitUnits: 100.0,
      familyPct: 0.0,
      familyRemainingPct: 100.0,
      quotaSource: "awaiting_ls",
      liveUpdatedAt: null,
      usedUnits: 0.0,
      personalLimitUnits: r1(sharePct),
      sharePct: r1(sharePct),
      personalPct: 0.0,
      personalRemainingPct: 100.0,
      planPct: 0.0,
      resetInSec: 0,
      resetIso: null,
      active: false,
      calls: 0,
      tokens: 0,
      uncachedTokens: 0,
      cacheTokens: 0,
    };
  }

  const famRem = r1(Math.max(0.0, Math.min(100.0, Number(liveRemRaw))));
  const famPct = r1(Math.max(0.0, 100.0 - famRem));
  const liveRstTs = liveRstIso ? parseIsoTs(liveRstIso) : 0.0;
  const resetInSec = liveRstTs > nowSec ? Math.max(0, Math.floor(liveRstTs - nowSec)) : 0;

  let rawPlanPct = 0.0;
  if (accountRow) {
    const lr = state.ledger.get(ledgerKey(accountRow.id, bucket, winKey));
    if (lr) {
      const lrRst = cleanResetIso(lr.cycle_reset_iso);
      const cycleMatches =
        !liveRstIso || !lrRst || Math.abs(parseIsoTs(lrRst) - liveRstTs) <= 1800.0;
      if (cycleMatches) rawPlanPct = Math.max(0.0, Number(lr.spent_plan_pct || 0.0));
    }
  } else {
    rawPlanPct = famPct;
  }

  const sumAccountsRaw = Array.from(state.ledger.values()).reduce((acc, lr) => {
    if (lr.bucket !== bucket || lr.window_key !== winKey) return acc;
    const lrRst = cleanResetIso(lr.cycle_reset_iso);
    const cycleMatches = !liveRstIso || !lrRst || Math.abs(parseIsoTs(lrRst) - liveRstTs) <= 1800.0;
    return cycleMatches ? acc + Math.max(0.0, Number(lr.spent_plan_pct || 0.0)) : acc;
  }, 0.0);
  const sumAccountsPlanPct = r1(sumAccountsRaw);
  const unattributedPlanPct = Math.max(0.0, r1(famPct - sumAccountsRaw));
  const initBaseKey = is5h ? "initialBaseline5hPct" : "initialBaseline7dPct";
  const initialBaselinePct = r1(Math.max(0.0, Number(bSub[initBaseKey] || 0.0)));
  const liveUpdTs = liveUpdIso ? parseIsoTs(liveUpdIso) : 0.0;
  const staleAfterSec = is5h ? 7200.0 : 21600.0;
  const stale = liveUpdTs > 0.0 && nowSec - liveUpdTs > staleAfterSec;

  const planPct = accountRow ? r1(rawPlanPct) : famPct;
  const personalPct = accountRow ? r1((rawPlanPct / effShare) * 100.0) : famPct;

  return {
    familyUsedUnits: famPct,
    familyLimitUnits: 100.0,
    familyPct: famPct,
    familyRemainingPct: famRem,
    quotaSource: "google_ls",
    liveUpdatedAt: liveUpdIso || null,
    stale,
    sumAccountsPlanPct,
    unattributedPlanPct,
    initialBaselinePct,
    usedUnits: planPct,
    personalLimitUnits: r1(sharePct),
    sharePct: r1(sharePct),
    personalPct,
    personalRemainingPct: Math.max(0.0, r1(100.0 - personalPct)),
    planPct,
    resetInSec,
    resetIso: liveRstIso || null,
    active: famPct > 0 || resetInSec > 0,
    calls: 0,
    tokens: 0,
    uncachedTokens: 0,
    cacheTokens: 0,
  };
}

function buildBucketsView(state, accountRow, nowSec) {
  const out = {};
  for (const bucket of BUCKETS) {
    out[bucket] = {
      label: bucket === "claudeGpt" ? "Claude / GPT" : "Gemini",
      session5h: computeWindowView(state, bucket, "5h", accountRow, nowSec),
      weekly7d: computeWindowView(state, bucket, "7d", accountRow, nowSec),
    };
  }
  return out;
}

function formatDeviceView(state, dr, accShareMap, nowSec) {
  const usage = parseJsonSafe(dr.usage_json, {});
  const fmtWin = (bucket, winKey, sharePct) => {
    const bSub = state.sub[bucket] || {};
    const liveRstIso = cleanResetIso(winKey === "5h" ? bSub.live5hResetIso : bSub.live7dResetIso);
    if (isCycleExpired(liveRstIso, nowSec)) {
      return { planPct: 0.0, personalPct: 0.0, turns: 0 };
    }
    const entry = usage[`${bucket}_${winKey}`] || {};
    const eRst = cleanResetIso(entry.resetIso);
    if (liveRstIso && eRst && Math.abs(parseIsoTs(eRst) - parseIsoTs(liveRstIso)) > 1800.0) {
      return { planPct: 0.0, personalPct: 0.0, turns: 0 };
    }
    const pct = Math.max(0.0, Number(entry.pct || 0.0));
    const turns = parseInt(entry.turns || 0, 10) || 0;
    return {
      planPct: r1(pct),
      personalPct: r1((pct / Math.max(0.1, sharePct)) * 100.0),
      turns,
    };
  };
  return {
    deviceId: String(dr.device_id),
    deviceName: String(dr.device_name || dr.hostname || dr.device_id),
    hostname: String(dr.hostname || ""),
    platform: String(dr.platform || ""),
    pluginVersion: String(dr.plugin_version || ""),
    enabled: Boolean(dr.enabled),
    firstSeenAt: dr.first_seen_at,
    lastSeenAt: dr.last_seen_at,
    lastModel: dr.last_model || "",
    gemini5h: fmtWin("gemini", "5h", accShareMap.g5),
    gemini7d: fmtWin("gemini", "7d", accShareMap.g7),
    claude5h: fmtWin("claudeGpt", "5h", accShareMap.c5),
    claude7d: fmtWin("claudeGpt", "7d", accShareMap.c7),
  };
}

function buildAccountView(state, accRow, nowSec) {
  const buckets = buildBucketsView(state, accRow, nowSec);
  const shareMap = {
    g5: Number(accRow.gemini_5h_pct),
    g7: Number(accRow.gemini_7d_pct),
    c5: Number(accRow.claude_5h_pct),
    c7: Number(accRow.claude_7d_pct),
  };
  const devs = state.devices
    .filter((d) => d.account_id === accRow.id)
    .map((d) => formatDeviceView(state, d, shareMap, nowSec));

  return {
    id: accRow.id,
    login: String(accRow.login || accRow.id).toLowerCase(),
    displayName: accRow.display_name,
    email: accRow.email || "",
    hasPassword: Boolean(accRow.password_hash),
    tokenPreview: accRow.token_preview || "",
    isAdmin: Boolean(accRow.is_admin),
    enabled: Boolean(accRow.enabled),
    enforcementMode: accRow.enforcement_mode || "hard_block",
    warnPct1: Number(accRow.warn_pct_1 ?? 80),
    warnPct2: Number(accRow.warn_pct_2 ?? 95),
    blockHeavySubagents: Boolean(accRow.block_heavy_subagents),
    gemini5hPct: shareMap.g5,
    gemini7dPct: shareMap.g7,
    claude5hPct: shareMap.c5,
    claude7dPct: shareMap.c7,
    lastSeenAt: accRow.last_seen_at,
    lastHostname: accRow.last_hostname,
    lastModel: accRow.last_model,
    createdAt: accRow.created_at,
    deviceCount: devs.length,
    activeDeviceCount: devs.filter((d) => d.enabled).length,
    devices: devs,
    gemini: buckets.gemini,
    claudeGpt: buckets.claudeGpt,
    subscription: {
      plan: state.sub.plan || "ultra_5x",
      planLabel: state.sub.planLabel || "Google AI Ultra (5x)",
      calibrated: Boolean(state.sub.calibrated),
      lastLsSyncAt: state.sub.lastLsSyncAt || null,
      primaryGoogleEmail: state.sub.primaryGoogleEmail || null,
    },
  };
}

function publicClusterInfo(cluster) {
  const pu = { ...defaultPluginUpdate(), ...(cluster?.pluginUpdate && typeof cluster.pluginUpdate === "object" ? cluster.pluginUpdate : {}) };
  return {
    backupServerUrl: String(cluster?.backupServerUrl || ""),
    hasBackupSecret: Boolean(cluster?.backupSyncSecret),
    redirectServerUrl: String(cluster?.redirectServerUrl || ""),
    lastMirrorAt: cluster?.lastMirrorAt || null,
    lastMirrorStatus: String(cluster?.lastMirrorStatus || ""),
    pluginUpdate: pu,
  };
}

async function buildAdminOverview(db, state, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const familyPool = buildBucketsView(state, null, curNow);
  const accounts = state.accounts.map((r) => buildAccountView(state, r, curNow));

  const auditRes = await db
    .prepare("SELECT id, ts, account_id, event_type, details_json FROM audit_log ORDER BY id DESC LIMIT 50")
    .all();
  const auditLog = (auditRes.results || []).map((ar) => ({
    id: ar.id,
    ts: ar.ts,
    accountId: ar.account_id,
    eventType: ar.event_type,
    details: parseJsonSafe(ar.details_json, {}),
  }));

  return {
    generatedAt: utcIso(curNow),
    version: APP_VERSION,
    subscription: state.sub,
    defaults: state.defaults,
    cluster: publicClusterInfo(state.cluster),
    familyPool,
    accounts,
    auditLog,
  };
}

// ---------------------------------------------------------------------------
// State bundle export / import / async backup mirroring
// ---------------------------------------------------------------------------

function exportStateBundle(state) {
  return {
    version: APP_VERSION,
    exportedAt: utcIso(),
    subscription: state.sub,
    defaults: state.defaults,
    cluster: {
      backupServerUrl: String(state.cluster?.backupServerUrl || ""),
      redirectServerUrl: String(state.cluster?.redirectServerUrl || ""),
    },
    accounts: state.accounts.map((a) => ({
      id: a.id,
      login: String(a.login || a.id).toLowerCase(),
      displayName: a.display_name,
      email: a.email || "",
      passwordSalt: a.password_salt || "",
      passwordHash: a.password_hash || "",
      tokenHash: a.token_hash,
      tokenPreview: a.token_preview || "",
      isAdmin: Boolean(a.is_admin),
      enabled: Boolean(a.enabled),
      gemini5hPct: Number(a.gemini_5h_pct),
      gemini7dPct: Number(a.gemini_7d_pct),
      claude5hPct: Number(a.claude_5h_pct),
      claude7dPct: Number(a.claude_7d_pct),
      enforcementMode: a.enforcement_mode || "hard_block",
      warnPct1: Number(a.warn_pct_1 ?? 80),
      warnPct2: Number(a.warn_pct_2 ?? 95),
      blockHeavySubagents: Boolean(a.block_heavy_subagents),
      lastSeenAt: a.last_seen_at || null,
      lastHostname: a.last_hostname || null,
      lastModel: a.last_model || null,
      createdAt: a.created_at || utcIso(),
    })),
    devices: state.devices.map((d) => ({
      deviceId: d.device_id,
      accountId: d.account_id,
      deviceName: d.device_name || "",
      hostname: d.hostname || "",
      platform: d.platform || "",
      pluginVersion: d.plugin_version || "",
      enabled: Boolean(d.enabled),
      usageJson: d.usage_json || "{}",
      firstSeenAt: d.first_seen_at || utcIso(),
      lastSeenAt: d.last_seen_at || utcIso(),
      lastModel: d.last_model || "",
    })),
    quotaLedger: Array.from(state.ledger.values()).map((lr) => ({
      accountId: lr.account_id,
      bucket: lr.bucket,
      windowKey: lr.window_key,
      spentPlanPct: Number(lr.spent_plan_pct || 0.0),
      cycleResetIso: lr.cycle_reset_iso || "",
      updatedAt: lr.updated_at || utcIso(),
    })),
  };
}

async function importStateBundle(db, state, bundle, applyCluster = false) {
  await ensureSchema(db);
  const nowIso = utcIso();
  const stmts = [];

  if (bundle.subscription && typeof bundle.subscription === "object") {
    stmts.push(
      db
        .prepare(
          `INSERT INTO settings(key, value_json, updated_at) VALUES ('subscription', ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
        )
        .bind(JSON.stringify(bundle.subscription), nowIso)
    );
  }
  if (bundle.defaults && typeof bundle.defaults === "object") {
    stmts.push(
      db
        .prepare(
          `INSERT INTO settings(key, value_json, updated_at) VALUES ('defaults', ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
        )
        .bind(JSON.stringify(bundle.defaults), nowIso)
    );
  }
  if (applyCluster && bundle.cluster && typeof bundle.cluster === "object") {
    const mergedCluster = {
      ...defaultCluster(),
      ...(state.cluster || {}),
      backupServerUrl: String(bundle.cluster.backupServerUrl || state.cluster?.backupServerUrl || ""),
      redirectServerUrl: String(bundle.cluster.redirectServerUrl || state.cluster?.redirectServerUrl || ""),
    };
    stmts.push(
      db
        .prepare(
          `INSERT INTO settings(key, value_json, updated_at) VALUES ('cluster', ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
        )
        .bind(JSON.stringify(mergedCluster), nowIso)
    );
  }

  const incomingAccounts = Array.isArray(bundle.accounts) ? bundle.accounts : [];
  const incomingIds = new Set();
  for (const a of incomingAccounts) {
    if (!a || !a.id || !a.tokenHash) continue;
    incomingIds.add(String(a.id));
    stmts.push(
      db
        .prepare(
          `INSERT INTO accounts(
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
             last_model=excluded.last_model`
        )
        .bind(
          String(a.id),
          normalizeLogin(a.login || a.id),
          String(a.displayName || a.id),
          String(a.email || ""),
          String(a.passwordSalt || ""),
          String(a.passwordHash || ""),
          String(a.tokenHash),
          String(a.tokenPreview || `login:${normalizeLogin(a.login || a.id)}`),
          a.isAdmin ? 1 : 0,
          a.enabled === false ? 0 : 1,
          Number(a.gemini5hPct ?? 50),
          Number(a.gemini7dPct ?? 50),
          Number(a.claude5hPct ?? 50),
          Number(a.claude7dPct ?? 50),
          ENFORCEMENT_MODES.includes(a.enforcementMode) ? a.enforcementMode : "hard_block",
          Number(a.warnPct1 ?? 80),
          Number(a.warnPct2 ?? 95),
          a.blockHeavySubagents === false ? 0 : 1,
          a.lastSeenAt || null,
          a.lastHostname || null,
          a.lastModel || null,
          String(a.createdAt || nowIso)
        )
    );
  }

  // Only replace devices and ledger when bundle includes them
  if (Array.isArray(bundle.devices)) {
    stmts.push(db.prepare("DELETE FROM account_devices"));
    for (const d of bundle.devices) {
      if (!d || !d.deviceId || !d.accountId || !incomingIds.has(String(d.accountId))) continue;
      stmts.push(
        db
          .prepare(
            `INSERT INTO account_devices(
               device_id, account_id, device_name, hostname, platform, plugin_version,
               enabled, usage_json, first_seen_at, last_seen_at, last_model
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
          )
          .bind(
            String(d.deviceId),
            String(d.accountId),
            String(d.deviceName || ""),
            String(d.hostname || ""),
            String(d.platform || ""),
            String(d.pluginVersion || ""),
            d.enabled === false ? 0 : 1,
            typeof d.usageJson === "string" ? d.usageJson : JSON.stringify(d.usageJson || {}),
            String(d.firstSeenAt || nowIso),
            String(d.lastSeenAt || nowIso),
            String(d.lastModel || "")
          )
      );
    }
  }

  if (Array.isArray(bundle.quotaLedger)) {
    stmts.push(db.prepare("DELETE FROM quota_ledger"));
    for (const lr of bundle.quotaLedger) {
      if (!lr || !lr.accountId || !incomingIds.has(String(lr.accountId))) continue;
      stmts.push(
        db
          .prepare(
            `INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
             VALUES (?, ?, ?, ?, ?, ?)`
          )
          .bind(
            String(lr.accountId),
            lr.bucket === "claudeGpt" ? "claudeGpt" : "gemini",
            lr.windowKey === "7d" ? "7d" : "5h",
            Number(lr.spentPlanPct || 0.0),
            String(lr.cycleResetIso || ""),
            String(lr.updatedAt || nowIso)
          )
      );
    }
  }

  if (stmts.length > 0) {
    await db.batch(stmts);
  }
  invalidateStateCache();
  await logAudit(db, "admin", "state_bundle_imported", {
    accounts: incomingAccounts.length,
    devices: Array.isArray(bundle.devices) ? bundle.devices.length : 0,
    ledger: Array.isArray(bundle.quotaLedger) ? bundle.quotaLedger.length : 0,
  });
  return loadState(db, true);
}

async function mirrorStateToBackup(db, env, state, force = false) {
  const backupUrl = String(state.cluster?.backupServerUrl || "").trim().replace(/\/+$/, "");
  const secret = String(state.cluster?.backupSyncSecret || env.QUOTA_ADMIN_TOKEN || "").trim();
  if (!backupUrl || !secret) return { ok: false, skipped: true };

  const nowSec = Date.now() / 1000.0;
  if (!force && nowSec - Number(state.cluster?.lastMirrorTs || 0) < MIRROR_MIN_INTERVAL_SEC) {
    return { ok: false, throttled: true };
  }

  state.cluster.lastMirrorTs = nowSec;
  let statusText = "";
  let ok = false;
  try {
    const resp = await fetch(`${backupUrl}/api/v1/admin/state-bundle`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Cluster-Secret": secret,
        "X-Mirror-Source": "primary",
        "User-Agent": `FamilyQuotaGuard/${APP_VERSION}`,
      },
      body: JSON.stringify(exportStateBundle(state)),
    });
    ok = resp.ok;
    statusText = resp.ok ? "ok" : `HTTP ${resp.status}`;
  } catch (err) {
    statusText = String(err?.message || err).slice(0, 120);
  }
  state.cluster.lastMirrorAt = utcIso(nowSec);
  state.cluster.lastMirrorStatus = statusText;
  await setSetting(db, "cluster", state.cluster);
  return { ok, status: statusText };
}

function scheduleMirror(ctx, db, env, state) {
  const backupUrl = String(state.cluster?.backupServerUrl || "").trim();
  const secret = String(state.cluster?.backupSyncSecret || env.QUOTA_ADMIN_TOKEN || "").trim();
  if (!backupUrl || !secret) return;
  const nowSec = Date.now() / 1000.0;
  if (nowSec - Number(state.cluster?.lastMirrorTs || 0) < MIRROR_MIN_INTERVAL_SEC) return;
  const p = mirrorStateToBackup(db, env, state, false).catch(() => {});
  if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(p);
}

// ---------------------------------------------------------------------------
// Apply Google LS sync / calibration into D1 + in-memory cache
// ---------------------------------------------------------------------------

async function applyGoogleSyncD1(db, state, accRow, devRow, lsSnapshot, opts = {}) {
  const nowSec = opts.nowSec ?? Date.now() / 1000.0;
  const nowIso = utcIso(nowSec);
  const res = computeGoogleSyncDeltas(
    state.sub,
    lsSnapshot,
    accRow.id,
    Boolean(accRow.is_admin),
    opts.clientDeltas || null,
    Number(opts.clientPreTs || 0.0),
    Boolean(opts.isTurnSync),
    String(opts.activeBucket || ""),
    nowSec
  );
  if (!res.applied) return res;

  const stmts = [];
  const resetSet = new Set();

  // Reset ledger & device usage for any window that entered a new Google cycle
  for (const [bkey, wkey] of res.resetWindows) {
    resetSet.add(`${bkey}_${wkey}`);
    stmts.push(
      db.prepare("DELETE FROM quota_ledger WHERE bucket = ? AND window_key = ?").bind(bkey, wkey)
    );
    for (const [k] of Array.from(state.ledger.entries())) {
      if (k.endsWith(`|${bkey}|${wkey}`)) state.ledger.delete(k);
    }
    for (const d of state.devices) {
      const u = parseJsonSafe(d.usage_json, {});
      if (`${bkey}_${wkey}` in u) {
        delete u[`${bkey}_${wkey}`];
        d.usage_json = JSON.stringify(u);
        stmts.push(
          db
            .prepare("UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?")
            .bind(d.usage_json, d.account_id, d.device_id)
        );
      }
    }
  }

  let devUsage = devRow ? parseJsonSafe(devRow.usage_json, {}) : null;
  let devDirty = false;

  for (const item of res.deltas) {
    const lk = ledgerKey(accRow.id, item.bucket, item.window);
    const delta = Number(item.deltaPlanPct || 0.0);
    if (delta > 0.0) {
      const prev = state.ledger.get(lk);
      const nextPct = r4((prev && !resetSet.has(`${item.bucket}_${item.window}`) ? Number(prev.spent_plan_pct || 0.0) : 0.0) + delta);
      const rowObj = {
        account_id: accRow.id,
        bucket: item.bucket,
        window_key: item.window,
        spent_plan_pct: nextPct,
        cycle_reset_iso: item.resetIso || "",
        updated_at: nowIso,
      };
      state.ledger.set(lk, rowObj);
      stmts.push(
        db
          .prepare(
            `INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
             VALUES (?, ?, ?, ?, ?, ?)
             ON CONFLICT(account_id, bucket, window_key) DO UPDATE SET
               spent_plan_pct=excluded.spent_plan_pct,
               cycle_reset_iso=excluded.cycle_reset_iso,
               updated_at=excluded.updated_at`
          )
          .bind(rowObj.account_id, rowObj.bucket, rowObj.window_key, rowObj.spent_plan_pct, rowObj.cycle_reset_iso, rowObj.updated_at)
      );

      if (devUsage) {
        const dk = `${item.bucket}_${item.window}`;
        const prevDev = devUsage[dk] || { pct: 0.0, turns: 0, resetIso: "" };
        devUsage[dk] = {
          pct: r4(Number(prevDev.pct || 0.0) + delta),
          turns: parseInt(prevDev.turns || 0, 10) + 1,
          resetIso: item.resetIso || "",
        };
        devDirty = true;
      }
    }
  }

  if (devDirty && devRow) {
    devRow.usage_json = JSON.stringify(devUsage);
    stmts.push(
      db
        .prepare("UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?")
        .bind(devRow.usage_json, devRow.account_id, devRow.device_id)
    );
  }

  // Reconcile initialBaseline directly against real Google used minus sum of ledger rows
  for (const item of res.deltas) {
    const bk = item.bucket;
    const wk = item.window;
    const rstIso = cleanResetIso(item.resetIso);
    const rstTs = rstIso ? parseIsoTs(rstIso) : 0.0;
    const remPct = Math.max(0.0, Math.min(100.0, Number(item.remainingPct ?? 100.0)));
    const googleUsed = Math.max(0.0, 100.0 - remPct);
    let sumUsers = 0.0;
    for (const lr of state.ledger.values()) {
      if (lr.bucket !== bk || lr.window_key !== wk) continue;
      const lrRst = cleanResetIso(lr.cycle_reset_iso);
      if (!rstIso || !lrRst || Math.abs(parseIsoTs(lrRst) - rstTs) <= 1800.0) {
        sumUsers += Math.max(0.0, Number(lr.spent_plan_pct || 0.0));
      }
    }
    const baseKey = wk === "5h" ? "initialBaseline5hPct" : "initialBaseline7dPct";
    state.sub[bk] = state.sub[bk] || {};
    state.sub[bk][baseKey] = r4(Math.max(0.0, googleUsed - sumUsers));
  }

  stmts.push(
    db
      .prepare(
        `INSERT INTO settings(key, value_json, updated_at) VALUES ('subscription', ?, ?)
         ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
      )
      .bind(JSON.stringify(state.sub), nowIso)
  );

  await db.batch(stmts);
  state.fetchedAt = nowSec;
  return res;
}

// ---------------------------------------------------------------------------
// Main Worker handler
// ---------------------------------------------------------------------------

export default {
  async fetch(request, env, ctx) {
    try {
      if (request.method === "OPTIONS") {
        return new Response(null, { status: 204, headers: CORS_HEADERS });
      }

      const url = new URL(request.url);
      const path = url.pathname;
      const method = request.method.toUpperCase();

      // Zero-D1 health endpoints
      if (method === "GET" && (path === "/healthz" || path === "/api/v1/health")) {
        return jsonResponse(200, {
          ok: true,
          version: APP_VERSION,
          runtime: "cloudflare-workers",
          plan: _memState?.sub?.plan || "ultra_5x",
          planLabel: _memState?.sub?.planLabel || "Google AI Ultra (5x)",
          time: utcIso(),
        });
      }

      if (method === "GET" && (path === "/" || path === "/admin" || path === "/index.html")) {
        return htmlResponse(200, WEB_ADMIN_HTML);
      }

      const db = env.DB;
      if (!db) {
        return jsonResponse(500, { error: "D1 binding DB is not configured" });
      }

      // -------------------------------------------------------------------
      // Public auth routes (login + password)
      // -------------------------------------------------------------------
      if (method === "GET" && path === "/api/v1/auth/status") {
        const state = await loadState(db);
        return jsonResponse(200, {
          ok: true,
          version: APP_VERSION,
          needsAdminSetup: needsAdminSetup(state),
          hasAccounts: state.accounts.length > 0,
          requireSetupToken: Boolean(env.QUOTA_ADMIN_TOKEN) && state.accounts.length > 0,
          redirectServerUrl: String(state.cluster?.redirectServerUrl || ""),
          backupServerUrl: String(state.cluster?.backupServerUrl || ""),
        });
      }

      if (method === "POST" && path === "/api/v1/auth/setup") {
        const state = await loadState(db, true);
        if (!needsAdminSetup(state)) {
          return jsonResponse(409, { error: "Администратор уже настроен" });
        }
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
        }
        const envTok = String(env.QUOTA_ADMIN_TOKEN || "").trim();
        if (envTok && state.accounts.length > 0) {
          const provided = String(body.setupToken || request.headers.get("X-Admin-Token") || "").trim();
          const [h1, h2] = await Promise.all([sha256Hex(provided), sha256Hex(envTok)]);
          if (!provided || !timingSafeEqualStr(h1, h2)) {
            return jsonResponse(401, { error: "Для обновления v3 → v4 введите текущий QUOTA_ADMIN_TOKEN" });
          }
        }
        const login = normalizeLogin(body.login || "admin");
        const password = String(body.password || "");
        if (!login || login.length < 2) return jsonResponse(400, { error: "Логин должен быть минимум 2 символа" });
        if (password.length < 4) return jsonResponse(400, { error: "Пароль должен быть минимум 4 символа" });

        const [salt, pwHash] = await hashSecret(password);
        const existingAdmin = state.accounts.find((a) => Boolean(a.is_admin));
        const accId = existingAdmin ? existingAdmin.id : "admin";
        const sessionToken = await deriveSessionToken(accId, salt, pwHash);
        const tokenHash = await sha256Hex(sessionToken);
        const nowIso = utcIso();

        if (existingAdmin) {
          await db
            .prepare(
              `UPDATE accounts SET login = ?, password_salt = ?, password_hash = ?,
                 token_hash = ?, token_preview = ?, enabled = 1 WHERE id = ?`
            )
            .bind(login, salt, pwHash, tokenHash, `login:${login}`, accId)
            .run();
        } else {
          await db
            .prepare(
              `INSERT INTO accounts(
                 id, login, display_name, email, password_salt, password_hash,
                 token_hash, token_preview, is_admin, enabled,
                 gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                 enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
               ) VALUES (?, ?, ?, '', ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)`
            )
            .bind(accId, login, String(body.displayName || "Администратор"), salt, pwHash, tokenHash, `login:${login}`, nowIso)
            .run();
        }
        await logAudit(db, accId, "admin_setup", { login });
        const fresh = await loadState(db, true);
        const admRow = fresh.accounts.find((a) => a.id === accId);
        return jsonResponse(200, {
          ok: true,
          sessionToken,
          login,
          isAdmin: true,
          account: buildAccountView(fresh, admRow, Date.now() / 1000.0),
          overview: await buildAdminOverview(db, fresh),
          redirectServerUrl: String(fresh.cluster?.redirectServerUrl || ""),
          backupServerUrl: String(fresh.cluster?.backupServerUrl || ""),
        });
      }

      if (method === "POST" && path === "/api/v1/auth/login") {
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
        }
        const login = normalizeLogin(body.login);
        const password = String(body.password || "");
        if (!login || !password) {
          return jsonResponse(400, { error: "Введите логин и пароль" });
        }
        const state = await loadState(db);
        let acc = state.accounts.find((a) => String(a.login || a.id).toLowerCase() === login);
        if (!acc) {
          // Force reload once in case another isolate just created the user
          const freshState = await loadState(db, true);
          acc = freshState.accounts.find((a) => String(a.login || a.id).toLowerCase() === login);
          if (!acc) return jsonResponse(401, { error: "Неверный логин или пароль" });
        }
        if (!acc.password_hash || !acc.password_salt) {
          return jsonResponse(401, { error: "Для этого аккаунта пароль ещё не задан администратором" });
        }
        const ok = await verifySecret(password, acc.password_salt, acc.password_hash);
        if (!ok) {
          return jsonResponse(401, { error: "Неверный логин или пароль" });
        }
        const sessionToken = await deriveSessionToken(acc.id, acc.password_salt, acc.password_hash);
        const curState = _memState || state;
        const nowSec = Date.now() / 1000.0;
        const out = {
          ok: true,
          sessionToken,
          login: String(acc.login || acc.id).toLowerCase(),
          isAdmin: Boolean(acc.is_admin),
          account: buildAccountView(curState, acc, nowSec),
          redirectServerUrl: String(curState.cluster?.redirectServerUrl || ""),
          backupServerUrl: String(curState.cluster?.backupServerUrl || ""),
        };
        if (acc.is_admin) {
          out.overview = await buildAdminOverview(db, curState, nowSec);
        }
        return jsonResponse(200, out);
      }

      // -------------------------------------------------------------------
      // Client routes (sessionToken / X-Account-Token)
      // -------------------------------------------------------------------
      if (path.startsWith("/api/v1/client/")) {
        const state = await loadState(db);
        const tok = extractBearer(request, "X-Account-Token");
        let acc = await authenticateAccountFromState(state, tok);
        if (!acc) {
          const freshState = await loadState(db, true);
          acc = await authenticateAccountFromState(freshState, tok);
          if (!acc) return jsonResponse(401, { error: "Требуется повторный вход (недействительная сессия)" });
        }
        const curState = _memState || state;

        if (method === "GET" && path === "/api/v1/client/status") {
          return jsonResponse(200, {
            ok: true,
            account: buildAccountView(curState, acc, Date.now() / 1000.0),
            redirectServerUrl: String(curState.cluster?.redirectServerUrl || ""),
            backupServerUrl: String(curState.cluster?.backupServerUrl || ""),
          });
        }

        if (method === "POST" && (path === "/api/v1/client/sync" || path === "/api/v1/client/check")) {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }

          const nowSec = Date.now() / 1000.0;
          const nowIso = utcIso(nowSec);
          const modelName = String(body.modelName || "");
          const isSubHeavy = Boolean(body.isSubagentHeavy);
          const devId = String(body.deviceId || "").trim() || `legacy_${String(body.hostname || "default").toLowerCase()}`;
          const hostname = String(body.hostname || "").trim();
          const dname = String(body.deviceName || hostname || devId).trim();
          const platformName = String(body.platform || "").trim();
          const pluginVer = String(body.pluginVersion || APP_VERSION).trim();

          // Update account metadata (only write to D1 if >10s since last seen or model changed)
          const prevSeenTs = acc.last_seen_at ? parseIsoTs(acc.last_seen_at) : 0;
          if (nowSec - prevSeenTs > 10.0 || (modelName && modelName !== acc.last_model)) {
            acc.last_seen_at = nowIso;
            if (hostname) acc.last_hostname = hostname;
            if (modelName) acc.last_model = modelName;
            await db
              .prepare(
                `UPDATE accounts
                 SET last_seen_at = ?,
                     last_hostname = CASE WHEN ? != '' THEN ? ELSE last_hostname END,
                     last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
                 WHERE id = ?`
              )
              .bind(nowIso, hostname, hostname, modelName, modelName, acc.id)
              .run();
          }

          let devRow = curState.devices.find((d) => d.account_id === acc.id && d.device_id === devId);
          if (!devRow) {
            devRow = {
              device_id: devId,
              account_id: acc.id,
              device_name: dname,
              hostname,
              platform: platformName,
              plugin_version: pluginVer,
              enabled: 1,
              usage_json: "{}",
              first_seen_at: nowIso,
              last_seen_at: nowIso,
              last_model: modelName,
            };
            curState.devices.push(devRow);
            await db
              .prepare(
                `INSERT INTO account_devices(
                   device_id, account_id, device_name, hostname, platform,
                   plugin_version, enabled, usage_json, first_seen_at, last_seen_at, last_model
                 ) VALUES (?, ?, ?, ?, ?, ?, 1, '{}', ?, ?, ?)`
              )
              .bind(devId, acc.id, dname, hostname, platformName, pluginVer, nowIso, nowIso, modelName)
              .run();
          } else {
            const devPrevTs = devRow.last_seen_at ? parseIsoTs(devRow.last_seen_at) : 0;
            if (nowSec - devPrevTs > 10.0 || (modelName && modelName !== devRow.last_model) || pluginVer !== devRow.plugin_version) {
              if (hostname) devRow.hostname = hostname;
              if (platformName) devRow.platform = platformName;
              if (pluginVer) devRow.plugin_version = pluginVer;
              if (modelName) devRow.last_model = modelName;
              devRow.last_seen_at = nowIso;
              await db
                .prepare(
                  `UPDATE account_devices
                   SET hostname = CASE WHEN ? != '' THEN ? ELSE hostname END,
                       platform = CASE WHEN ? != '' THEN ? ELSE platform END,
                       plugin_version = CASE WHEN ? != '' THEN ? ELSE plugin_version END,
                       last_seen_at = ?,
                       last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
                   WHERE account_id = ? AND device_id = ?`
                )
                .bind(hostname, hostname, platformName, platformName, pluginVer, pluginVer, nowIso, modelName, modelName, acc.id, devId)
                .run();
            }
          }

          let mutated = false;
          if (body.lsSnapshot && typeof body.lsSnapshot === "object") {
            const syncRes = await applyGoogleSyncD1(db, curState, acc, devRow, body.lsSnapshot, {
              nowSec,
              isTurnSync: Boolean(body.isTurnSync),
              clientDeltas: body.clientDeltas || null,
              clientPreTs: Number(body.clientPreTs || 0.0),
              activeBucket: String(body.activeBucket || ""),
            });
            mutated = Boolean(syncRes.applied);
          }

          if (body.exhaustedBucket) {
            curState.sub.lastExhaustedAlert = {
              ts: nowIso,
              accountId: acc.id,
              bucket: body.exhaustedBucket === "claudeGpt" ? "claudeGpt" : "gemini",
              rawModel: modelName,
            };
            await setSetting(db, "subscription", curState.sub);
            await logAudit(db, acc.id, "quota_exhausted", {
              bucket: body.exhaustedBucket,
              modelName,
              deviceId: devId,
            });
            mutated = true;
          }

          if (mutated) {
            scheduleMirror(ctx, db, env, curState);
          }

          const status = buildAccountView(curState, acc, nowSec);
          const decision = !devRow.enabled
            ? {
                action: "block",
                bucket: "gemini",
                window: null,
                usedPctOfPersonal: 100.0,
                usedPctOfPlan: 0.0,
                resetInSec: 0,
                thresholdBucket: "device_disabled",
                reason: `⛔ Устройство «${devRow.device_name || dname}» отключено администратором.`,
              }
            : evaluatePolicy(status, modelName, isSubHeavy);

          return jsonResponse(200, {
            ok: true,
            decision,
            account: status,
            defaults: curState.defaults,
            redirectServerUrl: String(curState.cluster?.redirectServerUrl || ""),
            backupServerUrl: String(curState.cluster?.backupServerUrl || ""),
            pluginUpdate: publicClusterInfo(curState.cluster).pluginUpdate,
          });
        }

        if (method === "POST" && path === "/api/v1/client/report-event") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }
          await logAudit(db, acc.id, String(body.eventType || "info"), body.details || {});
          return jsonResponse(200, { ok: true });
        }

        return jsonResponse(404, { error: `Not found: ${path}` });
      }

      // -------------------------------------------------------------------
      // Admin / Cluster routes
      // -------------------------------------------------------------------
      if (path.startsWith("/api/v1/admin/")) {
        const state = await loadState(db);
        const admTok = extractBearer(request, "X-Admin-Token");
        const isBundleRoute = path === "/api/v1/admin/state-bundle";
        const isAdm = await verifyAdminCred(env, state, admTok);
        const isClusterOk = isBundleRoute && (await verifyClusterSecret(env, state, request));
        if (!isAdm && !isClusterOk) {
          return jsonResponse(401, { error: "Требуются права администратора" });
        }

        if (method === "GET" && path === "/api/v1/admin/state-bundle") {
          return jsonResponse(200, { ok: true, bundle: exportStateBundle(state) });
        }

        if (method === "POST" && path === "/api/v1/admin/state-bundle") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }
          const bundle = body.bundle && typeof body.bundle === "object" ? body.bundle : body;
          const fresh = await importStateBundle(db, state, bundle, Boolean(body.applyCluster));
          return jsonResponse(200, {
            ok: true,
            importedAccounts: fresh.accounts.length,
            overview: isAdm ? await buildAdminOverview(db, fresh) : undefined,
          });
        }

        if (!isAdm) {
          return jsonResponse(401, { error: "Требуются права администратора" });
        }

        if (method === "POST" && path === "/api/v1/admin/bootstrap") {
          let body = {};
          try {
            body = await readJsonBody(request);
          } catch {}
          const login = normalizeLogin(body.login || "admin");
          const password = String(body.password || "");
          const displayName = String(body.displayName || "Администратор").trim();
          const nowIso = utcIso();
          let admRow = state.accounts.find((a) => Boolean(a.is_admin));
          let sessionToken = String(body.adminAccountToken || "").trim();

          if (!admRow) {
            let salt = "",
              pwHash = "";
            if (password) {
              [salt, pwHash] = await hashSecret(password);
              sessionToken = await deriveSessionToken("admin", salt, pwHash);
            } else if (!sessionToken) {
              sessionToken = "fqg_usr_" + randomHex(16);
            }
            const th = await sha256Hex(sessionToken);
            await db
              .prepare(
                `INSERT INTO accounts(
                   id, login, display_name, email, password_salt, password_hash,
                   token_hash, token_preview, is_admin, enabled,
                   gemini_5h_pct, gemini_7d_pct, claude_5h_pct, claude_7d_pct,
                   enforcement_mode, warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                 ) VALUES ('admin', ?, ?, '', ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)`
              )
              .bind(login, displayName, salt, pwHash, th, password ? `login:${login}` : sessionToken.slice(0, 12) + "...", nowIso)
              .run();
            await logAudit(db, "admin", "account_created", { login, isAdmin: true });
            invalidateStateCache();
            return jsonResponse(200, { ok: true, created: true, adminAccountId: "admin", login, adminAccountToken: sessionToken });
          }

          if (password || (body.forceSyncToken && sessionToken)) {
            if (password) {
              const [salt, pwHash] = await hashSecret(password);
              sessionToken = await deriveSessionToken(admRow.id, salt, pwHash);
              const th = await sha256Hex(sessionToken);
              await db
                .prepare("UPDATE accounts SET login = ?, password_salt = ?, password_hash = ?, token_hash = ?, token_preview = ? WHERE id = ?")
                .bind(login, salt, pwHash, th, `login:${login}`, admRow.id)
                .run();
            } else {
              const th = await sha256Hex(sessionToken);
              await db
                .prepare("UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?")
                .bind(th, sessionToken.slice(0, 12) + "...", admRow.id)
                .run();
            }
            invalidateStateCache();
            return jsonResponse(200, { ok: true, created: false, updated: true, adminAccountId: admRow.id, login, adminAccountToken: sessionToken });
          }
          return jsonResponse(200, { ok: true, created: false, adminAccountId: admRow.id, login: admRow.login || admRow.id });
        }

        if (method === "POST" && path === "/api/v1/admin/verify") {
          return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db, state) });
        }

        if (method === "GET" && path === "/api/v1/admin/overview") {
          return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db, state) });
        }

        if (method === "POST" && path === "/api/v1/admin/accounts") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }
          const displayName = String(body.displayName || body.login || "").trim();
          const login = normalizeLogin(body.login || displayName);
          if (!displayName || !login) return jsonResponse(400, { error: "Укажите имя и логин" });

          const password = String(body.password || "");
          if (body.upsert !== true && state.accounts.some((a) => String(a.login || a.id).toLowerCase() === login)) {
            return jsonResponse(409, { error: `Логин «${login}» уже занят` });
          }

          let candId = slugifyId(body.id || login);
          if (body.upsert !== true) {
            let idx = 2;
            const ids = new Set(state.accounts.map((a) => a.id));
            while (ids.has(candId)) {
              candId = `${slugifyId(body.id || login)}-${idx}`;
              idx += 1;
            }
          }

          let salt = "",
            pwHash = "",
            rawToken = String(body.accountToken || "").trim();
          if (password) {
            [salt, pwHash] = await hashSecret(password);
            rawToken = await deriveSessionToken(candId, salt, pwHash);
          } else if (!rawToken) {
            rawToken = "fqg_usr_" + randomHex(16);
          }
          const th = await sha256Hex(rawToken);
          const defPct = Number(state.defaults.defaultSharePct || 50.0);
          const clampPct = (v) => Math.max(0.0, Math.min(100.0, Number(v)));
          const mode = ENFORCEMENT_MODES.includes(body.enforcementMode)
            ? body.enforcementMode
            : state.defaults.defaultEnforcementMode || "hard_block";

          await db
            .prepare(
              `INSERT INTO accounts(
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
                 block_heavy_subagents=excluded.block_heavy_subagents`
            )
            .bind(
              candId,
              login,
              displayName,
              String(body.email || "").trim(),
              salt,
              pwHash,
              th,
              password ? `login:${login}` : rawToken.slice(0, 12) + "...",
              body.isAdmin ? 1 : 0,
              (body.enabled ?? true) ? 1 : 0,
              clampPct(body.gemini5hPct ?? defPct),
              clampPct(body.gemini7dPct ?? defPct),
              clampPct(body.claude5hPct ?? defPct),
              clampPct(body.claude7dPct ?? defPct),
              mode,
              Number(body.warnPct1 ?? state.defaults.warnPct1 ?? 80),
              Number(body.warnPct2 ?? state.defaults.warnPct2 ?? 95),
              (body.blockHeavySubagents ?? state.defaults.blockHeavySubagents ?? true) ? 1 : 0,
              utcIso()
            )
            .run();

          await logAudit(db, candId, "account_created", { login, displayName, mode });
          const fresh = await loadState(db, true);
          scheduleMirror(ctx, db, env, fresh);
          const accRow = fresh.accounts.find((a) => a.id === candId);
          return jsonResponse(201, {
            ok: true,
            account: buildAccountView(fresh, accRow, Date.now() / 1000.0),
            accountToken: rawToken,
            overview: await buildAdminOverview(db, fresh),
          });
        }

        if (method === "PATCH" && path === "/api/v1/admin/subscription") {
          const body = await readJsonBody(request);
          if (typeof body.plan === "string" && SUBSCRIPTION_PRESETS[body.plan]) {
            state.sub.plan = body.plan;
            state.sub.planLabel = SUBSCRIPTION_PRESETS[body.plan].label;
          }
          if ("primaryGoogleEmail" in body) {
            state.sub.primaryGoogleEmail = String(body.primaryGoogleEmail || "").trim().toLowerCase();
          }
          if ("autoCalibrateOnExhausted" in body) {
            state.sub.autoCalibrateOnExhausted = Boolean(body.autoCalibrateOnExhausted);
          }
          if (body.defaults && typeof body.defaults === "object") {
            const d = body.defaults;
            if (d.defaultSharePct !== undefined) {
              state.defaults.defaultSharePct = Math.max(1, Math.min(100, Number(d.defaultSharePct)));
            }
            if (ENFORCEMENT_MODES.includes(d.defaultEnforcementMode)) {
              state.defaults.defaultEnforcementMode = d.defaultEnforcementMode;
            }
            if (["use_cache", "fail_closed", "fail_open"].includes(d.offlineBehavior)) {
              state.defaults.offlineBehavior = d.offlineBehavior;
            }
            await setSetting(db, "defaults", state.defaults);
          }
          await setSetting(db, "subscription", state.sub);
          await logAudit(db, "admin", "subscription_updated", { plan: state.sub.plan });
          scheduleMirror(ctx, db, env, state);
          return jsonResponse(200, { ok: true, subscription: state.sub, overview: await buildAdminOverview(db, state) });
        }

        if (method === "PATCH" && path === "/api/v1/admin/cluster") {
          const body = await readJsonBody(request);
          if ("backupServerUrl" in body) {
            state.cluster.backupServerUrl = String(body.backupServerUrl || "").trim().replace(/\/+$/, "");
          }
          if ("backupSyncSecret" in body && String(body.backupSyncSecret || "").trim()) {
            state.cluster.backupSyncSecret = String(body.backupSyncSecret).trim();
          }
          if ("redirectServerUrl" in body) {
            state.cluster.redirectServerUrl = String(body.redirectServerUrl || "").trim().replace(/\/+$/, "");
          }
          if (body.pluginUpdate && typeof body.pluginUpdate === "object") {
            try {
              state.cluster.pluginUpdate = normalizePluginUpdate(body.pluginUpdate, state.cluster.pluginUpdate);
            } catch (e) {
              return jsonResponse(400, { error: String(e?.message || e) });
            }
          }
          await setSetting(db, "cluster", state.cluster);
          await logAudit(db, "admin", "cluster_updated", {
            backupServerUrl: state.cluster.backupServerUrl,
            redirectServerUrl: state.cluster.redirectServerUrl,
            pluginUpdateVersion: state.cluster.pluginUpdate?.latestVersion || "",
            pluginUpdateEnabled: Boolean(state.cluster.pluginUpdate?.enabled),
          });
          let mirrorResult = null;
          if (body.syncNow && state.cluster.backupServerUrl) {
            mirrorResult = await mirrorStateToBackup(db, env, state, true);
          }
          return jsonResponse(200, {
            ok: true,
            cluster: publicClusterInfo(state.cluster),
            mirrorResult,
            overview: await buildAdminOverview(db, state),
          });
        }

        if (method === "POST" && path === "/api/v1/admin/plugin-update/from-github") {
          const body = await readJsonBody(request).catch(() => ({}));
          try {
            const relResp = await fetch("https://api.github.com/repos/voroloshka/family-quota-guard/releases/latest", {
              headers: {
                Accept: "application/vnd.github+json",
                "User-Agent": `FamilyQuotaGuard/${APP_VERSION}`,
              },
            });
            if (!relResp.ok) {
              return jsonResponse(400, { error: `GitHub API HTTP ${relResp.status}` });
            }
            const rel = await relResp.json();
            const tag = String(rel.tag_name || "").trim().replace(/^v/i, "");
            const assets = Array.isArray(rel.assets) ? rel.assets : [];
            const zipAsset = assets.find((a) => a && a.name === "family-quota-guard.zip");
            if (!tag || !zipAsset || !zipAsset.browser_download_url) {
              return jsonResponse(400, { error: "В последнем релизе GitHub нет family-quota-guard.zip" });
            }
            let sha = "";
            const digest = String(zipAsset.digest || "").trim().toLowerCase();
            if (digest.startsWith("sha256:") && SHA256_HEX_RE.test(digest.slice(7))) {
              sha = digest.slice(7);
            }
            if (!sha) {
              const shaAsset = assets.find((a) => a && a.name === "family-quota-guard.zip.sha256");
              if (shaAsset && shaAsset.browser_download_url) {
                const sResp = await fetch(String(shaAsset.browser_download_url), {
                  headers: { "User-Agent": `FamilyQuotaGuard/${APP_VERSION}` },
                });
                if (sResp.ok) {
                  sha = String((await sResp.text()) || "").trim().split(/\s+/)[0].toLowerCase();
                }
              }
            }
            if (!SHA256_HEX_RE.test(sha)) {
              return jsonResponse(400, { error: "В релизе отсутствует валидный SHA-256 (family-quota-guard.zip.sha256)" });
            }
            state.cluster.pluginUpdate = normalizePluginUpdate(
              {
                enabled: body.enabled !== false,
                latestVersion: tag,
                downloadUrl: String(zipAsset.browser_download_url),
                sha256: sha,
                notes: String(rel.name || `v${tag}`).slice(0, 200),
              },
              state.cluster.pluginUpdate
            );
            await setSetting(db, "cluster", state.cluster);
            await logAudit(db, "admin", "plugin_update_published", {
              version: tag,
              enabled: state.cluster.pluginUpdate.enabled,
            });
            scheduleMirror(ctx, db, env, state);
            return jsonResponse(200, {
              ok: true,
              cluster: publicClusterInfo(state.cluster),
              overview: await buildAdminOverview(db, state),
            });
          } catch (e) {
            return jsonResponse(400, { error: `Не удалось получить релиз с GitHub: ${String(e?.message || e)}` });
          }
        }

        if (method === "POST" && path === "/api/v1/admin/pull-from-server") {
          const body = await readJsonBody(request);
          const sourceUrl = String(body.sourceServerUrl || "").trim().replace(/\/+$/, "");
          if (!sourceUrl) return jsonResponse(400, { error: "Укажите sourceServerUrl" });
          let admToken = String(body.adminToken || "").trim();
          const clusterSecret = String(body.clusterSecret || "").trim();
          if (!admToken && !clusterSecret && body.login && body.password) {
            const loginResp = await fetch(`${sourceUrl}/api/v1/auth/login`, {
              method: "POST",
              headers: { "Content-Type": "application/json", "User-Agent": `FamilyQuotaGuard/${APP_VERSION}` },
              body: JSON.stringify({ login: body.login, password: body.password }),
            });
            const loginData = await loginResp.json().catch(() => ({}));
            if (!loginResp.ok || !loginData.sessionToken || !loginData.isAdmin) {
              return jsonResponse(400, { error: loginData.error || "Не удалось войти администратором на исходном сервере" });
            }
            admToken = loginData.sessionToken;
          }
          const hdrs = { "User-Agent": `FamilyQuotaGuard/${APP_VERSION}` };
          if (admToken) hdrs["X-Admin-Token"] = admToken;
          if (clusterSecret) hdrs["X-Cluster-Secret"] = clusterSecret;
          const bResp = await fetch(`${sourceUrl}/api/v1/admin/state-bundle`, { headers: hdrs });
          const bData = await bResp.json().catch(() => ({}));
          if (!bResp.ok || !bData.bundle) {
            return jsonResponse(400, { error: bData.error || `Ошибка загрузки снимка (HTTP ${bResp.status})` });
          }
          const fresh = await importStateBundle(db, state, bData.bundle, false);
          return jsonResponse(200, { ok: true, importedAccounts: fresh.accounts.length, overview: await buildAdminOverview(db, fresh) });
        }

        if (method === "POST" && path === "/api/v1/admin/parse-usage") {
          const body = await readJsonBody(request);
          return jsonResponse(200, { ok: true, parsed: parseUsageText(String(body.text || "")) });
        }

        if (method === "POST" && path === "/api/v1/admin/calibrate") {
          const body = await readJsonBody(request);
          const nowSec = Date.now() / 1000.0;
          if (body.resetCalibration) {
            state.sub = { ...defaultSubscription(), plan: state.sub.plan, planLabel: state.sub.planLabel };
            await db.batch([
              db.prepare("DELETE FROM quota_ledger"),
              db.prepare(
                `INSERT INTO settings(key, value_json, updated_at) VALUES ('subscription', ?, ?)
                 ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
              ).bind(JSON.stringify(state.sub), utcIso(nowSec)),
            ]);
            invalidateStateCache();
            const fresh = await loadState(db, true);
            await logAudit(db, "admin", "calibrate_reset", {});
            return jsonResponse(200, { ok: true, subscription: fresh.sub, overview: await buildAdminOverview(db, fresh, nowSec) });
          }

          if (body.lsSnapshot && typeof body.lsSnapshot === "object") {
            const admRow = state.accounts.find((a) => Boolean(a.is_admin)) || { id: "admin", is_admin: 1 };
            await applyGoogleSyncD1(db, state, admRow, null, body.lsSnapshot, { nowSec, isTurnSync: false });
            await logAudit(db, "admin", "calibrate_ls", {});
            scheduleMirror(ctx, db, env, state);
            return jsonResponse(200, { ok: true, subscription: state.sub, overview: await buildAdminOverview(db, state, nowSec) });
          }

          // Build synthetic lsSnapshot from usageText or manual % inputs
          const buckets = {};
          const addWin = (bk, wk, remPct, rstSec) => {
            if (remPct === undefined || remPct === null || remPct === "") return;
            const rf = Math.max(0.0, Math.min(1.0, Number(remPct) / 100.0));
            const rstIso = rstSec !== undefined && rstSec !== null ? utcIso(nowSec + Math.max(0, Number(rstSec))) : "";
            buckets[bk] = buckets[bk] || {};
            buckets[bk][wk] = { remainingFraction: rf, resetTime: rstIso };
          };
          if (body.usageText) {
            const parsed = parseUsageText(String(body.usageText));
            if (body.parseOnly) return jsonResponse(200, { ok: true, parsed });
            for (const bk of BUCKETS) {
              const bp = parsed[bk] || {};
              addWin(bk, "5h", bp.rem5hPct, bp.reset5hSec);
              addWin(bk, "7d", bp.rem7dPct, bp.reset7dSec);
            }
          } else {
            const bk = body.bucket === "claudeGpt" ? "claudeGpt" : "gemini";
            const r5s = body.reset5hInSec ?? (body.reset5hText ? parseDurationToSec(body.reset5hText) : null);
            const r7s = body.reset7dInSec ?? (body.reset7dText ? parseDurationToSec(body.reset7dText) : null);
            addWin(bk, "5h", body.remaining5hPct, r5s);
            addWin(bk, "7d", body.remaining7dPct, r7s);
          }
          if (Object.keys(buckets).length > 0) {
            const admRow = state.accounts.find((a) => Boolean(a.is_admin)) || { id: "admin", is_admin: 1 };
            await applyGoogleSyncD1(db, state, admRow, null, { buckets }, { nowSec, isTurnSync: false });
            await logAudit(db, "admin", "calibrate_manual", { buckets });
            scheduleMirror(ctx, db, env, state);
          }
          return jsonResponse(200, { ok: true, subscription: state.sub, overview: await buildAdminOverview(db, state, nowSec) });
        }

        // /api/v1/admin/accounts/:id/...
        if (path.startsWith("/api/v1/admin/accounts/")) {
          const parts = path.split("/").filter(Boolean);
          const accId = decodeURIComponent(parts[4] || "");
          const accRow = state.accounts.find((a) => a.id === accId);
          if (!accRow) return jsonResponse(404, { error: "Account not found" });

          if (parts.length === 6 && parts[5] === "rotate-token" && method === "POST") {
            const newTok = "fqg_usr_" + randomHex(16);
            const th = await sha256Hex(newTok);
            await db
              .prepare("UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?")
              .bind(th, newTok.slice(0, 12) + "...", accId)
              .run();
            await logAudit(db, accId, "token_rotated", {});
            const fresh = await loadState(db, true);
            const row2 = fresh.accounts.find((a) => a.id === accId);
            return jsonResponse(200, { ok: true, account: buildAccountView(fresh, row2, Date.now() / 1000.0), accountToken: newTok });
          }

          if (parts.length === 6 && parts[5] === "reset-usage" && method === "POST") {
            const body = await readJsonBody(request);
            const bucketArg = String(body.bucket || "both");
            const resetBuckets = bucketArg === "gemini" ? ["gemini"] : bucketArg === "claudeGpt" ? ["claudeGpt"] : BUCKETS;
            const stmts = [];
            for (const bk of resetBuckets) {
              for (const wk of WINDOWS) {
                const lk = ledgerKey(accId, bk, wk);
                const prev = state.ledger.get(lk);
                if (prev && Number(prev.spent_plan_pct || 0) > 0) {
                  const baseKey = wk === "5h" ? "initialBaseline5hPct" : "initialBaseline7dPct";
                  state.sub[bk] = state.sub[bk] || {};
                  state.sub[bk][baseKey] = r4(Number(state.sub[bk][baseKey] || 0) + Number(prev.spent_plan_pct));
                }
                state.ledger.delete(lk);
                stmts.push(
                  db.prepare("DELETE FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?").bind(accId, bk, wk)
                );
              }
            }
            for (const d of state.devices) {
              if (d.account_id !== accId) continue;
              const u = parseJsonSafe(d.usage_json, {});
              let changed = false;
              for (const bk of resetBuckets) {
                for (const wk of WINDOWS) {
                  if (`${bk}_${wk}` in u) {
                    delete u[`${bk}_${wk}`];
                    changed = true;
                  }
                }
              }
              if (changed) {
                d.usage_json = JSON.stringify(u);
                stmts.push(
                  db.prepare("UPDATE account_devices SET usage_json = ? WHERE account_id = ? AND device_id = ?").bind(d.usage_json, accId, d.device_id)
                );
              }
            }
            stmts.push(
              db.prepare(
                `INSERT INTO settings(key, value_json, updated_at) VALUES ('subscription', ?, ?)
                 ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
              ).bind(JSON.stringify(state.sub), utcIso())
            );
            await db.batch(stmts);
            await logAudit(db, accId, "usage_reset", { bucket: bucketArg });
            scheduleMirror(ctx, db, env, state);
            return jsonResponse(200, {
              ok: true,
              account: buildAccountView(state, accRow, Date.now() / 1000.0),
              overview: await buildAdminOverview(db, state),
            });
          }

          if (parts.length === 6 && parts[5] === "set-usage" && method === "POST") {
            const body = await readJsonBody(request);
            const rebalance = body.rebalance !== false;
            const nowSec = Date.now() / 1000.0;
            const nowIso = utcIso(nowSec);
            const fields = [
              ["gemini5hPlanPct", "gemini", "5h", "gemini_5h_pct"],
              ["gemini7dPlanPct", "gemini", "7d", "gemini_7d_pct"],
              ["claude5hPlanPct", "claudeGpt", "5h", "claude_5h_pct"],
              ["claude7dPlanPct", "claudeGpt", "7d", "claude_7d_pct"],
            ];
            const applied = {};
            const rebalanced = {};
            const stmts = [];

            const upsertLedger = (targetId, bk, wk, pctVal, rstIso) => {
              const lk = ledgerKey(targetId, bk, wk);
              const obj = {
                account_id: targetId,
                bucket: bk,
                window_key: wk,
                spent_plan_pct: r4(pctVal),
                cycle_reset_iso: rstIso || "",
                updated_at: nowIso,
              };
              state.ledger.set(lk, obj);
              stmts.push(
                db.prepare(
                  `INSERT INTO quota_ledger(account_id, bucket, window_key, spent_plan_pct, cycle_reset_iso, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_id, bucket, window_key) DO UPDATE SET
                     spent_plan_pct=excluded.spent_plan_pct, cycle_reset_iso=excluded.cycle_reset_iso, updated_at=excluded.updated_at`
                ).bind(obj.account_id, obj.bucket, obj.window_key, obj.spent_plan_pct, obj.cycle_reset_iso, obj.updated_at)
              );
            };

            for (const [key, bk, wk, shareCol] of fields) {
              if (!(key in body)) continue;
              const rawVal = body[key];
              const bSub = state.sub[bk] || {};
              const rstIso = cleanResetIso(wk === "5h" ? bSub.live5hResetIso : bSub.live7dResetIso);
              const cycleExpired = isCycleExpired(rstIso, nowSec);
              const remRaw = wk === "5h" ? bSub.live5hRemainingPct : bSub.live7dRemainingPct;
              const baseKey = wk === "5h" ? "initialBaseline5hPct" : "initialBaseline7dPct";
              const googleUsed = !cycleExpired && remRaw !== undefined && remRaw !== null
                ? Math.max(0.0, 100.0 - Number(remRaw))
                : 0.0;

              if (rawVal === null || rawVal === "") {
                const prevRow = state.ledger.get(ledgerKey(accId, bk, wk));
                if (prevRow && !cycleExpired && Number(prevRow.spent_plan_pct || 0) > 0) {
                  state.sub[bk] = state.sub[bk] || {};
                  state.sub[bk][baseKey] = r4(Number(state.sub[bk][baseKey] || 0) + Number(prevRow.spent_plan_pct));
                }
                state.ledger.delete(ledgerKey(accId, bk, wk));
                stmts.push(db.prepare("DELETE FROM quota_ledger WHERE account_id = ? AND bucket = ? AND window_key = ?").bind(accId, bk, wk));
                applied[key] = null;
                continue;
              }
              const targetPct = Number(rawVal);
              if (!Number.isFinite(targetPct) || targetPct < 0 || targetPct > 100) {
                return jsonResponse(400, { error: `Invalid ${key}: must be 0..100` });
              }
              const targetR = r1(targetPct);
              upsertLedger(accId, bk, wk, targetR, cycleExpired ? "" : rstIso);
              applied[key] = targetR;

              if (rebalance) {
                const others = state.accounts.filter((a) => a.id !== accId && Boolean(a.enabled));
                if (others.length > 0 && googleUsed > 0.0) {
                  const remPool = Math.max(0.0, r1(googleUsed - targetR));
                  const prevWeights = others.map((o) => Number(state.ledger.get(ledgerKey(o.id, bk, wk))?.spent_plan_pct || 0.0));
                  const sumPrev = prevWeights.reduce((s, v) => s + v, 0.0);
                  const shareWeights = others.map((o) => Math.max(0.1, Number(o[shareCol] || 50.0)));
                  const sumShare = shareWeights.reduce((s, v) => s + v, 0.0);
                  let alloc = 0.0;
                  others.forEach((o, idx) => {
                    const oPct =
                      idx === others.length - 1
                        ? Math.max(0.0, r1(remPool - alloc))
                        : Math.max(0.0, r1(remPool * (sumPrev > 0 ? prevWeights[idx] / sumPrev : shareWeights[idx] / sumShare)));
                    alloc = r1(alloc + oPct);
                    upsertLedger(o.id, bk, wk, oPct, rstIso);
                    rebalanced[`${o.id}.${key}`] = oPct;
                  });
                  state.sub[bk] = state.sub[bk] || {};
                  state.sub[bk][baseKey] = 0.0;
                }
              } else {
                let sumUsers = 0.0;
                const rstTs = rstIso ? parseIsoTs(rstIso) : 0.0;
                for (const lr of state.ledger.values()) {
                  if (lr.bucket !== bk || lr.window_key !== wk) continue;
                  const lrRst = cleanResetIso(lr.cycle_reset_iso);
                  if (!rstIso || !lrRst || Math.abs(parseIsoTs(lrRst) - rstTs) <= 1800.0) {
                    sumUsers += Math.max(0.0, Number(lr.spent_plan_pct || 0.0));
                  }
                }
                state.sub[bk] = state.sub[bk] || {};
                state.sub[bk][baseKey] = r4(Math.max(0.0, googleUsed - sumUsers));
              }
            }

            stmts.push(
              db.prepare(
                `INSERT INTO settings(key, value_json, updated_at) VALUES ('subscription', ?, ?)
                 ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at`
              ).bind(JSON.stringify(state.sub), nowIso)
            );
            await db.batch(stmts);
            await logAudit(db, accId, "usage_manual_set", { applied, rebalanced });
            scheduleMirror(ctx, db, env, state);
            return jsonResponse(200, {
              ok: true,
              applied,
              rebalanced,
              account: buildAccountView(state, accRow, nowSec),
              overview: await buildAdminOverview(db, state, nowSec),
            });
          }

          if (parts.length === 7 && parts[5] === "devices") {
            const devId = decodeURIComponent(parts[6]);
            const devIdx = state.devices.findIndex((d) => d.account_id === accId && d.device_id === devId);
            if (devIdx < 0) return jsonResponse(404, { error: "Device not found" });
            const devRow = state.devices[devIdx];
            if (method === "PATCH") {
              const body = await readJsonBody(request);
              const updates = [];
              const vals = [];
              if ("deviceName" in body && String(body.deviceName || "").trim()) {
                devRow.device_name = String(body.deviceName).trim();
                updates.push("device_name = ?");
                vals.push(devRow.device_name);
              }
              if ("enabled" in body) {
                devRow.enabled = body.enabled ? 1 : 0;
                updates.push("enabled = ?");
                vals.push(devRow.enabled);
              }
              if (updates.length > 0) {
                vals.push(accId, devId);
                await db.prepare(`UPDATE account_devices SET ${updates.join(", ")} WHERE account_id = ? AND device_id = ?`).bind(...vals).run();
                await logAudit(db, accId, "device_updated", { deviceId: devId });
                scheduleMirror(ctx, db, env, state);
              }
              return jsonResponse(200, {
                ok: true,
                account: buildAccountView(state, accRow, Date.now() / 1000.0),
                overview: await buildAdminOverview(db, state),
              });
            }
            if (method === "DELETE") {
              state.devices.splice(devIdx, 1);
              await db.prepare("DELETE FROM account_devices WHERE account_id = ? AND device_id = ?").bind(accId, devId).run();
              await logAudit(db, accId, "device_deleted", { deviceId: devId });
              scheduleMirror(ctx, db, env, state);
              return jsonResponse(200, {
                ok: true,
                account: buildAccountView(state, accRow, Date.now() / 1000.0),
                overview: await buildAdminOverview(db, state),
              });
            }
          }

          if (parts.length === 5 && method === "PATCH") {
            const body = await readJsonBody(request);
            const updates = [];
            const vals = [];
            const addUpd = (col, val) => {
              updates.push(`${col} = ?`);
              vals.push(val);
            };
            if ("displayName" in body && String(body.displayName || "").trim()) {
              accRow.display_name = String(body.displayName).trim();
              addUpd("display_name", accRow.display_name);
            }
            if ("login" in body && normalizeLogin(body.login)) {
              const newLogin = normalizeLogin(body.login);
              if (state.accounts.some((a) => a.id !== accId && String(a.login || a.id).toLowerCase() === newLogin)) {
                return jsonResponse(409, { error: `Логин «${newLogin}» уже занят` });
              }
              accRow.login = newLogin;
              addUpd("login", newLogin);
              if (accRow.password_hash) {
                accRow.token_preview = `login:${newLogin}`;
                addUpd("token_preview", accRow.token_preview);
              }
            }
            if ("password" in body && String(body.password || "").length > 0) {
              const pw = String(body.password);
              if (pw.length < 4) return jsonResponse(400, { error: "Пароль должен быть минимум 4 символа" });
              const [salt, pwHash] = await hashSecret(pw);
              const sesTok = await deriveSessionToken(accId, salt, pwHash);
              const th = await sha256Hex(sesTok);
              accRow.password_salt = salt;
              accRow.password_hash = pwHash;
              accRow.token_hash = th;
              accRow.token_preview = `login:${accRow.login || accId}`;
              addUpd("password_salt", salt);
              addUpd("password_hash", pwHash);
              addUpd("token_hash", th);
              addUpd("token_preview", accRow.token_preview);
            }
            if ("email" in body) {
              accRow.email = String(body.email || "").trim();
              addUpd("email", accRow.email);
            }
            if ("enabled" in body) {
              accRow.enabled = body.enabled ? 1 : 0;
              addUpd("enabled", accRow.enabled);
            }
            for (const [jk, col] of [
              ["gemini5hPct", "gemini_5h_pct"],
              ["gemini7dPct", "gemini_7d_pct"],
              ["claude5hPct", "claude_5h_pct"],
              ["claude7dPct", "claude_7d_pct"],
            ]) {
              if (jk in body) {
                const v = Math.max(0.0, Math.min(100.0, Number(body[jk])));
                accRow[col] = v;
                addUpd(col, v);
              }
            }
            if ("enforcementMode" in body && ENFORCEMENT_MODES.includes(body.enforcementMode)) {
              accRow.enforcement_mode = body.enforcementMode;
              addUpd("enforcement_mode", accRow.enforcement_mode);
            }
            if ("warnPct1" in body) {
              accRow.warn_pct_1 = Math.max(1.0, Math.min(99.0, Number(body.warnPct1)));
              addUpd("warn_pct_1", accRow.warn_pct_1);
            }
            if ("warnPct2" in body) {
              accRow.warn_pct_2 = Math.max(1.0, Math.min(99.0, Number(body.warnPct2)));
              addUpd("warn_pct_2", accRow.warn_pct_2);
            }
            if ("blockHeavySubagents" in body) {
              accRow.block_heavy_subagents = body.blockHeavySubagents ? 1 : 0;
              addUpd("block_heavy_subagents", accRow.block_heavy_subagents);
            }
            if (updates.length > 0) {
              vals.push(accId);
              await db.prepare(`UPDATE accounts SET ${updates.join(", ")} WHERE id = ?`).bind(...vals).run();
              await logAudit(db, accId, "admin_update", { fields: updates.map((u) => u.split(" ")[0]) });
              scheduleMirror(ctx, db, env, state);
            }
            return jsonResponse(200, {
              ok: true,
              account: buildAccountView(state, accRow, Date.now() / 1000.0),
              overview: await buildAdminOverview(db, state),
            });
          }

          if (parts.length === 5 && method === "DELETE") {
            if (accRow.is_admin) return jsonResponse(400, { error: "Нельзя удалить администратора" });
            await db.prepare("DELETE FROM accounts WHERE id = ?").bind(accId).run();
            await logAudit(db, accId, "account_deleted", { displayName: accRow.display_name });
            const fresh = await loadState(db, true);
            scheduleMirror(ctx, db, env, fresh);
            return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db, fresh) });
          }
        }

        return jsonResponse(404, { error: `Not found: ${path}` });
      }

      return jsonResponse(404, { error: `Not found: ${path}` });
    } catch (err) {
      return jsonResponse(500, { error: String(err?.message || err) });
    }
  },
};
