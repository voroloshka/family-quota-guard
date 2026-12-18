/**
 * Family Quota Guard — Cloudflare Workers + D1 Backend
 * 100% API-compatible with server/server.py + /api/v1/admin/bootstrap
 */

import {
  ENFORCEMENT_MODES,
  SUBSCRIPTION_PRESETS,
  WINDOW_5H_SEC,
  WINDOW_7D_SEC,
  applySmartCalibration,
  computeCycleBounds,
  evaluatePolicy,
  parseDurationToSec,
  parseUsageText,
  utcIso,
} from "./quota_core.js";
import { WEB_ADMIN_HTML } from "./web_admin_html.js";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Content-Type, X-Account-Token, X-Admin-Token",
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

function timingSafeEqualHex(a, b) {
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
  // Cloudflare Workers supports up to 100,000 PBKDF2 iterations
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
  return timingSafeEqualHex(digest, expectedHash);
}

function slugify(name) {
  let s = String(name || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (!s) s = "member";
  return s.slice(0, 24);
}

function round3(v) {
  return Math.round(v * 1000) / 1000;
}

function round1(v) {
  return Math.round(v * 10) / 10;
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

async function getSetting(db, key) {
  const row = await db.prepare("SELECT value_json FROM settings WHERE key = ?").bind(key).first();
  if (!row || !row.value_json) return null;
  try {
    const val = JSON.parse(row.value_json);
    return val && typeof val === "object" ? val : null;
  } catch {
    return null;
  }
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
  await db
    .prepare("INSERT INTO audit_log(ts, account_id, event_type, details_json) VALUES (?, ?, ?, ?)")
    .bind(utcIso(), accountId, eventType, JSON.stringify(details || {}))
    .run();
}

async function ensureSettings(db) {
  let sub = await getSetting(db, "subscription");
  if (!sub) {
    const preset = SUBSCRIPTION_PRESETS.ultra_5x;
    sub = {
      plan: "ultra_5x",
      planLabel: preset.label,
      calibrated: false,
      autoCalibrateOnExhausted: true,
      lastCalibratedAt: null,
      lastExhaustedAlert: null,
      gemini: {
        limit5h: preset.limit5h,
        limit7d: preset.limit7d,
        session5hStart: null,
        weekly7dStart: null,
        lastRealRemaining5h: null,
        lastRealRemaining7d: null,
      },
      claudeGpt: {
        limit5h: preset.limit5h,
        limit7d: preset.limit7d,
        session5hStart: null,
        weekly7dStart: null,
        lastRealRemaining5h: null,
        lastRealRemaining7d: null,
      },
    };
    await setSetting(db, "subscription", sub);
  }

  let defaults = await getSetting(db, "defaults");
  if (!defaults) {
    defaults = {
      defaultSharePct: 50.0,
      defaultEnforcementMode: "hard_block",
      warnPct1: 80.0,
      warnPct2: 95.0,
      blockHeavySubagents: true,
      offlineBehavior: "use_cache",
    };
    await setSetting(db, "defaults", defaults);
  }

  return { sub, defaults };
}

async function verifyAdmin(env, db, cred) {
  const token = String(cred || "").trim();
  if (!token) return false;

  const envToken = String(env.QUOTA_ADMIN_TOKEN || "").trim();
  if (envToken) {
    const [h1, h2] = await Promise.all([sha256Hex(token), sha256Hex(envToken)]);
    if (timingSafeEqualHex(h1, h2)) return true;
  }

  const auth = (await getSetting(db, "auth")) || {};
  if (auth.adminTokenSalt && auth.adminTokenHash) {
    if (await verifySecret(token, auth.adminTokenSalt, auth.adminTokenHash)) return true;
  }
  if (auth.hasPin && auth.adminPinSalt && auth.adminPinHash) {
    if (await verifySecret(token, auth.adminPinSalt, auth.adminPinHash)) return true;
  }
  return false;
}

async function authenticateAccount(db, token) {
  const clean = String(token || "").trim();
  if (!clean) return null;
  const th = await sha256Hex(clean);
  const row = await db.prepare("SELECT * FROM accounts WHERE token_hash = ?").bind(th).first();
  return row || null;
}

async function computeBucketStats(db, sub, nowSec, accountRow = null) {
  const out = {};
  const cutoffFetch = nowSec - (WINDOW_7D_SEC + 86400);

  for (const bucket of ["gemini", "claudeGpt"]) {
    const bSub = sub[bucket] || {};
    const limit5h = Number(bSub.limit5h || 47.6);
    const limit7d = Number(bSub.limit7d || 247.1);

    const res = await db
      .prepare(
        `SELECT account_id, ts, model_label, input_tokens, cache_read_tokens, output_tokens, quota_units
         FROM usage_events
         WHERE bucket = ? AND ts >= ?
         ORDER BY ts ASC`
      )
      .bind(bucket, cutoffFetch)
      .all();

    const rows = res.results || [];
    const allTs = rows.map((r) => Number(r.ts));

    const [s5Start, s5Reset, s5Active] = computeCycleBounds(allTs, bSub.session5hStart, WINDOW_5H_SEC, nowSec);
    const [w7Start, w7Reset, w7Active] = computeCycleBounds(allTs, bSub.weekly7dStart, WINDOW_7D_SEC, nowSec);

    const agg = (
      startTs,
      limitTotal,
      sharePct,
      bonusUnits,
      baselineOffset,
      baselineCycleIso,
      confidence,
      sampleCount
    ) => {
      let famUnits = 0.0;
      let famTokens = 0;
      let famCalls = 0;
      let accUnits = 0.0;
      let accTokens = 0;
      let accCalls = 0;
      const byModel = new Map();

      if (startTs !== null) {
        for (const r of rows) {
          const tsVal = Number(r.ts);
          if (tsVal < startTs || tsVal > nowSec) continue;
          const u = Number(r.quota_units || 0);
          const toks =
            Number(r.input_tokens || 0) + Number(r.cache_read_tokens || 0) + Number(r.output_tokens || 0);
          famUnits += u;
          famTokens += toks;
          famCalls += 1;

          if (accountRow && r.account_id === accountRow.id) {
            accUnits += u;
            accTokens += toks;
            accCalls += 1;
            const ml = String(r.model_label || "Unknown");
            let m = byModel.get(ml);
            if (!m) {
              m = { model: ml, calls: 0, tokens: 0, units: 0.0 };
              byModel.set(ml, m);
            }
            m.calls += 1;
            m.tokens += toks;
            m.units += u;
          }
        }
      }

      const cycleIso = startTs !== null ? utcIso(startTs) : null;
      const activeOffset = (cycleIso && baselineCycleIso === cycleIso) ? Number(baselineOffset || 0) : 0.0;
      const effectiveFamUnits = famUnits + activeOffset;

      const personalLimit = Math.max(0.001, limitTotal * (sharePct / 100.0) + bonusUnits);
      const famPct = limitTotal > 0 ? round1((effectiveFamUnits / limitTotal) * 100.0) : 0.0;
      const personalPct = accountRow ? round1((accUnits / personalLimit) * 100.0) : famPct;
      const planPct = accountRow && limitTotal > 0 ? round1((accUnits / limitTotal) * 100.0) : famPct;

      const modelsSorted = Array.from(byModel.values())
        .sort((a, b) => b.units - a.units)
        .slice(0, 8)
        .map((m) => ({ ...m, units: round3(m.units) }));

      return {
        familyUsedUnits: round3(effectiveFamUnits),
        familyTrackedUnits: round3(famUnits),
        baselineOffsetUnits: round3(activeOffset),
        confidence: parseInt(confidence || 0, 10),
        sampleCount: parseInt(sampleCount || 0, 10),
        familyLimitUnits: round3(limitTotal),
        familyPct: Math.min(999.9, famPct),
        familyRemainingPct: Math.max(0.0, round1(100.0 - famPct)),
        familyTokens: famTokens,
        familyCalls: famCalls,
        usedUnits: round3(accUnits),
        personalLimitUnits: round3(personalLimit),
        sharePct: round1(sharePct),
        bonusUnits: round3(bonusUnits),
        personalPct,
        personalRemainingPct: Math.max(0.0, round1(100.0 - personalPct)),
        planPct,
        tokens: accTokens,
        calls: accCalls,
        byModel: modelsSorted,
      };
    };

    let sh5 = 100.0,
      sh7 = 100.0,
      b5 = 0.0,
      b7 = 0.0;
    if (accountRow) {
      if (bucket === "gemini") {
        sh5 = Number(accountRow.gemini_5h_pct);
        sh7 = Number(accountRow.gemini_7d_pct);
        b5 = Number(accountRow.bonus_gemini_5h);
        b7 = Number(accountRow.bonus_gemini_7d);
      } else {
        sh5 = Number(accountRow.claude_5h_pct);
        sh7 = Number(accountRow.claude_7d_pct);
        b5 = Number(accountRow.bonus_claude_5h);
        b7 = Number(accountRow.bonus_claude_7d);
      }
    }

    const d5 = agg(
      s5Start,
      limit5h,
      sh5,
      b5,
      bSub.baselineOffset5h,
      bSub.baselineCycle5hStart,
      bSub.confidence5h,
      Array.isArray(bSub.samples5h) ? bSub.samples5h.length : 0
    );
    d5.resetInSec = s5Reset;
    d5.active = s5Active;
    d5.cycleStartIso = s5Start ? utcIso(s5Start) : null;

    const d7 = agg(
      w7Start,
      limit7d,
      sh7,
      b7,
      bSub.baselineOffset7d,
      bSub.baselineCycle7dStart,
      bSub.confidence7d,
      Array.isArray(bSub.samples7d) ? bSub.samples7d.length : 0
    );
    d7.resetInSec = w7Reset;
    d7.active = w7Active;
    d7.cycleStartIso = w7Start ? utcIso(w7Start) : null;

    out[bucket] = {
      label: bucket === "claudeGpt" ? "Claude / GPT" : "Gemini",
      session5h: d5,
      weekly7d: d7,
      lastRealRemaining5h: bSub.lastRealRemaining5h ?? null,
      lastRealRemaining7d: bSub.lastRealRemaining7d ?? null,
    };
  }
  return out;
}

function formatAccountStatus(row, sub, buckets) {
  return {
    id: row.id,
    displayName: row.display_name,
    email: row.email,
    tokenPreview: row.token_preview,
    isAdmin: Boolean(row.is_admin),
    enabled: Boolean(row.enabled),
    enforcementMode: row.enforcement_mode,
    warnPct1: Number(row.warn_pct_1),
    warnPct2: Number(row.warn_pct_2),
    blockHeavySubagents: Boolean(row.block_heavy_subagents),
    gemini5hPct: Number(row.gemini_5h_pct),
    gemini7dPct: Number(row.gemini_7d_pct),
    claude5hPct: Number(row.claude_5h_pct),
    claude7dPct: Number(row.claude_7d_pct),
    bonusGemini5h: Number(row.bonus_gemini_5h),
    bonusGemini7d: Number(row.bonus_gemini_7d),
    bonusClaude5h: Number(row.bonus_claude_5h),
    bonusClaude7d: Number(row.bonus_claude_7d),
    lastSeenAt: row.last_seen_at,
    lastHostname: row.last_hostname,
    lastModel: row.last_model,
    createdAt: row.created_at,
    gemini: buckets.gemini,
    claudeGpt: buckets.claudeGpt,
    subscription: {
      plan: sub.plan || "ultra_5x",
      planLabel: sub.planLabel || "Google AI Ultra (5x)",
      calibrated: Boolean(sub.calibrated),
      autoCalibrateOnExhausted: sub.autoCalibrateOnExhausted ?? true,
      lastCalibratedAt: sub.lastCalibratedAt || null,
    },
  };
}

async function buildAccountStatus(db, accountRow, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub } = await ensureSettings(db);
  const buckets = await computeBucketStats(db, sub, curNow, accountRow);
  return formatAccountStatus(accountRow, sub, buckets);
}

async function buildAdminOverview(db, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub, defaults } = await ensureSettings(db);
  const auth = (await getSetting(db, "auth")) || {};
  const familyPool = await computeBucketStats(db, sub, curNow, null);

  const accRes = await db.prepare("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC").all();
  const accounts = [];
  for (const r of accRes.results || []) {
    const buckets = await computeBucketStats(db, sub, curNow, r);
    accounts.push(formatAccountStatus(r, sub, buckets));
  }

  const auditRes = await db
    .prepare("SELECT id, ts, account_id, event_type, details_json FROM audit_log ORDER BY id DESC LIMIT 50")
    .all();

  const auditLog = (auditRes.results || []).map((ar) => {
    let det = {};
    try {
      det = JSON.parse(ar.details_json || "{}");
    } catch {
      det = {};
    }
    return {
      id: ar.id,
      ts: ar.ts,
      accountId: ar.account_id,
      eventType: ar.event_type,
      details: det,
    };
  });

  return {
    generatedAt: utcIso(curNow),
    subscription: sub,
    defaults,
    hasAdminPin: Boolean(auth.hasPin),
    familyPool,
    accounts,
    auditLog,
  };
}

