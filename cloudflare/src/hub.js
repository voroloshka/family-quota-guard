/**
 * Family Quota Guard v5.0 ("Zero-Drift Edition")
 * Single-instance SQLite Durable Object Coordinator (`FamilyQuotaHub`).
 *
 * - Strictly 1 live coordinator globally => zero race conditions, zero isolate split-brain.
 * - Loads full state into RAM once on wake; serves reads from RAM (0 SQLite reads).
 * - Writes to embedded SQLite ONLY on meaningful changes (quota %, leases, accounts, settings).
 * - WebSocket Hibernation pushes live updates (< 200ms) with free outgoing messages.
 * - One-time seamless migration from legacy D1 (`LEGACY_DB`).
 */

import { DurableObject } from "cloudflare:workers";
import {
  APP_VERSION,
  ENFORCEMENT_MODES,
  POOL_KEYS,
  SUBSCRIPTION_PRESETS,
  buildAdminPayload,
  buildClientPayload,
  buildLegacyAccountView,
  buildPoolView,
  classifyBucket,
  createEmptyState,
  defaultBonuses,
  defaultMeta,
  defaultPools,
  defaultPoolState,
  distributeUnattributed,
  evaluatePolicyFor,
  expireIdlePools,
  isHeavyModel,
  normalizePluginUpdate,
  parseIsoTs,
  pickColor,
  r1,
  recordTurnEvent,
  resetPoolCycle,
  applyLsReportToPools,
  setAccountSpent,
  utcIso,
} from "./quota_engine.js";

const enc = new TextEncoder();
const INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";

function toHex(buf) {
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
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
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function randomHex(byteLen = 16) {
  const bytes = new Uint8Array(byteLen);
  crypto.getRandomValues(bytes);
  return toHex(bytes);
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

async function deriveInviteToken(accountId, inviteCode) {
  const mac = await hmacSha256Hex(inviteCode, `fqg_invite_v5:${accountId}`);
  return "fqg_inv_" + mac.slice(0, 40);
}

function normalizeInviteCode(raw) {
  const clean = String(raw || "")
    .toUpperCase()
    .replace(/[^A-Z0-9]/g, "");
  if (!clean) return "";
  const stripped = clean.startsWith("FQG") && clean.length >= 7 ? clean.slice(3) : clean;
  if (stripped.length !== 4) return clean;
  return `FQG-${stripped}`;
}

function generateInviteCode(existingCodes) {
  const taken = existingCodes instanceof Set ? existingCodes : new Set(existingCodes || []);
  for (let attempt = 0; attempt < 64; attempt++) {
    const bytes = new Uint8Array(4);
    crypto.getRandomValues(bytes);
    let body = "";
    for (let i = 0; i < 4; i++) body += INVITE_ALPHABET[bytes[i] % INVITE_ALPHABET.length];
    const code = `FQG-${body}`;
    if (!taken.has(code)) return code;
  }
  return `FQG-${randomHex(2).toUpperCase()}`;
}

function normalizeLogin(raw) {
  return String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._@-]+/g, "")
    .slice(0, 48);
}

function slugifyId(raw) {
  const s = String(raw || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return (s || "member").slice(0, 24);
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

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Account-Token, X-Admin-Token",
  "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
};

function jsonRes(status, payload) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...CORS_HEADERS,
    },
  });
}

async function readJsonBody(request) {
  const txt = await request.text();
  if (!txt || !txt.trim()) return {};
  const obj = JSON.parse(txt);
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
    throw new Error("JSON body must be an object");
  }
  return obj;
}

function extractToken(request, headerName, urlObj = null) {
  const direct = String(request.headers.get(headerName) || "").trim();
  if (direct) return direct;
  const auth = String(request.headers.get("Authorization") || "").trim();
  if (auth.toLowerCase().startsWith("bearer ")) return auth.slice(7).trim();
  if (urlObj) {
    const q = String(urlObj.searchParams.get("token") || "").trim();
    if (q) return q;
  }
  return "";
}

