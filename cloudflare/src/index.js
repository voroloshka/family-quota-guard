/**
 * Family Quota Guard — Cloudflare Workers + D1 Backend
 * 100% API-compatible with server/server.py + /api/v1/admin/bootstrap
 */

import {
  ENFORCEMENT_MODES,
  SUBSCRIPTION_PRESETS,
  WINDOW_5H_SEC,
  WINDOW_7D_SEC,
  applyLsSnapshotToSub,
  applySmartCalibration,
  computeCycleBounds,
  evaluatePolicy,
  parseDurationToSec,
  parseIsoTs,
  parseUsageText,
  previewSubWithLsBounds,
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

let _usageRowsCache = null;
let _lastPruneSec = 0;

function invalidateUsageCache() {
  _usageRowsCache = null;
}

async function loadUsageRowsByBucket(db, nowSec) {
  const cutoffFetch = nowSec - (WINDOW_7D_SEC + 86400);
  if (
    _usageRowsCache &&
    nowSec - _usageRowsCache.fetchedAt <= 45.0 &&
    _usageRowsCache.cutoff <= cutoffFetch + 60.0
  ) {
    return _usageRowsCache.byBucket;
  }
  const res = await db
    .prepare(
      `SELECT account_id, device_id, hostname, ts, model_label, bucket,
              input_tokens, cache_read_tokens, output_tokens, quota_units
       FROM usage_events
       WHERE ts >= ?
       ORDER BY ts ASC`
    )
    .bind(cutoffFetch)
    .all();
  const byBucket = { gemini: [], claudeGpt: [] };
  for (const r of res.results || []) {
    if (r.bucket === "claudeGpt") byBucket.claudeGpt.push(r);
    else byBucket.gemini.push(r);
  }
  _usageRowsCache = { fetchedAt: nowSec, cutoff: cutoffFetch, byBucket };
  return byBucket;
}

async function maybePruneOldEvents(db, nowSec) {
  if (nowSec - _lastPruneSec < 21600) return;
  _lastPruneSec = nowSec;
  const pruneBefore = nowSec - (WINDOW_7D_SEC + 2 * 86400);
  try {
    await db.prepare("DELETE FROM usage_events WHERE ts < ?").bind(pruneBefore).run();
  } catch {
    // non-fatal
  }
}

async function computeBucketStats(db, sub, nowSec, accountRow = null, prefetchedByBucket = null) {
  const out = {};
  const byBucket = prefetchedByBucket || (await loadUsageRowsByBucket(db, nowSec));

  for (const bucket of ["gemini", "claudeGpt"]) {
    const bSub = sub[bucket] || {};
    const limit5h = Number(bSub.limit5h || 96.0);
    const limit7d = Number(bSub.limit7d || 320.0);
    const accResetTs = accountRow
      ? Number((bucket === "claudeGpt" ? accountRow.reset_claude_ts : accountRow.reset_gemini_ts) || 0.0)
      : 0.0;

    const rows = byBucket[bucket] || [];
    const allTs = rows.map((r) => Number(r.ts));

    const [s5Start, s5Reset, s5Active] = computeCycleBounds(allTs, bSub.session5hStart, WINDOW_5H_SEC, nowSec, bSub.session5hEnd);
    const [w7Start, w7Reset, w7Active] = computeCycleBounds(allTs, bSub.weekly7dStart, WINDOW_7D_SEC, nowSec, bSub.weekly7dEnd);

    const agg = (
      startTs,
      endTsLimit,
      limitTotal,
      sharePct,
      bonusUnits,
      baselineOffset,
      baselineCycleIso,
      confidence,
      sampleCount,
      liveRemPct,
      liveResetIso,
      liveUpdatedIso,
      cycleEndIso,
      baselineSplit = null,
      manualOverride = null
    ) => {
      const cycleIso = startTs !== null ? utcIso(startTs) : null;
      const liveUpdatedTs = liveUpdatedIso ? parseIsoTs(liveUpdatedIso) : 0.0;
      const liveResetTs = liveResetIso ? parseIsoTs(liveResetIso) : 0.0;
      const latestEvTs = rows.length > 0 ? Number(rows[rows.length - 1].ts) : 0.0;
      let hasLiveLs = false;
      if (liveRemPct !== null && liveRemPct !== undefined && liveUpdatedTs > 0.0) {
        if (liveResetTs > 0.0) {
          hasLiveLs =
            liveResetTs > nowSec &&
            (startTs === null || liveUpdatedTs >= startTs - 60.0) &&
            (!cycleEndIso || liveResetIso === cycleEndIso);
        } else {
          hasLiveLs = nowSec - liveUpdatedTs <= 43200.0 && latestEvTs <= liveUpdatedTs + 2.0;
        }
      }

      let splitActive = false;
      if (baselineSplit && typeof baselineSplit === "object" && Number(baselineSplit.anchorTs || 0) > 0 && Number(baselineSplit.initialUsedPct || 0) > 0) {
        if (baselineSplit.cycleEndIso) {
          splitActive =
            parseIsoTs(baselineSplit.cycleEndIso) > nowSec &&
            (!cycleEndIso || cycleEndIso === baselineSplit.cycleEndIso);
        } else if (baselineSplit.cycleStartIso) {
          splitActive = cycleIso === baselineSplit.cycleStartIso;
        }
      }
      const anchorTs = splitActive ? Number(baselineSplit.anchorTs) : 0.0;

      let famUnits = 0.0;
      let confFamUnits = 0.0;
      let unconfFamUnits = 0.0;
      let famUncached = 0;
      let famCache = 0;
      let famCalls = 0;
      let accUnits = 0.0;
      let confAccUnits = 0.0;
      let unconfAccUnits = 0.0;
      let accUncached = 0;
      let accCache = 0;
      let accCalls = 0;
      let postManualUnits = 0.0;
      const manualSetAt =
        accountRow && manualOverride && typeof manualOverride === "object"
          ? Number(manualOverride.setAtTs || 0.0)
          : 0.0;
      const byModel = new Map();
      const byDev = new Map();

      if (startTs !== null) {
        for (const r of rows) {
          const tsVal = Number(r.ts);
          if (tsVal < startTs || tsVal > nowSec) continue;
          if (endTsLimit !== null && tsVal > endTsLimit) continue;
          if (splitActive && tsVal <= anchorTs) continue;
          const u = Number(r.quota_units || 0);
          const uncached = Number(r.input_tokens || 0) + Number(r.output_tokens || 0);
          const cache = Number(r.cache_read_tokens || 0);
          famUnits += u;
          if (splitActive) {
            if (tsVal <= liveUpdatedTs) confFamUnits += u;
            else unconfFamUnits += u;
          }
          famUncached += uncached;
          famCache += cache;
          famCalls += 1;

          if (accountRow && r.account_id === accountRow.id && tsVal > accResetTs) {
            accUnits += u;
            if (manualSetAt > 0.0 && tsVal > manualSetAt) {
              postManualUnits += u;
            }
            if (splitActive) {
              if (tsVal <= liveUpdatedTs) confAccUnits += u;
              else unconfAccUnits += u;
            }
            accUncached += uncached;
            accCache += cache;
            accCalls += 1;
            const ml = String(r.model_label || "Unknown");
            let m = byModel.get(ml);
            if (!m) {
              m = { model: ml, calls: 0, tokens: 0, uncachedTokens: 0, cacheTokens: 0, units: 0.0 };
              byModel.set(ml, m);
            }
            m.calls += 1;
            m.tokens += uncached + cache;
            m.uncachedTokens += uncached;
            m.cacheTokens += cache;
            m.units += u;

            const did = String(r.device_id || "") || `legacy_${String(r.hostname || "default").toLowerCase()}`;
            let d = byDev.get(did);
            if (!d) {
              d = { deviceId: did, calls: 0, uncachedTokens: 0, cacheTokens: 0, units: 0.0 };
              byDev.set(did, d);
            }
            d.calls += 1;
            d.uncachedTokens += uncached;
            d.cacheTokens += cache;
            d.units += u;
          }
        }
      }

      const personalLimit = Math.max(0.001, limitTotal * (sharePct / 100.0) + bonusUnits);
      let quotaSource, effectiveFamUnits, activeOffset, famPct, famRemPct, planPct, personalPct, scaleRatio, outUsedUnits;

      if (splitActive) {
        const initUsedPct = Number(baselineSplit.initialUsedPct);
        const accInitShare = !accountRow
          ? 1.0
          : accResetTs > anchorTs
          ? 0.0
          : Number((baselineSplit.accountShares || {})[accountRow.id] || 0.0);
        const accInitPlanPct = initUsedPct * accInitShare;
        let accDeltaPlanPct = 0.0;
        if (hasLiveLs) {
          const liveUsedPct = Math.max(0.0, 100.0 - Number(liveRemPct));
          quotaSource = "google_ls";
          famPct = round1(liveUsedPct);
          famRemPct = Math.max(0.0, round1(Number(liveRemPct)));
          effectiveFamUnits = limitTotal * (liveUsedPct / 100.0);
          activeOffset = round3(effectiveFamUnits - famUnits);
          const liveDeltaPct = Math.max(0.0, liveUsedPct - initUsedPct);
          const confAccPlanPct =
            confFamUnits > 0
              ? liveDeltaPct > 0
                ? liveDeltaPct * (confAccUnits / confFamUnits)
                : limitTotal > 0
                ? (confAccUnits / limitTotal) * 100.0
                : 0.0
              : 0.0;
          const unconfAccPlanPct = limitTotal > 0 ? (unconfAccUnits / limitTotal) * 100.0 : 0.0;
          accDeltaPlanPct = confAccPlanPct + unconfAccPlanPct;
          scaleRatio =
            famUnits > 0
              ? (confFamUnits > 0 && liveDeltaPct > 0
                  ? (liveDeltaPct / 100.0) * limitTotal + unconfFamUnits
                  : famUnits) / famUnits
              : 1.0;
        } else {
          quotaSource = "token_tracker";
          const famDeltaPct = limitTotal > 0 ? (famUnits / limitTotal) * 100.0 : 0.0;
          const totalUsedPct = initUsedPct + famDeltaPct;
          effectiveFamUnits = limitTotal * (totalUsedPct / 100.0);
          activeOffset = round3(limitTotal * (initUsedPct / 100.0));
          famPct = round1(totalUsedPct);
          famRemPct = Math.max(0.0, round1(100.0 - famPct));
          accDeltaPlanPct = limitTotal > 0 ? (accUnits / limitTotal) * 100.0 : 0.0;
          scaleRatio = 1.0;
        }
        const rawAccPlanPct = accInitPlanPct + accDeltaPlanPct;
        const effAccUnits = limitTotal * (rawAccPlanPct / 100.0);
        planPct = accountRow ? round1(rawAccPlanPct) : famPct;
        personalPct = accountRow ? round1((effAccUnits / personalLimit) * 100.0) : famPct;
        outUsedUnits = round3(effAccUnits);
      } else if (hasLiveLs) {
        const liveUsedPct = Math.max(0.0, 100.0 - Number(liveRemPct));
        const realFamUnits = limitTotal * (liveUsedPct / 100.0);
        quotaSource = "google_ls";
        famPct = round1(liveUsedPct);
        famRemPct = Math.max(0.0, round1(Number(liveRemPct)));
        effectiveFamUnits = realFamUnits;
        activeOffset = round3(realFamUnits - famUnits);
        if (famUnits > 0.0) {
          const rawAccPlanPct = liveUsedPct * (accUnits / famUnits);
          planPct = accountRow ? round1(rawAccPlanPct) : famPct;
          const effSharePct = Math.min(100.0, sharePct + (bonusUnits / Math.max(0.001, limitTotal)) * 100.0);
          personalPct = accountRow ? round1((rawAccPlanPct / Math.max(0.1, effSharePct)) * 100.0) : famPct;
          scaleRatio = realFamUnits / famUnits;
          outUsedUnits = accountRow ? round3(limitTotal * (rawAccPlanPct / 100.0)) : round3(realFamUnits);
        } else {
          planPct = accountRow ? 0.0 : famPct;
          personalPct = accountRow ? 0.0 : famPct;
          scaleRatio = 1.0;
          outUsedUnits = accountRow ? 0.0 : round3(realFamUnits);
        }
      } else {
        quotaSource = "token_tracker";
        activeOffset = cycleIso && baselineCycleIso === cycleIso ? Number(baselineOffset || 0) : 0.0;
        effectiveFamUnits = Math.max(0.0, famUnits + activeOffset);
        famPct = limitTotal > 0 ? round1((effectiveFamUnits / limitTotal) * 100.0) : 0.0;
        famRemPct = Math.max(0.0, round1(100.0 - famPct));
        planPct = accountRow && limitTotal > 0 ? round1((accUnits / limitTotal) * 100.0) : famPct;
        personalPct = accountRow ? round1((accUnits / personalLimit) * 100.0) : famPct;
        scaleRatio = 1.0;
        outUsedUnits = round3(accUnits);
      }

      if (
        accountRow &&
        manualOverride &&
        typeof manualOverride === "object" &&
        manualOverride.planPct !== undefined &&
        manualOverride.planPct !== null &&
        accResetTs <= manualSetAt
      ) {
        const ovEndIso = String(manualOverride.cycleEndIso || "");
        const ovActive =
          !ovEndIso ||
          (parseIsoTs(ovEndIso) > nowSec && (!cycleEndIso || cycleEndIso === ovEndIso));
        if (ovActive) {
          const deltaPct = limitTotal > 0 ? (postManualUnits / limitTotal) * 100.0 : 0.0;
          const rawManualPct = Math.max(0.0, Number(manualOverride.planPct) + deltaPct);
          const effSharePct = Math.min(100.0, sharePct + (bonusUnits / Math.max(0.001, limitTotal)) * 100.0);
          planPct = round1(rawManualPct);
          personalPct = round1((rawManualPct / Math.max(0.1, effSharePct)) * 100.0);
          outUsedUnits = round3(limitTotal * (rawManualPct / 100.0));
        }
      }

      const modelsSorted = Array.from(byModel.values())
        .sort((a, b) => b.units - a.units)
        .slice(0, 8)
        .map((m) => ({ ...m, units: round3(m.units) }));

      const byDevice = {};
      for (const [did, ds] of byDev.entries()) {
        const du = ds.units * scaleRatio;
        byDevice[did] = {
          deviceId: did,
          calls: ds.calls,
          uncachedTokens: ds.uncachedTokens,
          cacheTokens: ds.cacheTokens,
          units: round3(ds.units),
          planPct: limitTotal > 0 ? round1((du / limitTotal) * 100.0) : 0.0,
          personalPct: personalLimit > 0 ? round1((du / personalLimit) * 100.0) : 0.0,
        };
      }

      return {
        familyUsedUnits: round3(effectiveFamUnits),
        familyTrackedUnits: round3(famUnits),
        baselineOffsetUnits: round3(activeOffset),
        confidence: parseInt(confidence || 0, 10),
        sampleCount: parseInt(sampleCount || 0, 10),
        familyLimitUnits: round3(limitTotal),
        familyPct: Math.min(999.9, famPct),
        familyRemainingPct: famRemPct,
        familyTokens: famUncached + famCache,
        uncachedFamilyTokens: famUncached,
        cacheFamilyTokens: famCache,
        familyCalls: famCalls,
        quotaSource,
        liveUpdatedAt: hasLiveLs ? liveUpdatedIso : null,
        usedUnits: outUsedUnits,
        personalLimitUnits: round3(personalLimit),
        sharePct: round1(sharePct),
        bonusUnits: round3(bonusUnits),
        personalPct,
        personalRemainingPct: Math.max(0.0, round1(100.0 - personalPct)),
        planPct,
        tokens: accUncached + accCache,
        uncachedTokens: accUncached,
        cacheTokens: accCache,
        calls: accCalls,
        byModel: modelsSorted,
        byDevice,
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

    const manual5h = accountRow ? ((bSub.manualAccountOverrides || {})["5h"] || {})[accountRow.id] || null : null;
    const manual7d = accountRow ? ((bSub.manualAccountOverrides || {})["7d"] || {})[accountRow.id] || null : null;

    const d5 = agg(
      s5Start,
      s5Start !== null ? s5Start + WINDOW_5H_SEC : null,
      limit5h,
      sh5,
      b5,
      bSub.baselineOffset5h,
      bSub.baselineCycle5hStart,
      bSub.confidence5h,
      Array.isArray(bSub.samples5h) ? bSub.samples5h.length : 0,
      bSub.live5hRemainingPct,
      bSub.live5hResetIso,
      bSub.live5hUpdatedAt,
      bSub.session5hEnd,
      bSub.baselineSplit5h || null,
      manual5h
    );
    d5.resetInSec = s5Reset;
    d5.active = s5Active;
    d5.cycleStartIso = s5Start ? utcIso(s5Start) : null;
    d5.pctPerUnit = Number(bSub.pctPerUnit5h || 1.05);

    const d7 = agg(
      w7Start,
      w7Start !== null ? w7Start + WINDOW_7D_SEC : null,
      limit7d,
      sh7,
      b7,
      bSub.baselineOffset7d,
      bSub.baselineCycle7dStart,
      bSub.confidence7d,
      Array.isArray(bSub.samples7d) ? bSub.samples7d.length : 0,
      bSub.live7dRemainingPct,
      bSub.live7dResetIso,
      bSub.live7dUpdatedAt,
      bSub.weekly7dEnd,
      bSub.baselineSplit7d || null,
      manual7d
    );
    d7.resetInSec = w7Reset;
    d7.active = w7Active;
    d7.cycleStartIso = w7Start ? utcIso(w7Start) : null;
    d7.pctPerUnit = Number(bSub.pctPerUnit7d || 0.32);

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

function formatAccountStatus(row, sub, buckets, devRows = []) {
  const devicesById = {};
  for (const dr of devRows) {
    const did = String(dr.device_id);
    devicesById[did] = {
      deviceId: did,
      deviceName: String(dr.device_name || dr.hostname || did),
      hostname: String(dr.hostname || ""),
      platform: String(dr.platform || ""),
      pluginVersion: String(dr.plugin_version || ""),
      enabled: Boolean(dr.enabled),
      firstSeenAt: dr.first_seen_at,
      lastSeenAt: dr.last_seen_at,
      lastModel: dr.last_model,
      gemini5h: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
      gemini7d: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
      claude5h: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
      claude7d: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
    };
  }
  for (const [bkey, wkey, dstKey] of [
    ["gemini", "session5h", "gemini5h"],
    ["gemini", "weekly7d", "gemini7d"],
    ["claudeGpt", "session5h", "claude5h"],
    ["claudeGpt", "weekly7d", "claude7d"],
  ]) {
    const byDev = buckets[bkey][wkey].byDevice || {};
    delete buckets[bkey][wkey].byDevice;
    for (const [did, st] of Object.entries(byDev)) {
      if (!devicesById[did]) {
        devicesById[did] = {
          deviceId: did,
          deviceName: did,
          hostname: "",
          platform: "",
          pluginVersion: "",
          enabled: true,
          firstSeenAt: null,
          lastSeenAt: row.last_seen_at,
          lastModel: "",
          gemini5h: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
          gemini7d: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
          claude5h: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
          claude7d: { units: 0, planPct: 0, personalPct: 0, calls: 0, uncachedTokens: 0 },
        };
      }
      devicesById[did][dstKey] = {
        units: st.units,
        planPct: st.planPct,
        personalPct: st.personalPct,
        calls: st.calls,
        uncachedTokens: st.uncachedTokens,
      };
    }
  }
  const devicesList = Object.values(devicesById);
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
    deviceCount: devicesList.length,
    activeDeviceCount: devicesList.filter((d) => d.enabled).length,
    devices: devicesList,
    gemini: buckets.gemini,
    claudeGpt: buckets.claudeGpt,
    subscription: {
      plan: sub.plan || "ultra_5x",
      planLabel: sub.planLabel || "Google AI Ultra (5x)",
      calibrated: Boolean(sub.calibrated),
      autoCalibrateOnExhausted: sub.autoCalibrateOnExhausted ?? true,
      lastCalibratedAt: sub.lastCalibratedAt || null,
      lastLsSyncAt: sub.lastLsSyncAt || null,
      primaryGoogleEmail: sub.primaryGoogleEmail || null,
    },
  };
}

async function buildAccountStatus(db, accountRow, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub } = await ensureSettings(db);
  const buckets = await computeBucketStats(db, sub, curNow, accountRow);
  const devRes = await db
    .prepare("SELECT * FROM account_devices WHERE account_id = ? ORDER BY last_seen_at DESC")
    .bind(accountRow.id)
    .all();
  return formatAccountStatus(accountRow, sub, buckets, devRes.results || []);
}

async function buildAdminOverview(db, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub, defaults } = await ensureSettings(db);
  const auth = (await getSetting(db, "auth")) || {};
  const rowsByBucket = await loadUsageRowsByBucket(db, curNow);
  const familyPool = await computeBucketStats(db, sub, curNow, null, rowsByBucket);

  const accRes = await db.prepare("SELECT * FROM accounts ORDER BY is_admin DESC, created_at ASC").all();
  const devRes = await db.prepare("SELECT * FROM account_devices ORDER BY last_seen_at DESC").all();
  const devsByAcc = new Map();
  for (const dr of devRes.results || []) {
    const list = devsByAcc.get(dr.account_id) || [];
    list.push(dr);
    devsByAcc.set(dr.account_id, list);
  }
  const accounts = [];
  for (const r of accRes.results || []) {
    const buckets = await computeBucketStats(db, sub, curNow, r, rowsByBucket);
    accounts.push(formatAccountStatus(r, sub, buckets, devsByAcc.get(r.id) || []));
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

async function ingestEvents(db, accountId, events, defaultDeviceId = "", defaultHostname = "") {
  if (!Array.isArray(events) || events.length === 0) return 0;
  const stmt = db.prepare(
    `INSERT OR IGNORE INTO usage_events(
       event_id, account_id, conv_id, device_id, hostname, ts, raw_model, model_label,
       bucket, input_tokens, cache_read_tokens, output_tokens, quota_units
     ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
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
        String(ev.device_id || defaultDeviceId || ""),
        String(ev.hostname || defaultHostname || ""),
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
  for (let i = 0; i < stmts.length; i += 100) {
    await db.batch(stmts.slice(i, i + 100));
  }
  invalidateUsageCache();
  await maybePruneOldEvents(db, nowSec);
  return stmts.length;
}

async function applyLsSnapshotD1(db, accountRow, lsSnapshot, nowSec = null) {
  if (!lsSnapshot || typeof lsSnapshot !== "object") return { applied: false };
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const { sub } = await ensureSettings(db);
  const previewSub = previewSubWithLsBounds(sub, lsSnapshot, curNow);
  const pool = await computeBucketStats(db, previewSub, curNow, null);
  const tracked = {
    gemini: {
      tracked5h: Number(pool.gemini.session5h.familyTrackedUnits || 0),
      tracked7d: Number(pool.gemini.weekly7d.familyTrackedUnits || 0),
    },
    claudeGpt: {
      tracked5h: Number(pool.claudeGpt.session5h.familyTrackedUnits || 0),
      tracked7d: Number(pool.claudeGpt.weekly7d.familyTrackedUnits || 0),
    },
  };
  const res = applyLsSnapshotToSub(sub, lsSnapshot, Boolean(accountRow.is_admin), tracked, curNow);
  if (res.applied) {
    await setSetting(db, "subscription", sub);
  }
  return res;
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
        "live5hRemainingPct", "live5hResetIso", "live5hUpdatedAt",
        "live7dRemainingPct", "live7dResetIso", "live7dUpdatedAt",
        "session5hEnd", "weekly7dEnd", "baselineSplit5h", "baselineSplit7d",
        "pctPerUnit5h", "pctPerUnit7d",
      ]) {
        delete b[k];
      }
      sub[bk] = b;
    }
    sub.calibrated = false;
    sub.lastCalibratedAt = null;
    sub.lastExhaustedAlert = null;
    await setSetting(db, "subscription", sub);
    await logAudit(db, "admin", "calibrate_reset", { plan });
    return sub;
  }

  if (data.lsSnapshot && typeof data.lsSnapshot === "object") {
    const previewSub = previewSubWithLsBounds(sub, data.lsSnapshot, curNow);
    const pool = await computeBucketStats(db, previewSub, curNow, null);
    const tracked = {
      gemini: {
        tracked5h: Number(pool.gemini.session5h.familyTrackedUnits || 0),
        tracked7d: Number(pool.gemini.weekly7d.familyTrackedUnits || 0),
      },
      claudeGpt: {
        tracked5h: Number(pool.claudeGpt.session5h.familyTrackedUnits || 0),
        tracked7d: Number(pool.claudeGpt.weekly7d.familyTrackedUnits || 0),
      },
    };
    const lsRes = applyLsSnapshotToSub(sub, data.lsSnapshot, true, tracked, curNow);
    await setSetting(db, "subscription", sub);
    await logAudit(db, "admin", "calibrate_ls", lsRes);
    return sub;
  }

  if (data.seedBaselineSplit && typeof data.seedBaselineSplit === "object") {
    const sp = data.seedBaselineSplit;
    const bkey = sp.bucket === "claudeGpt" ? "claudeGpt" : "gemini";
    const wkey = sp.window === "5h" ? "5h" : "7d";
    const bSub = sub[bkey] || {};
    sub[bkey] = bSub;
    const remVal =
      wkey === "5h"
        ? bSub.live5hRemainingPct ?? bSub.lastRealRemaining5h
        : bSub.live7dRemainingPct ?? bSub.lastRealRemaining7d;
    const initialUsedPct =
      sp.initialUsedPct !== undefined && sp.initialUsedPct !== null
        ? Number(sp.initialUsedPct)
        : Math.max(0.0, Math.round((100.0 - Number(remVal ?? 100.0)) * 10000) / 10000);
    let accountShares = {};
    if (sp.accountShares && typeof sp.accountShares === "object") {
      accountShares = sp.accountShares;
    } else {
      let ids = Array.isArray(sp.accountIds) ? sp.accountIds.filter(Boolean) : [];
      if (ids.length === 0) {
        const accRes = await db.prepare("SELECT id FROM accounts WHERE enabled = 1").all();
        ids = (accRes.results || []).map((r) => String(r.id));
      }
      if (ids.length > 0) {
        const w = 1.0 / ids.length;
        for (const aid of ids) accountShares[aid] = w;
      }
    }
    const splitKey = wkey === "5h" ? "baselineSplit5h" : "baselineSplit7d";
    const anchorTs = sp.anchorTs !== undefined && sp.anchorTs !== null ? Number(sp.anchorTs) : curNow;
    bSub[splitKey] = {
      anchorTs,
      anchorIso: sp.anchorIso || utcIso(anchorTs),
      cycleStartIso: sp.cycleStartIso || (wkey === "5h" ? bSub.session5hStart : bSub.weekly7dStart) || null,
      cycleEndIso:
        sp.cycleEndIso ||
        (wkey === "5h"
          ? bSub.session5hEnd || bSub.live5hResetIso
          : bSub.weekly7dEnd || bSub.live7dResetIso) ||
        null,
      initialUsedPct,
      accountShares,
    };
    await setSetting(db, "subscription", sub);
    await logAudit(db, "admin", "seed_baseline_split", {
      bucket: bkey,
      window: wkey,
      initialUsedPct,
      accountShares,
    });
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

          const deviceIdRaw = String(body.deviceId || "").trim();
          const deviceNameRaw = String(body.deviceName || "").trim();
          const hostname = String(body.hostname || "");
          const platformName = String(body.platform || "");
          const pluginVer = String(body.pluginVersion || "");
          const modelName = String(body.modelName || "");
          const isSubHeavy = Boolean(body.isSubagentHeavy);
          const devId = deviceIdRaw || `legacy_${(hostname || "default").toLowerCase()}`;
          const dname = deviceNameRaw || hostname || devId;
          const nowIso = utcIso();

          await ingestEvents(db, acc.id, body.events || [], devId, hostname);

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

          const existingDev = await db
            .prepare("SELECT enabled FROM account_devices WHERE account_id = ? AND device_id = ?")
            .bind(acc.id, devId)
            .first();
          let devEnabled = true;
          if (!existingDev) {
            await db
              .prepare(
                `INSERT INTO account_devices(
                   device_id, account_id, device_name, hostname, platform,
                   plugin_version, enabled, first_seen_at, last_seen_at, last_model
                 ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)`
              )
              .bind(devId, acc.id, dname, hostname, platformName, pluginVer, nowIso, nowIso, modelName)
              .run();
          } else {
            devEnabled = Boolean(existingDev.enabled);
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

          if (body.lsSnapshot && typeof body.lsSnapshot === "object") {
            await applyLsSnapshotD1(db, acc, body.lsSnapshot);
          }

          const freshAcc = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(acc.id).first();
          const status = await buildAccountStatus(db, freshAcc || acc);
          const decision = !devEnabled
            ? {
                action: "block",
                bucket: "gemini",
                window: null,
                usedPctOfPersonal: 100.0,
                usedPctOfPlan: 0.0,
                resetInSec: 0,
                thresholdBucket: "device_disabled",
                reason: `⛔ Устройство «${dname}» отключено администратором.`,
              }
            : evaluatePolicy(status, modelName, isSubHeavy);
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

            if ((sub.autoCalibrateOnExhausted ?? true) && details.lsConfirmed) {
              let autoRes = null;
              if (fam5Tracked >= 0.65 * lim5) {
                autoRes = applySmartCalibration(
                  bSub,
                  "5h",
                  fam5Tracked,
                  pool.session5h.cycleStartIso,
                  0.0,
                  nowSec,
                  "auto_exhausted"
                );
              } else if (fam7Tracked >= 0.65 * lim7) {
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
                const b = sub[bk] || {};
                b.limit5h = preset.limit5h;
                b.limit7d = preset.limit7d;
                for (const k of [
                  "baselineOffset5h", "baselineCycle5hStart", "baselineOffset7d", "baselineCycle7dStart",
                  "lastObs5h", "lastObs7d", "samples5h", "samples7d", "confidence5h", "confidence7d",
                ]) {
                  delete b[k];
                }
                sub[bk] = b;
              }
              sub.calibrated = false;
            }
          }

          for (const bk of ["gemini", "claudeGpt"]) {
            const bin = body[bk];
            if (bin && typeof bin === "object") {
              const b = sub[bk] || {};
              if (bin.limit5h !== undefined && Number(bin.limit5h) > 0) {
                b.limit5h = round3(Number(bin.limit5h));
                delete b.samples5h;
                delete b.lastObs5h;
                sub.plan = "custom";
                sub.planLabel = SUBSCRIPTION_PRESETS.custom.label;
              }
              if (bin.limit7d !== undefined && Number(bin.limit7d) > 0) {
                b.limit7d = round3(Number(bin.limit7d));
                delete b.samples7d;
                delete b.lastObs7d;
                sub.plan = "custom";
                sub.planLabel = SUBSCRIPTION_PRESETS.custom.label;
              }
              sub[bk] = b;
            }
          }

          if ("primaryGoogleEmail" in body) {
            sub.primaryGoogleEmail = String(body.primaryGoogleEmail || "").trim().toLowerCase();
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
            const nowTs = Date.now() / 1000.0;
            if (bucket === "gemini") {
              await db.prepare("UPDATE accounts SET reset_gemini_ts = ? WHERE id = ?").bind(nowTs, accId).run();
            } else if (bucket === "claudeGpt") {
              await db.prepare("UPDATE accounts SET reset_claude_ts = ? WHERE id = ?").bind(nowTs, accId).run();
            } else {
              await db
                .prepare("UPDATE accounts SET reset_gemini_ts = ?, reset_claude_ts = ? WHERE id = ?")
                .bind(nowTs, nowTs, accId)
                .run();
            }
            const subReset = (await getSetting(db, "subscription")) || {};
            const resetBuckets = bucket === "gemini" ? ["gemini"] : bucket === "claudeGpt" ? ["claudeGpt"] : ["gemini", "claudeGpt"];
            let touchedSub = false;
            for (const bk of resetBuckets) {
              const ov = subReset[bk]?.manualAccountOverrides;
              if (ov && typeof ov === "object") {
                for (const wk of ["5h", "7d"]) {
                  if (ov[wk] && accId in ov[wk]) {
                    delete ov[wk][accId];
                    touchedSub = true;
                  }
                }
              }
            }
            if (touchedSub) await setSetting(db, "subscription", subReset);
            await logAudit(db, accId, "usage_reset", { bucket });
            const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            return jsonResponse(200, {
              ok: true,
              account: await buildAccountStatus(db, fresh),
              overview: await buildAdminOverview(db),
            });
          }

          if (parts.length === 6 && parts[5] === "set-usage" && method === "POST") {
            const accId = decodeURIComponent(parts[4]);
            const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            if (!row) return jsonResponse(404, { error: "Account not found" });
            const body = await readJsonBody(request);
            const rebalance = body.rebalance !== false;
            const overviewBefore = rebalance ? await buildAdminOverview(db) : null;
            const sub = (await getSetting(db, "subscription")) || {};
            const nowTs = Date.now() / 1000.0;
            const fields = [
              ["gemini5hPlanPct", "gemini", "5h", "session5h", "session5hEnd", "gemini5hPct"],
              ["gemini7dPlanPct", "gemini", "7d", "weekly7d", "weekly7dEnd", "gemini7dPct"],
              ["claude5hPlanPct", "claudeGpt", "5h", "session5h", "session5hEnd", "claude5hPct"],
              ["claude7dPlanPct", "claudeGpt", "7d", "weekly7d", "weekly7dEnd", "claude7dPct"],
            ];
            const applied = {};
            const rebalanced = {};
            for (const [key, bk, wk, winProp, endKey, shareProp] of fields) {
              if (!(key in body)) continue;
              const rawVal = body[key];
              sub[bk] = sub[bk] || {};
              sub[bk].manualAccountOverrides = sub[bk].manualAccountOverrides || {};
              sub[bk].manualAccountOverrides[wk] = sub[bk].manualAccountOverrides[wk] || {};
              if (rawVal === null || rawVal === "") {
                delete sub[bk].manualAccountOverrides[wk][accId];
                applied[key] = null;
              } else {
                const num = Number(rawVal);
                if (!Number.isFinite(num) || num < 0 || num > 100) {
                  return jsonResponse(400, { error: `Invalid ${key}: must be 0..100` });
                }
                const targetPct = round1(num);
                const cycleEndIso = sub[bk][endKey] || null;
                sub[bk].manualAccountOverrides[wk][accId] = {
                  planPct: targetPct,
                  setAtTs: nowTs,
                  cycleEndIso,
                };
                applied[key] = targetPct;

                if (rebalance && overviewBefore) {
                  const poolUsed = Number(((overviewBefore.familyPool || {})[bk] || {})[winProp]?.familyPct || 0.0);
                  const others = (overviewBefore.accounts || []).filter((a) => a.id !== accId && a.enabled);
                  if (others.length > 0 && poolUsed > 0.0) {
                    const remainingPool = Math.max(0.0, round1(poolUsed - targetPct));
                    const otherWeights = others.map((a) => Number(((a[bk] || {})[winProp] || {}).planPct || 0.0));
                    const sumUsed = otherWeights.reduce((s, v) => s + v, 0.0);
                    const shareWeights = others.map((a) => Math.max(0.1, Number(a[shareProp] || 50.0)));
                    const sumShare = shareWeights.reduce((s, v) => s + v, 0.0);
                    let allocated = 0.0;
                    others.forEach((o, idx) => {
                      let oPct;
                      if (idx === others.length - 1) {
                        oPct = Math.max(0.0, round1(remainingPool - allocated));
                      } else {
                        const w = sumUsed > 0.0 ? otherWeights[idx] / sumUsed : shareWeights[idx] / sumShare;
                        oPct = Math.max(0.0, round1(remainingPool * w));
                        allocated = round1(allocated + oPct);
                      }
                      sub[bk].manualAccountOverrides[wk][o.id] = {
                        planPct: oPct,
                        setAtTs: nowTs,
                        cycleEndIso,
                      };
                      rebalanced[`${o.id}.${key}`] = oPct;
                    });
                  }
                }
              }
            }
            await setSetting(db, "subscription", sub);
            await logAudit(db, accId, "usage_manual_set", { applied, rebalanced });
            const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
            return jsonResponse(200, {
              ok: true,
              applied,
              rebalanced,
              account: await buildAccountStatus(db, fresh),
              overview: await buildAdminOverview(db),
            });
          }

          if (parts.length === 7 && parts[5] === "devices") {
            const accId = decodeURIComponent(parts[4]);
            const devId = decodeURIComponent(parts[6]);
            if (method === "PATCH") {
              const devRow = await db
                .prepare("SELECT * FROM account_devices WHERE account_id = ? AND device_id = ?")
                .bind(accId, devId)
                .first();
              if (!devRow) return jsonResponse(404, { error: "Device not found" });
              const body = await readJsonBody(request);
              const updates = [];
              const vals = [];
              if ("deviceName" in body && String(body.deviceName || "").trim()) {
                updates.push("device_name = ?");
                vals.push(String(body.deviceName).trim());
              }
              if ("enabled" in body) {
                updates.push("enabled = ?");
                vals.push(body.enabled ? 1 : 0);
              }
              if (updates.length > 0) {
                vals.push(accId, devId);
                await db
                  .prepare(`UPDATE account_devices SET ${updates.join(", ")} WHERE account_id = ? AND device_id = ?`)
                  .bind(...vals)
                  .run();
                await logAudit(db, accId, "device_updated", { deviceId: devId });
              }
              const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
              return jsonResponse(200, {
                ok: true,
                account: await buildAccountStatus(db, fresh),
                overview: await buildAdminOverview(db),
              });
            }
            if (method === "DELETE") {
              const res = await db
                .prepare("DELETE FROM account_devices WHERE account_id = ? AND device_id = ?")
                .bind(accId, devId)
                .run();
              if ((res.meta?.changes || 0) === 0) {
                return jsonResponse(404, { error: "Device not found" });
              }
              await logAudit(db, accId, "device_deleted", { deviceId: devId });
              const fresh = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(accId).first();
              return jsonResponse(200, {
                ok: true,
                account: await buildAccountStatus(db, fresh),
                overview: await buildAdminOverview(db),
              });
            }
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