async function ingestEvents(db, accountId, events) {
  if (!Array.isArray(events) || events.length === 0) return 0;
  const stmt = db.prepare(
    `INSERT OR IGNORE INTO usage_events(
       event_id, account_id, conv_id, ts, raw_model, model_label,
       bucket, input_tokens, cache_read_tokens, output_tokens, quota_units
     ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  );
  const stmts = [];
  const nowSec = Date.now() / 1000.0;
  for (const ev of events) {
    const eid = String(ev?.event_id || "");
    if (!eid) continue;
    stmts.push(
      stmt.bind(
        eid,
        accountId,
        String(ev.conv_id || ""),
        Number(ev.ts || nowSec),
        String(ev.raw_model || ""),
        String(ev.model_label || ""),
        ev.bucket === "claudeGpt" ? "claudeGpt" : "gemini",
        parseInt(ev.input_tokens || 0, 10),
        parseInt(ev.cache_read_tokens || 0, 10),
        parseInt(ev.output_tokens || 0, 10),
        Number(ev.quota_units || 0.0)
      )
    );
  }
  if (stmts.length === 0) return 0;
  // D1 batch executes atomically in chunks
  for (let i = 0; i < stmts.length; i += 100) {
    await db.batch(stmts.slice(i, i + 100));
  }
  return stmts.length;
}

async function calibrateBucket(db, data, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub } = await ensureSettings(db);

  if (data.resetCalibration) {
    const plan = SUBSCRIPTION_PRESETS[sub.plan] && sub.plan !== "custom" ? sub.plan : "ultra_5x";
    const preset = SUBSCRIPTION_PRESETS[plan];
    for (const bk of ["gemini", "claudeGpt"]) {
      const b = sub[bk] || {};
      b.limit5h = preset.limit5h;
      b.limit7d = preset.limit7d;
      for (const k of [
        "baselineOffset5h", "baselineCycle5hStart", "baselineOffset7d", "baselineCycle7dStart",
        "lastObs5h", "lastObs7d", "samples5h", "samples7d", "confidence5h", "confidence7d",
        "lastRealRemaining5h", "lastRealRemaining7d",
      ]) {
        delete b[k];
      }
      sub[bk] = b;
    }
    sub.calibrated = false;
    sub.lastCalibratedAt = null;
    await setSetting(db, "subscription", sub);
    await logAudit(db, "admin", "calibrate_reset", { plan });
    return sub;
  }

  const bucket = data.bucket === "claudeGpt" ? "claudeGpt" : "gemini";
  const bSub = sub[bucket] || {};
  sub[bucket] = bSub;

  const resetAnchor = data.resetAnchorWindow;
  if (resetAnchor === "5h" || resetAnchor === "both") {
    bSub.session5hStart = utcIso(curNow);
  }
  if (resetAnchor === "7d" || resetAnchor === "both") {
    bSub.weekly7dStart = utcIso(curNow);
  }

  let r5In = data.reset5hInSec;
  if ((r5In === undefined || r5In === null) && data.reset5hText) {
    r5In = parseDurationToSec(String(data.reset5hText));
  }
  if (r5In !== undefined && r5In !== null) {
    const r5Sec = Math.max(0, Math.min(WINDOW_5H_SEC, parseInt(r5In, 10)));
    bSub.session5hStart = utcIso(curNow - (WINDOW_5H_SEC - r5Sec));
  }

  let r7In = data.reset7dInSec;
  if ((r7In === undefined || r7In === null) && data.reset7dText) {
    r7In = parseDurationToSec(String(data.reset7dText));
  }
  if (r7In !== undefined && r7In !== null) {
    const r7Sec = Math.max(0, Math.min(WINDOW_7D_SEC, parseInt(r7In, 10)));
    bSub.weekly7dStart = utcIso(curNow - (WINDOW_7D_SEC - r7Sec));
  }

  const pool = (await computeBucketStats(db, sub, curNow, null))[bucket];
  const source = String(data.source || "manual");
  const forceAbs = Boolean(data.forceAbsolute);
  const calResults = [];

  if (data.remaining5hPct !== undefined && data.remaining5hPct !== null) {
    const fam5Tracked = Number(pool.session5h.familyTrackedUnits ?? pool.session5h.familyUsedUnits);
    const res5 = applySmartCalibration(
      bSub,
      "5h",
      fam5Tracked,
      pool.session5h.cycleStartIso,
      Number(data.remaining5hPct),
      curNow,
      source,
      forceAbs
    );
    calResults.push(res5);
    if (res5.updatedCapacity || res5.baselineOffset > 0) {
      sub.calibrated = true;
      sub.lastCalibratedAt = utcIso(curNow);
    }
  }

  if (data.remaining7dPct !== undefined && data.remaining7dPct !== null) {
    const fam7Tracked = Number(pool.weekly7d.familyTrackedUnits ?? pool.weekly7d.familyUsedUnits);
    const res7 = applySmartCalibration(
      bSub,
      "7d",
      fam7Tracked,
      pool.weekly7d.cycleStartIso,
      Number(data.remaining7dPct),
      curNow,
      source,
      forceAbs
    );
    calResults.push(res7);
    if (res7.updatedCapacity || res7.baselineOffset > 0) {
      sub.calibrated = true;
      sub.lastCalibratedAt = utcIso(curNow);
    }
  }

  sub.lastCalibrationResult = calResults;
  await setSetting(db, "subscription", sub);
  await logAudit(db, "admin", "calibrate", {
    bucket,
    remaining5hPct: data.remaining5hPct ?? null,
    remaining7dPct: data.remaining7dPct ?? null,
    newLimit5h: bSub.limit5h,
    newLimit7d: bSub.limit7d,
    results: calResults,
  });
  return sub;
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    const db = env.DB;
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;

    try {
      // Public routes
      if (method === "GET" && path === "/healthz") {
        const { sub } = await ensureSettings(db);
        return jsonResponse(200, {
          ok: true,
          version: "1.0.0",
          runtime: "cloudflare-workers",
          plan: sub.plan || "ultra_5x",
          planLabel: sub.planLabel || "Google AI Ultra (5x)",
          time: utcIso(),
        });
      }

      if (method === "GET" && (path === "/" || path === "/admin" || path === "/index.html")) {
        return htmlResponse(200, WEB_ADMIN_HTML);
      }

      // Client routes (X-Account-Token)
      if (path.startsWith("/api/v1/client/")) {
        const acc = await authenticateAccount(db, request.headers.get("X-Account-Token"));
        if (!acc) {
          return jsonResponse(401, { error: "Invalid or missing X-Account-Token" });
        }

        if (method === "GET" && path === "/api/v1/client/status") {
          const status = await buildAccountStatus(db, acc);
          return jsonResponse(200, { ok: true, account: status });
        }

        if (method === "POST" && path === "/api/v1/client/check") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }

          await ingestEvents(db, acc.id, body.events || []);
          const hostname = String(body.hostname || "");
          const modelName = String(body.modelName || "");
          const isSubHeavy = Boolean(body.isSubagentHeavy);

          await db
            .prepare(
              `UPDATE accounts
               SET last_seen_at = ?,
                   last_hostname = CASE WHEN ? != '' THEN ? ELSE last_hostname END,
                   last_model = CASE WHEN ? != '' THEN ? ELSE last_model END
               WHERE id = ?`
            )
            .bind(utcIso(), hostname, hostname, modelName, modelName, acc.id)
            .run();

          const freshAcc = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(acc.id).first();
          const status = await buildAccountStatus(db, freshAcc || acc);
          const decision = evaluatePolicy(status, modelName, isSubHeavy);
          const { defaults } = await ensureSettings(db);

          return jsonResponse(200, { ok: true, decision, account: status, defaults });
        }

        if (method === "POST" && path === "/api/v1/client/report-event") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }
          const evType = String(body.eventType || "info");
          const details = body.details && typeof body.details === "object" ? body.details : {};
          await logAudit(db, acc.id, evType, details);
          if (evType === "quota_exhausted") {
            const nowSec = Date.now() / 1000.0;
            const { sub } = await ensureSettings(db);
            const bucket = details.bucket === "claudeGpt" ? "claudeGpt" : "gemini";
            const bSub = sub[bucket] || {};
            sub[bucket] = bSub;
            const pool = (await computeBucketStats(db, sub, nowSec, null))[bucket];
            const fam5Tracked = Number(pool.session5h.familyTrackedUnits ?? pool.session5h.familyUsedUnits);
            const fam7Tracked = Number(pool.weekly7d.familyTrackedUnits ?? pool.weekly7d.familyUsedUnits);
            const lim5 = Number(bSub.limit5h || 47.6);
            const lim7 = Number(bSub.limit7d || 247.1);

            sub.lastExhaustedAlert = {
              ts: utcIso(nowSec),
              accountId: acc.id,
              bucket,
              rawModel: details.rawModel || "",
              observed5hUnits: fam5Tracked,
              observed7dUnits: fam7Tracked,
            };

            if (sub.autoCalibrateOnExhausted ?? true) {
              let autoRes = null;
              if (fam5Tracked >= 0.2 * lim5) {
                autoRes = applySmartCalibration(
                  bSub,
                  "5h",
                  fam5Tracked,
                  pool.session5h.cycleStartIso,
                  0.0,
                  nowSec,
                  "auto_exhausted"
                );
              } else if (fam7Tracked >= 0.2 * lim7) {
                autoRes = applySmartCalibration(
                  bSub,
                  "7d",
                  fam7Tracked,
                  pool.weekly7d.cycleStartIso,
                  0.0,
                  nowSec,
                  "auto_exhausted"
                );
              }
              if (autoRes && autoRes.updatedCapacity) {
                sub.calibrated = true;
                sub.lastCalibratedAt = utcIso(nowSec);
                sub.lastCalibrationResult = [autoRes];
                await logAudit(db, acc.id, "auto_calibrate", {
                  bucket,
                  window: autoRes.window,
                  newLimit: autoRes.newLimit,
                  confidence: autoRes.confidence,
                });
              }
            }
            await setSetting(db, "subscription", sub);
          }
          return jsonResponse(200, { ok: true });
        }

        return jsonResponse(404, { error: `Not found: ${path}` });
      }

      // Admin routes (X-Admin-Token)
      if (path.startsWith("/api/v1/admin/")) {
        const isAdm = await verifyAdmin(env, db, request.headers.get("X-Admin-Token"));
        if (!isAdm) {
          return jsonResponse(401, { error: "Invalid or missing X-Admin-Token" });
        }

        await ensureSettings(db);

        if (method === "POST" && path === "/api/v1/admin/bootstrap") {
          const cntRow = await db.prepare("SELECT COUNT(*) AS cnt FROM accounts").first();
          if (Number(cntRow?.cnt || 0) === 0) {
            const rawToken = "fqg_usr_" + randomHex(16);
            const th = await sha256Hex(rawToken);
            await db
              .prepare(
                `INSERT INTO accounts(
                   id, display_name, email, token_hash, token_preview,
                   is_admin, enabled, gemini_5h_pct, gemini_7d_pct,
                   claude_5h_pct, claude_7d_pct, enforcement_mode,
                   warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
                 ) VALUES (?, ?, ?, ?, ?, 1, 1, 50.0, 50.0, 50.0, 50.0, 'warn_only', 80.0, 95.0, 0, ?)`
              )
              .bind("admin", "Администратор", "", th, rawToken.slice(0, 12) + "...", utcIso())
              .run();
            await logAudit(db, "admin", "account_created", { displayName: "Администратор", isAdmin: true });
            return jsonResponse(200, {
              ok: true,
              created: true,
              adminAccountId: "admin",
              adminAccountToken: rawToken,
            });
          }
          return jsonResponse(200, { ok: true, created: false, adminAccountId: "admin" });
        }

        if (method === "POST" && path === "/api/v1/admin/verify") {
          return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db) });
        }

        if (method === "GET" && path === "/api/v1/admin/overview") {
          return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db) });
        }

        if (method === "POST" && path === "/api/v1/admin/accounts") {
          let body;
          try {
            body = await readJsonBody(request);
          } catch (e) {
            return jsonResponse(400, { error: `Invalid JSON: ${e.message}` });
          }

          const displayName = String(body.displayName || "").trim();
          if (!displayName) return jsonResponse(400, { error: "displayName is required" });

          const baseId = slugify(body.id || displayName);
          let candId = baseId;
          let idx = 2;
          while (await db.prepare("SELECT 1 FROM accounts WHERE id = ?").bind(candId).first()) {
            candId = `${baseId}-${idx}`;
            idx += 1;
          }

          const { defaults } = await ensureSettings(db);
          const rawToken = "fqg_usr_" + randomHex(16);
          const th = await sha256Hex(rawToken);
          const defPct = Number(defaults.defaultSharePct || 50.0);
          const clampPct = (v) => Math.max(0.0, Math.min(100.0, Number(v)));

          const g5 = clampPct(body.gemini5hPct ?? defPct);
          const g7 = clampPct(body.gemini7dPct ?? defPct);
          const c5 = clampPct(body.claude5hPct ?? defPct);
          const c7 = clampPct(body.claude7dPct ?? defPct);
          let mode = String(body.enforcementMode || defaults.defaultEnforcementMode || "hard_block");
          if (!ENFORCEMENT_MODES.includes(mode)) mode = "hard_block";

          const warn1 = Number(body.warnPct1 ?? defaults.warnPct1 ?? 80.0);
          const warn2 = Number(body.warnPct2 ?? defaults.warnPct2 ?? 95.0);
          const blockSub = (body.blockHeavySubagents ?? defaults.blockHeavySubagents ?? true) ? 1 : 0;
          const email = String(body.email || "").trim();
          const isAdmin = body.isAdmin ? 1 : 0;
          const enabled = (body.enabled ?? true) ? 1 : 0;

          await db
            .prepare(
              `INSERT INTO accounts(
                 id, display_name, email, token_hash, token_preview,
                 is_admin, enabled, gemini_5h_pct, gemini_7d_pct,
                 claude_5h_pct, claude_7d_pct, enforcement_mode,
                 warn_pct_1, warn_pct_2, block_heavy_subagents, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
            )
            .bind(
              candId,
              displayName,
              email,
              th,
              rawToken.slice(0, 12) + "...",
              isAdmin,
              enabled,
              g5,
              g7,
              c5,
              c7,
              mode,
              warn1,
              warn2,
              blockSub,
              utcIso()
            )
            .run();

          await logAudit(db, candId, "account_created", { displayName, sharePct: g5, mode });
          const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(candId).first();
          const account = await buildAccountStatus(db, row);
          const overview = await buildAdminOverview(db);
          return jsonResponse(201, { ok: true, account, accountToken: rawToken, overview });
        }

        if (method === "POST" && path === "/api/v1/admin/parse-usage") {
          const body = await readJsonBody(request);
          return jsonResponse(200, { ok: true, parsed: parseUsageText(String(body.text || "")) });
        }

        if (method === "POST" && path === "/api/v1/admin/calibrate") {
          const body = await readJsonBody(request);
          if (body.usageText) {
            const parsed = parseUsageText(String(body.usageText));
            if (body.parseOnly) {
              return jsonResponse(200, { ok: true, parsed });
            }
            for (const bkey of ["gemini", "claudeGpt"]) {
              const bp = parsed[bkey] || {};
              if (["rem5hPct", "rem7dPct", "reset5hSec", "reset7dSec"].some((k) => bp[k] !== null && bp[k] !== undefined)) {
                await calibrateBucket(db, {
                  bucket: bkey,
                  remaining5hPct: bp.rem5hPct,
                  remaining7dPct: bp.rem7dPct,
                  reset5hInSec: bp.reset5hSec,
                  reset7dInSec: bp.reset7dSec,
                });
              }
            }
            return jsonResponse(200, { ok: true, parsed, overview: await buildAdminOverview(db) });
          }

          const sub = await calibrateBucket(db, body);
          return jsonResponse(200, { ok: true, subscription: sub, overview: await buildAdminOverview(db) });
        }

        if (method === "PATCH" && path === "/api/v1/admin/subscription") {
          const body = await readJsonBody(request);
          const { sub, defaults } = await ensureSettings(db);
          const auth = (await getSetting(db, "auth")) || {};

          if (typeof body.plan === "string" && SUBSCRIPTION_PRESETS[body.plan]) {
            const preset = SUBSCRIPTION_PRESETS[body.plan];
            sub.plan = body.plan;
            sub.planLabel = preset.label;
            if (body.plan !== "custom") {
              for (const bk of ["gemini", "claudeGpt"]) {
                sub[bk].limit5h = preset.limit5h;
                sub[bk].limit7d = preset.limit7d;
              }
              sub.calibrated = false;
            }
          }

          for (const bk of ["gemini", "claudeGpt"]) {
            const bin = body[bk];
            if (bin && typeof bin === "object") {
              if (bin.limit5h !== undefined && Number(bin.limit5h) > 0) {
                sub[bk].limit5h = round3(Number(bin.limit5h));
                sub.plan = "custom";
                sub.planLabel = SUBSCRIPTION_PRESETS.custom.label;
              }
              if (bin.limit7d !== undefined && Number(bin.limit7d) > 0) {
                sub[bk].limit7d = round3(Number(bin.limit7d));
                sub.plan = "custom";
                sub.planLabel = SUBSCRIPTION_PRESETS.custom.label;
              }
            }
          }

          if (body.defaults && typeof body.defaults === "object") {
            const din = body.defaults;
            if (din.defaultSharePct !== undefined) {
              defaults.defaultSharePct = Math.max(1.0, Math.min(100.0, Number(din.defaultSharePct)));
            }
            if (din.defaultEnforcementMode && ENFORCEMENT_MODES.includes(din.defaultEnforcementMode)) {
              defaults.defaultEnforcementMode = din.defaultEnforcementMode;
            }
            if (["use_cache", "fail_closed", "fail_open"].includes(din.offlineBehavior)) {
              defaults.offlineBehavior = din.offlineBehavior;
            }
            await setSetting(db, "defaults", defaults);
          }

          if ("newAdminPin" in body) {
            const pinVal = String(body.newAdminPin || "").trim();
            if (pinVal) {
              const [ps, ph] = await hashSecret(pinVal);
              auth.adminPinSalt = ps;
              auth.adminPinHash = ph;
              auth.hasPin = true;
            } else {
              auth.adminPinSalt = "";
              auth.adminPinHash = "";
              auth.hasPin = false;
            }
            await setSetting(db, "auth", auth);
          }

          if ("autoCalibrateOnExhausted" in body) {
            sub.autoCalibrateOnExhausted = Boolean(body.autoCalibrateOnExhausted);
          }

          await setSetting(db, "subscription", sub);
          await logAudit(db, "admin", "subscription_updated", { plan: sub.plan });
          return jsonResponse(200, { ok: true, subscription: sub, overview: await buildAdminOverview(db) });
        }

        // /api/v1/admin/accounts/:id/...
        if (path.startsWith("/api/v1/admin/accounts/")) {
          const parts = path.split("/").filter(Boolean);
          // ["api","v1","admin","accounts", id, (action)?]
          if (parts.length === 6 && parts[5] === "rotate-token" && method === "POST") {
            const accId = decodeURIComponent(parts[4]);
            const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            if (!row) return jsonResponse(404, { error: "Account not found" });
            const newTok = "fqg_usr_" + randomHex(16);
            const th = await sha256Hex(newTok);
            await db
              .prepare("UPDATE accounts SET token_hash = ?, token_preview = ? WHERE id = ?")
              .bind(th, newTok.slice(0, 12) + "...", accId)
              .run();
            await logAudit(db, accId, "token_rotated", {});
            const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            return jsonResponse(200, { ok: true, account: await buildAccountStatus(db, fresh), accountToken: newTok });
          }

          if (parts.length === 6 && parts[5] === "reset-usage" && method === "POST") {
            const accId = decodeURIComponent(parts[4]);
            const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            if (!row) return jsonResponse(404, { error: "Account not found" });
            const body = await readJsonBody(request);
            const bucket = String(body.bucket || "both");
            if (bucket === "gemini" || bucket === "claudeGpt") {
              await db.prepare("DELETE FROM usage_events WHERE account_id = ? AND bucket = ?").bind(accId, bucket).run();
            } else {
              await db.prepare("DELETE FROM usage_events WHERE account_id = ?").bind(accId).run();
            }
            await logAudit(db, accId, "usage_reset", { bucket });
            const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            return jsonResponse(200, {
              ok: true,
              account: await buildAccountStatus(db, fresh),
              overview: await buildAdminOverview(db),
            });
          }

          if (parts.length === 5 && method === "PATCH") {
            const accId = decodeURIComponent(parts[4]);
            const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            if (!row) return jsonResponse(404, { error: "Account not found" });
            const body = await readJsonBody(request);

            const updates = [];
            const vals = [];
            const addUpd = (col, val) => {
              updates.push(`${col} = ?`);
              vals.push(val);
            };

            if ("displayName" in body && String(body.displayName || "").trim()) {
              addUpd("display_name", String(body.displayName).trim());
            }
            if ("email" in body) addUpd("email", String(body.email || "").trim());
            if ("enabled" in body) addUpd("enabled", body.enabled ? 1 : 0);
            for (const [jk, col] of [
              ["gemini5hPct", "gemini_5h_pct"],
              ["gemini7dPct", "gemini_7d_pct"],
              ["claude5hPct", "claude_5h_pct"],
              ["claude7dPct", "claude_7d_pct"],
            ]) {
              if (jk in body) addUpd(col, Math.max(0.0, Math.min(100.0, Number(body[jk]))));
            }
            if ("enforcementMode" in body && ENFORCEMENT_MODES.includes(body.enforcementMode)) {
              addUpd("enforcement_mode", body.enforcementMode);
            }
            if ("warnPct1" in body) addUpd("warn_pct_1", Math.max(1.0, Math.min(99.0, Number(body.warnPct1))));
            if ("warnPct2" in body) addUpd("warn_pct_2", Math.max(1.0, Math.min(99.0, Number(body.warnPct2))));
            if ("blockHeavySubagents" in body) addUpd("block_heavy_subagents", body.blockHeavySubagents ? 1 : 0);
            for (const [jk, col] of [
              ["bonusGemini5h", "bonus_gemini_5h"],
              ["bonusGemini7d", "bonus_gemini_7d"],
              ["bonusClaude5h", "bonus_claude_5h"],
              ["bonusClaude7d", "bonus_claude_7d"],
            ]) {
              if (jk in body) addUpd(col, Math.max(0.0, Number(body[jk])));
            }

            if (updates.length > 0) {
              vals.push(accId);
              await db.prepare(`UPDATE accounts SET ${updates.join(", ")} WHERE id = ?`).bind(...vals).run();
              await logAudit(db, accId, "admin_update", { fields: updates.map((u) => u.split(" ")[0]) });
            }
            const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            return jsonResponse(200, {
              ok: true,
              account: await buildAccountStatus(db, fresh),
              overview: await buildAdminOverview(db),
            });
          }

          if (parts.length === 5 && method === "DELETE") {
            const accId = decodeURIComponent(parts[4]);
            const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            if (!row) return jsonResponse(404, { error: "Account not found" });
            if (row.is_admin) return jsonResponse(400, { error: "Cannot delete admin account" });
            await db.prepare("DELETE FROM accounts WHERE id = ?").bind(accId).run();
            await logAudit(db, accId, "account_deleted", { displayName: row.display_name });
            return jsonResponse(200, { ok: true, overview: await buildAdminOverview(db) });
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