export class FamilyQuotaHub extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.ctx = ctx;
    this.env = env;
    this.sql = ctx.storage.sql;
    this.state = createEmptyState();
    this._lastPersistTs = 0;

    this.ctx.blockConcurrencyWhile(async () => {
      this._initSchema();
      this._loadFromSqlite();
      if (!this.state.meta.migratedV4 && this.env.LEGACY_DB) {
        await this._migrateFromLegacyD1();
      }
    });
  }

  _initSchema() {
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS kv_state (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        data_json TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS devices (
        device_key TEXT PRIMARY KEY,
        data_json TEXT NOT NULL
      );
    `);
  }

  _loadFromSqlite() {
    const st = createEmptyState();
    const kvRows = this.sql.exec("SELECT key, value_json FROM kv_state").toArray();
    for (const row of kvRows) {
      const val = parseJsonSafe(row.value_json, null);
      if (!val) continue;
      if (row.key === "meta") {
        st.meta = { ...defaultMeta(), ...val };
        st.meta.pluginUpdate = { ...defaultMeta().pluginUpdate, ...(val.pluginUpdate || {}) };
      } else if (row.key === "pools") {
        const dp = defaultPools();
        for (const pk of POOL_KEYS) {
          dp[pk] = { ...defaultPoolState(), ...(val[pk] || {}) };
          if (!dp[pk].spentByAccount || typeof dp[pk].spentByAccount !== "object") {
            dp[pk].spentByAccount = {};
          }
        }
        st.pools = dp;
      } else if (row.key === "leases") {
        st.leases = val;
      } else if (row.key === "audit") {
        st.audit = Array.isArray(val) ? val : [];
      }
    }

    const accRows = this.sql.exec("SELECT id, data_json FROM accounts").toArray();
    st.accounts = accRows
      .map((r) => parseJsonSafe(r.data_json, null))
      .filter((a) => a && a.id)
      .sort((a, b) => Number(Boolean(b.isAdmin)) - Number(Boolean(a.isAdmin)) || String(a.createdAt || "").localeCompare(String(b.createdAt || "")));

    const devRows = this.sql.exec("SELECT device_key, data_json FROM devices").toArray();
    st.devices = devRows
      .map((r) => parseJsonSafe(r.data_json, null))
      .filter((d) => d && d.accountId && d.deviceId);

    this.state = st;
  }

  _saveKv(key, value) {
    this.sql.exec(
      "INSERT INTO kv_state(key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
      key,
      JSON.stringify(value)
    );
  }

  _saveAccount(acc) {
    const clean = { ...acc };
    delete clean._dirty;
    this.sql.exec(
      "INSERT INTO accounts(id, data_json) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data_json = excluded.data_json",
      clean.id,
      JSON.stringify(clean)
    );
  }

  _saveDevice(dev) {
    const key = `${dev.accountId}|${dev.deviceId}`;
    this.sql.exec(
      "INSERT INTO devices(device_key, data_json) VALUES (?, ?) ON CONFLICT(device_key) DO UPDATE SET data_json = excluded.data_json",
      key,
      JSON.stringify(dev)
    );
  }

  _pushAudit(accountId, eventType, details = {}) {
    this.state.audit.push({
      ts: utcIso(),
      accountId: accountId || null,
      eventType,
      details,
    });
    if (this.state.audit.length > 60) {
      this.state.audit = this.state.audit.slice(-60);
    }
    this._saveKv("audit", this.state.audit);
  }

  _bumpRevAndSave({ meta = false, pools = false, leases = false, accounts = false } = {}) {
    this.state.meta.rev = Number(this.state.meta.rev || 1) + 1;
    this._saveKv("meta", this.state.meta);
    if (pools) this._saveKv("pools", this.state.pools);
    if (leases) this._saveKv("leases", this.state.leases);
    if (accounts) {
      for (const acc of this.state.accounts) {
        if (acc._dirty) {
          this._saveAccount(acc);
          delete acc._dirty;
        }
      }
    }
    this._lastPersistTs = Date.now() / 1000.0;
  }

  async _migrateFromLegacyD1() {
    const db = this.env.LEGACY_DB;
    try {
      const [settingsRes, accRes, devRes, ledgerRes] = await db.batch([
        db.prepare("SELECT key, value_json FROM settings"),
        db.prepare("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC"),
        db.prepare("SELECT * FROM account_devices ORDER BY last_seen_at DESC"),
        db.prepare("SELECT * FROM quota_ledger"),
      ]);

      const settingsMap = {};
      for (const row of settingsRes.results || []) {
        settingsMap[row.key] = parseJsonSafe(row.value_json, {});
      }
      const sub = settingsMap.subscription || {};
      const defaults = settingsMap.defaults || {};
      const cluster = settingsMap.cluster || {};

      this.state.meta.plan = String(sub.plan || "ultra_5x");
      this.state.meta.planLabel = String(
        sub.planLabel || SUBSCRIPTION_PRESETS[this.state.meta.plan]?.label || "Google AI Ultra (5x)"
      );
      this.state.meta.primaryGoogleEmail = String(sub.primaryGoogleEmail || "").trim().toLowerCase();
      this.state.meta.defaultEnforcementMode = ENFORCEMENT_MODES.includes(defaults.defaultEnforcementMode)
        ? defaults.defaultEnforcementMode
        : "hard_block";
      this.state.meta.warnPct1 = Number(defaults.warnPct1 ?? 80);
      this.state.meta.warnPct2 = Number(defaults.warnPct2 ?? 95);
      this.state.meta.blockHeavySubagents = defaults.blockHeavySubagents !== false;
      this.state.meta.offlineBehavior = String(defaults.offlineBehavior || "use_cache");
      if (cluster.pluginUpdate && typeof cluster.pluginUpdate === "object") {
        this.state.meta.pluginUpdate = {
          ...defaultMeta().pluginUpdate,
          ...cluster.pluginUpdate,
        };
      }

      const takenCodes = new Set();
      const existingAccs = accRes.results || [];
      this.state.accounts = [];
      for (let i = 0; i < existingAccs.length; i++) {
        const r = existingAccs[i];
        const inviteCode = generateInviteCode(takenCodes);
        takenCodes.add(inviteCode);
        const invToken = await deriveInviteToken(String(r.id), inviteCode);
        const invHash = await sha256Hex(invToken);
        const acc = {
          id: String(r.id),
          login: normalizeLogin(r.login || r.id),
          displayName: String(r.display_name || r.id),
          color: pickColor(i),
          isAdmin: Boolean(r.is_admin),
          enabled: r.enabled !== 0,
          passwordSalt: String(r.password_salt || ""),
          passwordHash: String(r.password_hash || ""),
          tokenHash: String(r.token_hash || ""),
          inviteCode,
          inviteTokenHash: invHash,
          enforcementMode: ENFORCEMENT_MODES.includes(r.enforcement_mode) ? r.enforcement_mode : "warn_only",
          warnPct1: Number(r.warn_pct_1 ?? 80),
          warnPct2: Number(r.warn_pct_2 ?? 95),
          blockHeavySubagents: r.block_heavy_subagents !== 0,
          gemini5hPct: Number(r.gemini_5h_pct ?? 50),
          gemini7dPct: Number(r.gemini_7d_pct ?? 50),
          claude5hPct: Number(r.claude_5h_pct ?? 50),
          claude7dPct: Number(r.claude_7d_pct ?? 50),
          bonuses: defaultBonuses(),
          lastSeenAt: r.last_seen_at || null,
          lastHostname: String(r.last_hostname || ""),
          lastModel: String(r.last_model || ""),
          createdAt: String(r.created_at || utcIso()),
        };
        this.state.accounts.push(acc);
        this._saveAccount(acc);
      }

      const accIds = new Set(this.state.accounts.map((a) => a.id));
      this.state.devices = [];
      for (const d of devRes.results || []) {
        const aid = String(d.account_id || "");
        if (!accIds.has(aid)) continue;
        const dev = {
          deviceId: String(d.device_id),
          accountId: aid,
          deviceName: String(d.device_name || d.hostname || d.device_id),
          hostname: String(d.hostname || ""),
          platform: String(d.platform || ""),
          pluginVersion: String(d.plugin_version || ""),
          enabled: d.enabled !== 0,
          lastSeenAt: d.last_seen_at || null,
          lastModel: String(d.last_model || ""),
        };
        this.state.devices.push(dev);
        this._saveDevice(dev);
      }

      // Migrate live pool snapshots if not expired
      const nowSec = Date.now() / 1000.0;
      const pools = defaultPools();
      const mapLegacyPool = (bSub, pk, remKey, rstKey, updKey) => {
        if (!bSub || typeof bSub !== "object") return;
        const rem = bSub[remKey];
        const rst = bSub[rstKey] || null;
        if (rem === undefined || rem === null) return;
        if (rst && parseIsoTs(rst) > 0 && parseIsoTs(rst) <= nowSec) return;
        const remClean = Math.max(0, Math.min(100, Number(rem)));
        pools[pk].googleRemainingPct = Math.round(remClean * 100) / 100;
        pools[pk].googleUsedPct = Math.round((100 - pools[pk].googleRemainingPct) * 100) / 100;
        pools[pk].resetIso = rst;
        pools[pk].updatedAt = bSub[updKey] || utcIso(nowSec);
        pools[pk].updatedTs = parseIsoTs(pools[pk].updatedAt) || nowSec;
        pools[pk].sourceKind = "migrated_v4";
      };
      mapLegacyPool(sub.gemini, "gemini_5h", "live5hRemainingPct", "live5hResetIso", "live5hUpdatedAt");
      mapLegacyPool(sub.gemini, "gemini_7d", "live7dRemainingPct", "live7dResetIso", "live7dUpdatedAt");
      mapLegacyPool(sub.claudeGpt, "claudeGpt_5h", "live5hRemainingPct", "live5hResetIso", "live5hUpdatedAt");
      mapLegacyPool(sub.claudeGpt, "claudeGpt_7d", "live7dRemainingPct", "live7dResetIso", "live7dUpdatedAt");

      for (const lr of ledgerRes.results || []) {
        const aid = String(lr.account_id || "");
        const pk = `${lr.bucket === "claudeGpt" ? "claudeGpt" : "gemini"}_${lr.window_key === "7d" ? "7d" : "5h"}`;
        if (!accIds.has(aid) || pools[pk].googleRemainingPct === null) continue;
        const poolRst = pools[pk].resetIso ? parseIsoTs(pools[pk].resetIso) : 0;
        const lrRst = lr.cycle_reset_iso ? parseIsoTs(lr.cycle_reset_iso) : 0;
        if (poolRst > 0 && lrRst > 0 && Math.abs(poolRst - lrRst) > 1800) continue;
        const spent = Math.max(0, Math.round(Number(lr.spent_plan_pct || 0) * 100) / 100);
        if (spent > 0) pools[pk].spentByAccount[aid] = spent;
      }

      // Clamp migrated spent within googleUsedPct
      for (const pk of POOL_KEYS) {
        const p = pools[pk];
        const sum = Object.values(p.spentByAccount).reduce((s, v) => s + Number(v || 0), 0);
        if (sum > p.googleUsedPct && sum > 0) {
          const ratio = p.googleUsedPct / sum;
          for (const k of Object.keys(p.spentByAccount)) {
            p.spentByAccount[k] = Math.round(p.spentByAccount[k] * ratio * 100) / 100;
          }
        }
      }

      this.state.pools = pools;
      this.state.meta.migratedV4 = true;
      this._saveKv("pools", this.state.pools);
      this._saveKv("meta", this.state.meta);
      this._pushAudit("system", "migrated_from_d1_v4", {
        accounts: this.state.accounts.length,
        devices: this.state.devices.length,
      });
    } catch (err) {
      // Do not crash hub boot if D1 table is empty/missing; still mark attempted only if actually migrated
      this._pushAudit("system", "d1_migration_error", {
        error: String(err?.message || err).slice(0, 180),
      });
    }
  }

  async _authenticateAccount(token) {
    const clean = String(token || "").trim();
    if (!clean) return null;
    const th = await sha256Hex(clean);
    for (const acc of this.state.accounts) {
      if (acc.tokenHash && timingSafeEqualStr(th, acc.tokenHash)) return acc;
      if (acc.inviteTokenHash && timingSafeEqualStr(th, acc.inviteTokenHash)) return acc;
    }
    return null;
  }

  async _verifyAdmin(cred) {
    const clean = String(cred || "").trim();
    if (!clean) return { ok: false, isMaster: false, account: null };
    const envTok = String(this.env.QUOTA_ADMIN_TOKEN || "").trim();
    if (envTok) {
      const [h1, h2] = await Promise.all([sha256Hex(clean), sha256Hex(envTok)]);
      if (timingSafeEqualStr(h1, h2)) {
        return { ok: true, isMaster: true, account: this.state.accounts.find((a) => a.isAdmin) || null };
      }
    }
    const acc = await this._authenticateAccount(clean);
    if (acc && acc.isAdmin && acc.enabled) {
      return { ok: true, isMaster: false, account: acc };
    }
    return { ok: false, isMaster: false, account: null };
  }

  _upsertDevice(acc, body, nowSec, nowIso) {
    const devId = String(body.deviceId || "").trim() || `legacy_${String(body.hostname || "default").toLowerCase()}`;
    const hostname = String(body.hostname || "").trim();
    const dname = String(body.deviceName || hostname || devId).trim();
    const platform = String(body.platform || "").trim();
    const pluginVersion = String(body.pluginVersion || APP_VERSION).trim();
    const modelName = String(body.modelName || "").trim();

    let dirty = false;
    let dev = this.state.devices.find((d) => d.accountId === acc.id && d.deviceId === devId);
    if (!dev) {
      dev = {
        deviceId: devId,
        accountId: acc.id,
        deviceName: dname,
        hostname,
        platform,
        pluginVersion,
        enabled: true,
        lastSeenAt: nowIso,
        lastModel: modelName,
      };
      this.state.devices.push(dev);
      this._saveDevice(dev);
      dirty = true;
    } else {
      const prevTs = dev.lastSeenAt ? parseIsoTs(dev.lastSeenAt) : 0;
      const metaChanged =
        (hostname && hostname !== dev.hostname) ||
        (dname && dname !== dev.deviceName) ||
        (pluginVersion && pluginVersion !== dev.pluginVersion) ||
        (modelName && modelName !== dev.lastModel);
      if (metaChanged || nowSec - prevTs >= 60.0) {
        if (hostname) dev.hostname = hostname;
        if (dname) dev.deviceName = dname;
        if (platform) dev.platform = platform;
        if (pluginVersion) dev.pluginVersion = pluginVersion;
        if (modelName) dev.lastModel = modelName;
        dev.lastSeenAt = nowIso;
        this._saveDevice(dev);
        dirty = true;
      }
    }

    const accPrevTs = acc.lastSeenAt ? parseIsoTs(acc.lastSeenAt) : 0;
    if (nowSec - accPrevTs >= 60.0 || (modelName && modelName !== acc.lastModel)) {
      acc.lastSeenAt = nowIso;
      if (hostname) acc.lastHostname = hostname;
      if (modelName) acc.lastModel = modelName;
      this._saveAccount(acc);
      dirty = true;
    }

    return { dev, dirty };
  }

  _processClientSync(acc, body, nowSec = null) {
    const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
    const curIso = utcIso(curNow);
    const { dev, dirty: devDirty } = this._upsertDevice(acc, body, curNow, curIso);

    let leasesChanged = false;
    if (Array.isArray(body.turnEvents)) {
      for (const evt of body.turnEvents) {
        if (recordTurnEvent(this.state, acc.id, { ...evt, deviceId: dev.deviceId, deviceName: dev.deviceName }, curNow)) {
          leasesChanged = true;
        }
      }
    } else if (body.turnEvent && typeof body.turnEvent === "object") {
      if (recordTurnEvent(this.state, acc.id, { ...body.turnEvent, deviceId: dev.deviceId, deviceName: dev.deviceName }, curNow)) {
        leasesChanged = true;
      }
    }

    let lsRes = { applied: false, mutated: false, foreignEmail: false, resets: [], deltas: [] };
    if (body.lsSnapshot && typeof body.lsSnapshot === "object") {
      const hintBucket = body.activeBucket || (body.modelName ? classifyBucket(body.modelName) : "");
      const activeHint = (body.isTurnSync || body.modelName) && hintBucket
        ? { accountId: acc.id, bucket: hintBucket, modelName: String(body.modelName || "") }
        : null;
      lsRes = applyLsReportToPools(
        this.state,
        acc.id,
        dev,
        Boolean(acc.isAdmin),
        body.lsSnapshot,
        {
          nowSec: curNow,
          forceCalibrate: Boolean(body.forceCalibrate),
          activeHint,
        }
      );
    } else if (expireIdlePools(this.state, curNow)) {
      lsRes.mutated = true;
    }

    const anyMutated = lsRes.mutated || leasesChanged;
    if (anyMutated) {
      this._bumpRevAndSave({
        pools: lsRes.mutated,
        leases: leasesChanged,
        accounts: true,
      });
    } else if (devDirty) {
      this._bumpRevAndSave({ meta: false });
    }

    return { dev, lsRes, mutated: anyMutated, devDirty };
  }

  _broadcastState() {
    const sockets = this.ctx.getWebSockets();
    if (!sockets || sockets.length === 0) return;
    const nowSec = Date.now() / 1000.0;
    let adminPayloadStr = null;
    const clientPayloadCache = new Map();

    for (const ws of sockets) {
      try {
        const meta = ws.deserializeAttachment() || {};
        if (meta.role === "admin" && meta.isAdmin) {
          if (adminPayloadStr === null) {
            adminPayloadStr = JSON.stringify({
              type: "admin_overview",
              ...buildAdminPayload(this.state, nowSec),
            });
          }
          ws.send(adminPayloadStr);
        } else if (meta.accountId) {
          let cached = clientPayloadCache.get(meta.accountId);
          if (!cached) {
            const acc = this.state.accounts.find((a) => a.id === meta.accountId);
            if (!acc) continue;
            cached = JSON.stringify({
              type: "state",
              ...buildClientPayload(this.state, acc, nowSec),
            });
            clientPayloadCache.set(meta.accountId, cached);
          }
          ws.send(cached);
        }
      } catch {
        // Ignore dead sockets; DO runtime cleans them up
      }
    }
  }

  async _handleWsUpgrade(request, url) {
    const upgradeHeader = String(request.headers.get("Upgrade") || "").toLowerCase();
    if (upgradeHeader !== "websocket") {
      return jsonRes(426, { error: "Expected WebSocket upgrade" });
    }

    const roleReq = String(url.searchParams.get("role") || "client").toLowerCase();
    const tok = extractToken(request, "X-Account-Token", url) || extractToken(request, "X-Admin-Token", url);
    if (!tok) return jsonRes(401, { error: "Missing auth token" });

    let attachment = null;
    if (roleReq === "admin") {
      const adm = await this._verifyAdmin(tok);
      if (!adm.ok) return jsonRes(401, { error: "Admin auth required" });
      attachment = {
        role: "admin",
        isAdmin: true,
        isMaster: adm.isMaster,
        accountId: adm.account?.id || "admin",
        deviceId: String(url.searchParams.get("deviceId") || "web"),
      };
    } else {
      const acc = await this._authenticateAccount(tok);
      if (!acc) return jsonRes(401, { error: "Invalid session token" });
      attachment = {
        role: "client",
        isAdmin: Boolean(acc.isAdmin),
        isMaster: false,
        accountId: acc.id,
        deviceId: String(url.searchParams.get("deviceId") || ""),
      };
    }

    const pair = new WebSocketPair();
    const [clientWs, serverWs] = Object.values(pair);
    this.ctx.acceptWebSocket(serverWs);
    serverWs.serializeAttachment(attachment);

    // Push immediate current state right on connect
    try {
      const nowSec = Date.now() / 1000.0;
      expireIdlePools(this.state, nowSec);
      if (attachment.role === "admin") {
        serverWs.send(JSON.stringify({ type: "admin_overview", ...buildAdminPayload(this.state, nowSec) }));
      } else {
        const acc = this.state.accounts.find((a) => a.id === attachment.accountId);
        if (acc) {
          serverWs.send(JSON.stringify({ type: "state", ...buildClientPayload(this.state, acc, nowSec) }));
        }
      }
    } catch {
      // Ignore send race
    }

    return new Response(null, { status: 101, webSocket: clientWs });
  }

  async webSocketMessage(ws, message) {
    let msg;
    try {
      msg = typeof message === "string" ? JSON.parse(message) : JSON.parse(new TextDecoder().decode(message));
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;
    const meta = ws.deserializeAttachment() || {};
    const type = String(msg.type || "");
    const nowSec = Date.now() / 1000.0;

    if (type === "ping") {
      try {
        ws.send(JSON.stringify({ type: "pong", rev: this.state.meta.rev, ts: nowSec }));
      } catch {}
      return;
    }

    if (type === "request_state") {
      try {
        if (meta.role === "admin" && meta.isAdmin) {
          ws.send(JSON.stringify({ type: "admin_overview", ...buildAdminPayload(this.state, nowSec) }));
        } else {
          const acc = this.state.accounts.find((a) => a.id === meta.accountId);
          if (acc) ws.send(JSON.stringify({ type: "state", ...buildClientPayload(this.state, acc, nowSec) }));
        }
      } catch {}
      return;
    }

    if ((type === "sync" || type === "turn") && meta.accountId) {
      const acc = this.state.accounts.find((a) => a.id === meta.accountId);
      if (!acc) {
        try {
          ws.send(JSON.stringify({ type: "auth_error", error: "Account not found" }));
          ws.close(1008, "auth_error");
        } catch {}
        return;
      }
      const { lsRes, mutated, devDirty } = this._processClientSync(acc, msg, nowSec);
      const clientPayload = buildClientPayload(this.state, acc, nowSec);
      try {
        ws.send(
          JSON.stringify({
            type: "ack",
            reqId: msg.reqId || null,
            applied: lsRes.applied,
            foreignEmail: lsRes.foreignEmail,
            rev: this.state.meta.rev,
            state: clientPayload,
          })
        );
      } catch {}
      if (mutated || devDirty) {
        this._broadcastState();
      }
    }
  }

  async webSocketClose(ws, code, reason) {
    try {
      ws.close(code, reason);
    } catch {}
  }

  async webSocketError() {}

  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";
    const method = request.method.toUpperCase();

    if (method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    if (path === "/api/v5/ws") {
      return this._handleWsUpgrade(request, url);
    }

    // -----------------------------------------------------------------------
    // Health
    // -----------------------------------------------------------------------
    if (method === "GET" && (path === "/api/v5/health" || path === "/api/v1/health")) {
      return jsonRes(200, {
        ok: true,
        version: APP_VERSION,
        runtime: "cloudflare-workers",
        engine: "durable-object-sqlite",
        plan: this.state.meta.plan,
        planLabel: this.state.meta.planLabel,
        migratedV4: Boolean(this.state.meta.migratedV4),
        rev: this.state.meta.rev,
        accountsCount: this.state.accounts.length,
        connectedSockets: this.ctx.getWebSockets().length,
        time: utcIso(),
      });
    }

    // -----------------------------------------------------------------------
    // Auth Status & Login (Invite Code OR Login+Password)
    // -----------------------------------------------------------------------
    if (method === "GET" && (path === "/api/v5/auth/status" || path === "/api/v1/auth/status")) {
      return jsonRes(200, {
        ok: true,
        version: APP_VERSION,
        needsAdminSetup: this.state.accounts.length === 0,
      });
    }

    if (method === "POST" && (path === "/api/v5/auth/login" || path === "/api/v1/auth/login")) {
      let body;
      try {
        body = await readJsonBody(request);
      } catch (e) {
        return jsonRes(400, { error: `Invalid JSON: ${e.message}` });
      }

      const rawInvite = String(body.inviteCode || body.code || "").trim();
      const nowSec = Date.now() / 1000.0;

      if (rawInvite) {
        const normCode = normalizeInviteCode(rawInvite);
        const acc = this.state.accounts.find(
          (a) => a.inviteCode && normalizeInviteCode(a.inviteCode) === normCode
        );
        if (!acc) return jsonRes(401, { error: "Неверный код приглашения" });
        const sessionToken = await deriveInviteToken(acc.id, acc.inviteCode);
        const expectedHash = await sha256Hex(sessionToken);
        if (acc.inviteTokenHash !== expectedHash) {
          acc.inviteTokenHash = expectedHash;
          this._saveAccount(acc);
        }
        const out = {
          ok: true,
          sessionToken,
          login: acc.login,
          displayName: acc.displayName,
          isAdmin: Boolean(acc.isAdmin),
          ...buildClientPayload(this.state, acc, nowSec),
        };
        if (acc.isAdmin) out.overview = buildAdminPayload(this.state, nowSec);
        return jsonRes(200, out);
      }

      const login = normalizeLogin(body.login);
      const password = String(body.password || "");
      if (!login || !password) {
        return jsonRes(400, { error: "Введите код приглашения или логин и пароль" });
      }
      const acc = this.state.accounts.find((a) => String(a.login || a.id).toLowerCase() === login);
      if (!acc) return jsonRes(401, { error: "Неверный логин или пароль" });
      if (!acc.passwordHash || !acc.passwordSalt) {
        return jsonRes(401, { error: "Пароль не задан — войдите по коду приглашения" });
      }
      const valid = await verifySecret(password, acc.passwordSalt, acc.passwordHash);
      if (!valid) return jsonRes(401, { error: "Неверный логин или пароль" });

      const sessionToken = await deriveSessionToken(acc.id, acc.passwordSalt, acc.passwordHash);
      const th = await sha256Hex(sessionToken);
      if (acc.tokenHash !== th) {
        acc.tokenHash = th;
        this._saveAccount(acc);
      }
      const out = {
        ok: true,
        sessionToken,
        login: acc.login,
        displayName: acc.displayName,
        isAdmin: Boolean(acc.isAdmin),
        ...buildClientPayload(this.state, acc, nowSec),
      };
      if (acc.isAdmin) out.overview = buildAdminPayload(this.state, nowSec);
      return jsonRes(200, out);
    }

    // -----------------------------------------------------------------------
    // Client Routes (v5 + legacy v4.1 compat shim)
    // -----------------------------------------------------------------------
    if (path.startsWith("/api/v5/client/") || path.startsWith("/api/v1/client/")) {
      const tok = extractToken(request, "X-Account-Token", url);
      const acc = await this._authenticateAccount(tok);
      if (!acc) {
        return jsonRes(401, { error: "Требуется повторный вход (недействительная сессия)" });
      }
      const nowSec = Date.now() / 1000.0;

      if (method === "GET" && (path === "/api/v5/client/status" || path === "/api/v1/client/status")) {
        if (expireIdlePools(this.state, nowSec)) this._bumpRevAndSave({ pools: true });
        if (path.startsWith("/api/v1/")) {
          return jsonRes(200, {
            ok: true,
            account: buildLegacyAccountView(this.state, acc, nowSec),
            redirectServerUrl: "",
            backupServerUrl: "",
          });
        }
        return jsonRes(200, buildClientPayload(this.state, acc, nowSec));
      }

      if (method === "POST" && (path === "/api/v5/client/sync" || path === "/api/v1/client/sync" || path === "/api/v1/client/check")) {
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonRes(400, { error: `Invalid JSON: ${e.message}` });
        }
        const { lsRes, mutated, devDirty } = this._processClientSync(acc, body, nowSec);
        if (mutated || devDirty) this._broadcastState();

        if (path.startsWith("/api/v1/")) {
          const modelName = String(body.modelName || "");
          const bucket = classifyBucket(modelName);
          const decision = evaluatePolicyFor(
            this.state,
            acc,
            bucket,
            isHeavyModel(modelName),
            Boolean(body.isSubagentHeavy),
            nowSec
          );
          return jsonRes(200, {
            ok: true,
            account: buildLegacyAccountView(this.state, acc, nowSec),
            decision,
            pluginUpdate: this.state.meta.pluginUpdate || {},
            redirectServerUrl: "",
            backupServerUrl: "",
          });
        }

        return jsonRes(200, {
          ...buildClientPayload(this.state, acc, nowSec),
          applied: lsRes.applied,
          foreignEmail: lsRes.foreignEmail,
          syncReason: lsRes.reason,
        });
      }
    }

    // -----------------------------------------------------------------------
    // Admin Routes (v5 + legacy v4.1 overview read shim)
    // -----------------------------------------------------------------------
    if (path.startsWith("/api/v5/admin/") || path.startsWith("/api/v1/admin/")) {
      const cred = extractToken(request, "X-Admin-Token", url);
      const adm = await this._verifyAdmin(cred);
      if (!adm.ok) return jsonRes(401, { error: "Требуется авторизация администратора" });
      const nowSec = Date.now() / 1000.0;

      if (method === "GET" && (path === "/api/v5/admin/overview" || path === "/api/v1/admin/overview")) {
        if (expireIdlePools(this.state, nowSec)) {
          this._bumpRevAndSave({ pools: true });
          this._broadcastState();
        }
        return jsonRes(200, buildAdminPayload(this.state, nowSec));
      }

      if (method === "POST" && path === "/api/v5/admin/accounts") {
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonRes(400, { error: `Invalid JSON: ${e.message}` });
        }

        const existingId = String(body.id || "").trim();
        let acc = existingId ? this.state.accounts.find((a) => a.id === existingId) : null;
        const isNew = !acc;

        if (isNew) {
          const baseLogin = normalizeLogin(body.login || body.displayName || "member");
          if (!baseLogin) return jsonRes(400, { error: "Укажите имя или логин" });
          if (this.state.accounts.some((a) => a.login === baseLogin)) {
            return jsonRes(409, { error: `Логин «${baseLogin}» уже занят` });
          }
          let id = slugifyId(body.id || baseLogin);
          let suffix = 2;
          while (this.state.accounts.some((a) => a.id === id)) {
            id = `${slugifyId(baseLogin).slice(0, 20)}-${suffix++}`;
          }
          const takenCodes = new Set(this.state.accounts.map((a) => a.inviteCode).filter(Boolean));
          const inviteCode = generateInviteCode(takenCodes);
          const invTok = await deriveInviteToken(id, inviteCode);
          let salt = "";
          let pwHash = "";
          let tokHash = await sha256Hex("unused_" + randomHex(12));
          if (body.password && String(body.password).length >= 4) {
            [salt, pwHash] = await hashSecret(String(body.password));
            tokHash = await sha256Hex(await deriveSessionToken(id, salt, pwHash));
          }
          acc = {
            id,
            login: baseLogin,
            displayName: String(body.displayName || baseLogin).trim().slice(0, 40),
            color: String(body.color || pickColor(this.state.accounts.length)),
            isAdmin: Boolean(body.isAdmin),
            enabled: body.enabled !== false,
            passwordSalt: salt,
            passwordHash: pwHash,
            tokenHash: tokHash,
            inviteCode,
            inviteTokenHash: await sha256Hex(invTok),
            enforcementMode: ENFORCEMENT_MODES.includes(body.enforcementMode)
              ? body.enforcementMode
              : this.state.meta.defaultEnforcementMode || "hard_block",
            warnPct1: Number(body.warnPct1 ?? this.state.meta.warnPct1 ?? 80),
            warnPct2: Number(body.warnPct2 ?? this.state.meta.warnPct2 ?? 95),
            blockHeavySubagents: body.blockHeavySubagents !== false,
            gemini5hPct: Math.max(0, Math.min(100, Number(body.gemini5hPct ?? 50))),
            gemini7dPct: Math.max(0, Math.min(100, Number(body.gemini7dPct ?? 50))),
            claude5hPct: Math.max(0, Math.min(100, Number(body.claude5hPct ?? 50))),
            claude7dPct: Math.max(0, Math.min(100, Number(body.claude7dPct ?? 50))),
            bonuses: defaultBonuses(),
            lastSeenAt: null,
            lastHostname: "",
            lastModel: "",
            createdAt: utcIso(nowSec),
          };
          this.state.accounts.push(acc);
          this._saveAccount(acc);
          this._pushAudit(adm.account?.id || "admin", "account_created", { id: acc.id, login: acc.login });
        } else {
          if ("displayName" in body) acc.displayName = String(body.displayName || acc.displayName).trim().slice(0, 40);
          if ("color" in body && /^#[0-9a-fA-F]{6}$/.test(String(body.color))) acc.color = String(body.color);
          if ("enabled" in body) acc.enabled = Boolean(body.enabled);
          if ("isAdmin" in body) acc.isAdmin = Boolean(body.isAdmin);
          if ("enforcementMode" in body && ENFORCEMENT_MODES.includes(body.enforcementMode)) {
            acc.enforcementMode = body.enforcementMode;
          }
          if ("warnPct1" in body) acc.warnPct1 = Math.max(10, Math.min(99, Number(body.warnPct1)));
          if ("warnPct2" in body) acc.warnPct2 = Math.max(10, Math.min(100, Number(body.warnPct2)));
          if ("blockHeavySubagents" in body) acc.blockHeavySubagents = Boolean(body.blockHeavySubagents);
          for (const [k, field] of [
            ["gemini5hPct", "gemini5hPct"],
            ["gemini7dPct", "gemini7dPct"],
            ["claude5hPct", "claude5hPct"],
            ["claude7dPct", "claude7dPct"],
          ]) {
            if (k in body) acc[field] = Math.max(0, Math.min(100, r1(Number(body[k]))));
          }
          if (body.bonusAdd && typeof body.bonusAdd === "object") {
            const pk = String(body.bonusAdd.poolKey || "");
            const delta = Number(body.bonusAdd.pct || 0);
            if (POOL_KEYS.includes(pk) && Number.isFinite(delta)) {
              acc.bonuses = { ...defaultBonuses(), ...(acc.bonuses || {}) };
              acc.bonuses[pk] = Math.max(0, r1(Number(acc.bonuses[pk] || 0) + delta));
            }
          }
          if (body.bonuses && typeof body.bonuses === "object") {
            acc.bonuses = { ...defaultBonuses(), ...(acc.bonuses || {}) };
            for (const pk of POOL_KEYS) {
              if (pk in body.bonuses) acc.bonuses[pk] = Math.max(0, r1(Number(body.bonuses[pk] || 0)));
            }
          }
          if (body.password && String(body.password).length >= 4) {
            const [salt, pwHash] = await hashSecret(String(body.password));
            acc.passwordSalt = salt;
            acc.passwordHash = pwHash;
            acc.tokenHash = await sha256Hex(await deriveSessionToken(acc.id, salt, pwHash));
          }
          if (body.regenerateInvite) {
            const taken = new Set(this.state.accounts.filter((a) => a.id !== acc.id).map((a) => a.inviteCode));
            acc.inviteCode = generateInviteCode(taken);
            acc.inviteTokenHash = await sha256Hex(await deriveInviteToken(acc.id, acc.inviteCode));
          }
          this._saveAccount(acc);
          this._pushAudit(adm.account?.id || "admin", "account_updated", { id: acc.id });
        }

        this._bumpRevAndSave({ meta: true });
        this._broadcastState();
        return jsonRes(isNew ? 201 : 200, {
          ok: true,
          account: buildAdminPayload(this.state, nowSec).accounts.find((a) => a.id === acc.id),
          overview: buildAdminPayload(this.state, nowSec),
        });
      }

      if (method === "POST" && path === "/api/v5/admin/equalize") {
        const enabled = this.state.accounts.filter((a) => a.enabled);
        if (enabled.length === 0) return jsonRes(400, { error: "Нет активных участников" });
        const even = Math.floor((1000 / enabled.length)) / 10;
        enabled.forEach((acc, idx) => {
          const share = idx === enabled.length - 1 ? r1(100 - even * (enabled.length - 1)) : even;
          acc.gemini5hPct = share;
          acc.gemini7dPct = share;
          acc.claude5hPct = share;
          acc.claude7dPct = share;
          this._saveAccount(acc);
        });
        this._pushAudit(adm.account?.id || "admin", "shares_equalized", { count: enabled.length });
        this._bumpRevAndSave({ meta: true });
        this._broadcastState();
        return jsonRes(200, { ok: true, overview: buildAdminPayload(this.state, nowSec) });
      }

      if (method === "DELETE" && path.startsWith("/api/v5/admin/accounts/")) {
        const targetId = decodeURIComponent(path.split("/").pop() || "");
        const idx = this.state.accounts.findIndex((a) => a.id === targetId);
        if (idx === -1) return jsonRes(404, { error: "Участник не найден" });
        const target = this.state.accounts[idx];
        if (target.isAdmin && this.state.accounts.filter((a) => a.isAdmin).length <= 1) {
          return jsonRes(400, { error: "Нельзя удалить единственного администратора" });
        }
        this.state.accounts.splice(idx, 1);
        this.sql.exec("DELETE FROM accounts WHERE id = ?", targetId);
        this.state.devices = this.state.devices.filter((d) => d.accountId !== targetId);
        this.sql.exec("DELETE FROM devices WHERE device_key LIKE ?", `${targetId}|%`);
        for (const pk of POOL_KEYS) delete this.state.pools[pk].spentByAccount[targetId];
        this._pushAudit(adm.account?.id || "admin", "account_deleted", { id: targetId });
        this._bumpRevAndSave({ pools: true });
        this._broadcastState();
        return jsonRes(200, { ok: true, overview: buildAdminPayload(this.state, nowSec) });
      }

      if (method === "POST" && path === "/api/v5/admin/distribute") {
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonRes(400, { error: `Invalid JSON: ${e.message}` });
        }
        try {
          const action = String(body.action || "distribute");
          let result;
          if (action === "set_spent") {
            result = setAccountSpent(this.state, {
              poolKey: String(body.poolKey || ""),
              accountId: String(body.accountId || ""),
              spentPct: body.spentPct,
            });
            this._pushAudit(adm.account?.id || "admin", "manual_set_spent", result);
          } else if (action === "reset_pool") {
            result = resetPoolCycle(this.state, String(body.poolKey || ""), Boolean(body.hardReset));
            this._pushAudit(adm.account?.id || "admin", "pool_reset", result);
          } else {
            result = distributeUnattributed(this.state, {
              poolKey: String(body.poolKey || ""),
              mode: String(body.mode || "even"),
              targetAccountId: String(body.targetAccountId || ""),
              amountPct: body.amountPct,
            });
            this._pushAudit(adm.account?.id || "admin", "unattributed_distributed", {
              poolKey: body.poolKey,
              mode: body.mode,
              ...result,
            });
          }
          this._bumpRevAndSave({ pools: true, accounts: true });
          this._broadcastState();
          return jsonRes(200, {
            ok: true,
            result,
            pool: buildPoolView(this.state, String(body.poolKey || "gemini_5h"), nowSec),
            overview: buildAdminPayload(this.state, nowSec),
          });
        } catch (err) {
          return jsonRes(400, { error: String(err?.message || err) });
        }
      }

      if (method === "PATCH" && path === "/api/v5/admin/settings") {
        let body;
        try {
          body = await readJsonBody(request);
        } catch (e) {
          return jsonRes(400, { error: `Invalid JSON: ${e.message}` });
        }
        try {
          if ("plan" in body) {
            const p = String(body.plan || "ultra_5x");
            this.state.meta.plan = p;
            this.state.meta.planLabel = String(
              body.planLabel || SUBSCRIPTION_PRESETS[p]?.label || p
            );
          }
          if ("primaryGoogleEmail" in body) {
            this.state.meta.primaryGoogleEmail = String(body.primaryGoogleEmail || "").trim().toLowerCase();
          }
          if ("defaultEnforcementMode" in body && ENFORCEMENT_MODES.includes(body.defaultEnforcementMode)) {
            this.state.meta.defaultEnforcementMode = body.defaultEnforcementMode;
          }
          if ("warnPct1" in body) this.state.meta.warnPct1 = Math.max(10, Math.min(99, Number(body.warnPct1)));
          if ("warnPct2" in body) this.state.meta.warnPct2 = Math.max(10, Math.min(100, Number(body.warnPct2)));
          if ("blockHeavySubagents" in body) this.state.meta.blockHeavySubagents = Boolean(body.blockHeavySubagents);
          if ("offlineBehavior" in body) {
            const ob = String(body.offlineBehavior);
            if (["use_cache", "fail_open", "fail_closed"].includes(ob)) {
              this.state.meta.offlineBehavior = ob;
            }
          }
          if (body.pluginUpdate && typeof body.pluginUpdate === "object") {
            this.state.meta.pluginUpdate = normalizePluginUpdate(
              body.pluginUpdate,
              this.state.meta.pluginUpdate
            );
          }
          this._pushAudit(adm.account?.id || "admin", "settings_updated", {
            keys: Object.keys(body),
          });
          this._bumpRevAndSave({ meta: true });
          this._broadcastState();
          return jsonRes(200, { ok: true, overview: buildAdminPayload(this.state, nowSec) });
        } catch (err) {
          return jsonRes(400, { error: String(err?.message || err) });
        }
      }
    }

    return jsonRes(404, { error: `Not found: ${method} ${path}` });
  }
}
