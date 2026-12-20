/**
 * Exact JS port of shared/quota_core.py for Cloudflare Workers.
 */

export const MODEL_WEIGHTS = [
  ["carbon", [2.67, 0.133, 13.33], "Gemini 4 Carbon"],
  ["argon", [2.67, 0.133, 13.33], "Gemini 4 Argon"],
  ["neon", [2.0, 0.1, 10.0], "Gemini 4 Neon"],
  ["hydrogen", [1.0, 0.05, 5.0], "Gemini 4 Hydrogen"],
  ["opus", [2.67, 0.133, 13.33], "Claude Opus"],
  ["sonnet", [1.33, 0.067, 6.67], "Claude Sonnet"],
  ["haiku", [0.4, 0.04, 2.0], "Claude Haiku"],
  ["gpt-5", [2.0, 0.1, 10.0], "GPT-5"],
  ["gpt-4.1", [1.33, 0.067, 6.67], "GPT-4.1"],
  ["gpt-4o", [1.33, 0.067, 6.67], "GPT-4o"],
  ["o3", [2.0, 0.1, 10.0], "OpenAI o3"],
  ["o4", [1.33, 0.067, 6.67], "OpenAI o4"],
  ["o1", [2.67, 0.133, 13.33], "OpenAI o1"],
  ["flash-lite", [0.2, 0.02, 1.67], "Gemini Flash-Lite"],
  ["flash_lite", [0.2, 0.02, 1.67], "Gemini Flash-Lite"],
  ["flash", [0.5, 0.05, 2.5], "Gemini Flash"],
  ["pro", [2.0, 0.1, 10.0], "Gemini Pro"],
];

export const CLAUDE_GPT_KEYWORDS = [
  "claude",
  "opus",
  "sonnet",
  "haiku",
  "gpt",
  "o1",
  "o3",
  "o4",
  "openai",
  "anthropic",
];

export const LIGHT_MODEL_KEYWORDS = ["flash", "hydrogen", "haiku"];
export const HEAVY_MODEL_KEYWORDS = [
  "pro",
  "neon",
  "carbon",
  "argon",
  "opus",
  "sonnet",
  "claude",
  "ultra",
  "max",
  "high",
  "gpt",
  "o1",
  "o3",
  "o4",
];

export const SUBSCRIPTION_PRESETS = {
  ultra_5x: { label: "Google AI Ultra (5x)", limit5h: 96.0, limit7d: 320.0 },
  ultra_20x: { label: "Google AI Ultra (20x)", limit5h: 384.0, limit7d: 1280.0 },
  pro: { label: "Google AI Pro", limit5h: 19.2, limit7d: 64.0 },
  custom: { label: "Custom", limit5h: 96.0, limit7d: 320.0 },
};

export const ENFORCEMENT_MODES = ["hard_block", "heavy_only_block", "warn_only"];

export const WINDOW_5H_SEC = 5 * 3600;
export const WINDOW_7D_SEC = 7 * 86400;

export function classifyBucket(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  return CLAUDE_GPT_KEYWORDS.some((kw) => low.includes(kw)) ? "claudeGpt" : "gemini";
}

export function classifyModel(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  for (const [needle, weights, label] of MODEL_WEIGHTS) {
    if (low.includes(needle)) return [label, weights];
  }
  return [rawModel || "Unknown", [1.0, 0.05, 5.0]];
}

export function isHeavyModel(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  if (!low) return false;
  if (LIGHT_MODEL_KEYWORDS.some((kw) => low.includes(kw))) return false;
  if (HEAVY_MODEL_KEYWORDS.some((kw) => low.includes(kw))) return true;
  return false;
}

export function parseIsoTs(tsStr) {
  if (!tsStr) return 0.0;
  const ms = Date.parse(String(tsStr).trim());
  return Number.isFinite(ms) ? ms / 1000.0 : 0.0;
}

export function utcIso(tsSec = null) {
  const ms = tsSec === null ? Date.now() : tsSec * 1000;
  return new Date(ms).toISOString();
}

export function formatDurationRu(seconds) {
  const sec = Math.max(0, Math.floor(seconds || 0));
  if (sec === 0) return "0м";
  const days = Math.floor(sec / 86400);
  const rem1 = sec % 86400;
  const hours = Math.floor(rem1 / 3600);
  const mins = Math.floor((rem1 % 3600) / 60);
  const parts = [];
  if (days) parts.push(`${days}д`);
  if (hours) parts.push(`${hours}ч`);
  if (mins || parts.length === 0) parts.push(`${mins}м`);
  return parts.join(" ");
}

export function computeCycleBounds(eventsTs, anchorIso, durationSec, nowSec = null, endIso = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const sortedTs = eventsTs.filter((t) => t <= curNow).sort((a, b) => a - b);

  const endTs = endIso ? parseIsoTs(endIso) : 0.0;
  if (endTs > curNow) {
    const cycleStart = endTs - durationSec;
    const resetInSec = Math.max(0, Math.floor(endTs - curNow));
    return [cycleStart, resetInSec, true];
  }

  if (endTs > 0 && endTs <= curNow) {
    const cutoff = Math.max(endTs, curNow - durationSec);
    const activeTs = sortedTs.filter((t) => t >= cutoff && t <= curNow);
    if (activeTs.length > 0) {
      const cycleStart = activeTs[0];
      const resetInSec = Math.max(0, Math.floor(cycleStart + durationSec - curNow));
      return [cycleStart, resetInSec, true];
    }
    return [null, 0, false];
  }

  const anchorTs = anchorIso ? parseIsoTs(anchorIso) : 0.0;
  if (anchorTs > 0 && curNow < anchorTs + durationSec) {
    const resetInSec = Math.max(0, Math.floor(anchorTs + durationSec - curNow));
    return [anchorTs, resetInSec, true];
  }

  let cutoff = curNow - durationSec;
  if (anchorTs > 0 && anchorTs + durationSec > cutoff) {
    cutoff = Math.max(cutoff, anchorTs + durationSec);
  }
  const activeTs = sortedTs.filter((t) => t >= cutoff && t <= curNow);
  if (activeTs.length > 0) {
    const cycleStart = activeTs[0];
    const resetInSec = Math.max(0, Math.floor(cycleStart + durationSec - curNow));
    return [cycleStart, resetInSec, true];
  }
  return [null, 0, false];
}

export function parseDurationToSec(text) {
  if (!text) return null;
  let total = 0;
  let matched = false;
  const re = /(\d+)\s*(d|д|h|ч|m|м|s|с)(?![a-zа-яё0-9_])/gi;
  let m;
  while ((m = re.exec(text.toLowerCase())) !== null) {
    const n = parseInt(m[1], 10);
    const u = m[2];
    matched = true;
    if (u === "d" || u === "д") total += n * 86400;
    else if (u === "h" || u === "ч") total += n * 3600;
    else if (u === "m" || u === "м") total += n * 60;
    else if (u === "s" || u === "с") total += n;
  }
  return matched ? total : null;
}

export function parseUsageText(text) {
  const result = {
    gemini: { rem5hPct: null, reset5hSec: null, rem7dPct: null, reset7dSec: null },
    claudeGpt: { rem5hPct: null, reset5hSec: null, rem7dPct: null, reset7dSec: null },
    rawMatchedLines: [],
  };
  if (!text || !String(text).trim()) return result;

  let currentBucket = null;
  for (const rawLineIn of String(text).split(/\r?\n/)) {
    const rawLine = rawLineIn.trim();
    if (!rawLine) continue;
    const segments = (rawLine.includes(",") || rawLine.includes(";"))
      ? rawLine.split(/[,;]/).map((s) => s.trim()).filter(Boolean)
      : [rawLine];

    for (const line of segments) {
      const low = line.toLowerCase();

      if (["claude", "gpt", "anthropic", "openai"].some((k) => low.includes(k))) {
        currentBucket = "claudeGpt";
      } else if (low.includes("gemini")) {
        currentBucket = "gemini";
      }

      const bucket = currentBucket || "gemini";
      const pctMatch = line.match(/(\d+(?:[.,]\d+)?)\s*%/);
      if (!pctMatch) continue;

      const pctVal = parseFloat(pctMatch[1].replace(",", "."));
      const isUsed = ["used", "использ", "израсход"].some((k) => low.includes(k));
      const remPct = Math.round(Math.max(0.0, Math.min(100.0, isUsed ? 100.0 - pctVal : pctVal)) * 10) / 10;

      const is7d = ["7d", "7д", "week", "недел"].some((k) => low.includes(k));
      const is5h = ["5h", "5ч", "session", "сесс"].some((k) => low.includes(k));

      const durSource = line.replace(/(?<![a-zа-яё0-9_])(5h|5ч|7d|7д)(?![a-zа-яё0-9_])/gi, " ");
      const resetSec = parseDurationToSec(durSource);

      if (is7d) {
        result[bucket].rem7dPct = remPct;
        if (resetSec !== null) result[bucket].reset7dSec = resetSec;
        result.rawMatchedLines.push(line);
      } else if (is5h || result[bucket].rem5hPct === null) {
        result[bucket].rem5hPct = remPct;
        if (resetSec !== null) result[bucket].reset5hSec = resetSec;
        result.rawMatchedLines.push(line);
      } else if (result[bucket].rem7dPct === null) {
        result[bucket].rem7dPct = remPct;
        if (resetSec !== null) result[bucket].reset7dSec = resetSec;
        result.rawMatchedLines.push(line);
      }
    }
  }
  return result;
}

export function applySmartCalibration(
  bSub,
  windowKey,
  familyUsedUnits,
  cycleStartIso,
  remainingPct,
  nowTs = null,
  source = "manual",
  forceAbsolute = false,
  resetIso = null
) {
  const curNow = nowTs === null ? Date.now() / 1000.0 : Number(nowTs);
  const wSuf = windowKey === "5h" ? "5h" : "7d";
  const limitKey = `limit${wSuf}`;
  const remKey = `lastRealRemaining${wSuf}`;
  const obsKey = `lastObs${wSuf}`;
  const samplesKey = `samples${wSuf}`;
  const confKey = `confidence${wSuf}`;
  const offsetKey = `baselineOffset${wSuf}`;
  const offsetCycleKey = `baselineCycle${wSuf}Start`;

  const r2 = (v) => Math.round(v * 100) / 100;
  const r3 = (v) => Math.round(v * 1000) / 1000;
  const r4 = (v) => Math.round(v * 10000) / 10000;

  const rem = Math.max(0.0, Math.min(100.0, Number(remainingPct)));
  const realUsedPct = Math.max(0.0, 100.0 - rem);
  bSub[remKey] = r2(rem);

  const curLimit = Number(bSub[limitKey] || (wSuf === "5h" ? 96.0 : 320.0));
  let samples = Array.isArray(bSub[samplesKey]) ? [...bSub[samplesKey]] : [];
  const prevObs = bSub[obsKey] && typeof bSub[obsKey] === "object" ? bSub[obsKey] : null;

  let method = "baseline_only";
  let impliedLimit = null;
  let updatedCapacity = false;

  let sameCycle = false;
  if (prevObs !== null && curNow > Number(prevObs.ts || 0)) {
    if (resetIso && prevObs.resetIso) {
      sameCycle = prevObs.resetIso === resetIso;
    } else if (cycleStartIso && prevObs.cycleStart) {
      sameCycle = prevObs.cycleStart === cycleStartIso;
    }
  }

  if (sameCycle && prevObs !== null) {
    const deltaUnits = Number(familyUsedUnits) - Number(prevObs.familyUsedUnits || 0);
    const deltaPct = Number(prevObs.remainingPct || 0) - rem;
    if (source === "ls_auto") {
      if (deltaUnits >= 0.25 && deltaPct >= 0.5) {
        const [ppuMin, ppuMax] = wSuf === "5h" ? [0.15, 6.0] : [0.04, 2.0];
        const rawPpu = Math.max(ppuMin, Math.min(ppuMax, deltaPct / deltaUnits));
        const ppuKey = `pctPerUnit${wSuf}`;
        const prevPpu = Number(bSub[ppuKey] || 0);
        bSub[ppuKey] = r4(prevPpu > 0 ? 0.7 * prevPpu + 0.3 * rawPpu : rawPpu);
        method = "ls_rate";
      }
    } else {
      const minDeltaUnits = 0.15;
      const minDeltaPct = 2.5;
      const minImpl = wSuf === "5h" ? 10.0 : 30.0;
      const maxImpl = wSuf === "5h" ? 2000.0 : 8000.0;
      if (deltaUnits >= minDeltaUnits && deltaPct >= minDeltaPct) {
        const implied = deltaUnits / (deltaPct / 100.0);
        if (implied >= minImpl && implied <= maxImpl) {
          const weight = Math.min(3.0, Math.pow(deltaPct / 10.0, 1.5));
          samples.push({
            ts: curNow,
            impliedLimit: r3(implied),
            weight: r4(weight),
            source: "delta",
            deltaPct: r2(deltaPct),
          });
          method = "delta";
          impliedLimit = r3(implied);
        }
      }
    }
  }

  if (method === "baseline_only" && source !== "ls_auto") {
    const activeOffset = bSub[offsetCycleKey] === cycleStartIso ? Number(bSub[offsetKey] || 0) : 0.0;
    if (source === "auto_exhausted" && rem <= 1.0 && familyUsedUnits >= 0.65 * curLimit && activeOffset === 0.0) {
      const implied = Number(familyUsedUnits) / Math.max(0.01, realUsedPct / 100.0);
      if (implied >= 0.4 * curLimit && implied <= 3.0 * curLimit) {
        samples.push({
          ts: curNow,
          impliedLimit: r3(implied),
          weight: 1.5,
          source: "auto_exhausted",
          deltaPct: r2(realUsedPct),
        });
        method = "auto_exhausted";
        impliedLimit = r3(implied);
      }
    } else if ((forceAbsolute || samples.length === 0) && familyUsedUnits >= 5.0 && realUsedPct >= 10.0) {
      const implied = Number(familyUsedUnits) / (realUsedPct / 100.0);
      if (implied >= 10.0) {
        samples.push({
          ts: curNow,
          impliedLimit: r3(implied),
          weight: 0.25,
          source: "absolute",
          deltaPct: r2(realUsedPct),
        });
        method = "absolute";
        impliedLimit = r3(implied);
      }
    }
  }

  samples = samples.slice(-25);
  let newLimit = curLimit;
  let confidence = parseInt(bSub[confKey] || 0, 10);

  if (samples.length > 0) {
    let totalW = 0.0;
    let weightedSum = 0.0;
    for (const s of samples) {
      const ageDays = Math.max(0.0, (curNow - Number(s.ts || curNow)) / 86400.0);
      const decay = Math.pow(0.5, ageDays / 30.0);
      const w = Number(s.weight || 0) * decay;
      if (w > 0) {
        totalW += w;
        weightedSum += Number(s.impliedLimit || curLimit) * w;
      }
    }
    if (totalW > 0) {
      const allLsDelta = samples.every((s) => s.source === "ls_delta");
      if (allLsDelta && totalW < 0.35) {
        const defaultLimit = wSuf === "5h" ? 96.0 : 320.0;
        const priorW = 0.25;
        newLimit = Math.max(1.0, r3((defaultLimit * priorW + weightedSum) / (priorW + totalW)));
      } else {
        newLimit = Math.max(1.0, r3(weightedSum / totalW));
      }
      bSub[limitKey] = newLimit;
      updatedCapacity = method !== "baseline_only";
      confidence = Math.min(99, Math.round(100.0 * (1.0 - Math.exp(-totalW * 2.2))));
    }
  }

  bSub[samplesKey] = samples;
  bSub[confKey] = confidence;

  const targetUnits = newLimit * (realUsedPct / 100.0);
  const offset = r3(targetUnits - Number(familyUsedUnits));
  bSub[offsetKey] = offset;
  bSub[offsetCycleKey] = cycleStartIso;

  const shouldUpdateObs =
    prevObs === null ||
    !sameCycle ||
    method !== "baseline_only" ||
    rem < Number(prevObs.remainingPct || 0) - 0.01;
  if (shouldUpdateObs) {
    bSub[obsKey] = {
      ts: curNow,
      cycleStart: cycleStartIso,
      resetIso,
      familyUsedUnits: r3(Number(familyUsedUnits)),
      remainingPct: r4(rem),
    };
  }

  return {
    window: wSuf,
    updatedCapacity,
    method,
    impliedLimit,
    newLimit,
    baselineOffset: offset,
    confidence,
    sampleCount: samples.length,
  };
}

function extractLsWindows(bInfo, curNow) {
  if ((bInfo["5h"] && typeof bInfo["5h"] === "object") || (bInfo["7d"] && typeof bInfo["7d"] === "object")) {
    const out = [];
    for (const wk of ["5h", "7d"]) {
      if (bInfo[wk] && typeof bInfo[wk] === "object") out.push([wk, bInfo[wk]]);
    }
    return out;
  }
  const resetIso = String(bInfo.resetTime || "").trim();
  const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;
  if (resetTs > curNow) {
    const wk = resetTs - curNow <= WINDOW_5H_SEC + 300 ? "5h" : "7d";
    return [[wk, bInfo]];
  }
  if (!resetIso || resetIso.startsWith("1970-") || resetTs <= 0.0) {
    return [["5h", bInfo]];
  }
  return [];
}

export function previewSubWithLsBounds(sub, lsSnapshot, nowTs = null) {
  const cloned = { ...(sub || {}) };
  for (const bkey of ["gemini", "claudeGpt"]) {
    cloned[bkey] = { ...(cloned[bkey] || {}) };
  }
  if (!lsSnapshot || typeof lsSnapshot !== "object") return cloned;
  const bucketsIn = lsSnapshot.buckets;
  if (!bucketsIn || typeof bucketsIn !== "object") return cloned;
  const curNow = nowTs === null ? Date.now() / 1000.0 : Number(nowTs);
  for (const bkey of ["gemini", "claudeGpt"]) {
    const bInfo = bucketsIn[bkey];
    if (!bInfo || typeof bInfo !== "object") continue;
    const bSub = cloned[bkey];
    for (const [winKey, wInfo] of extractLsWindows(bInfo, curNow)) {
      const resetIso = String(wInfo.resetTime || "").trim();
      const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;
      if (resetTs > curNow) {
        if (winKey === "5h") {
          bSub.session5hEnd = resetIso;
          bSub.session5hStart = utcIso(resetTs - WINDOW_5H_SEC);
        } else {
          bSub.weekly7dEnd = resetIso;
          bSub.weekly7dStart = utcIso(resetTs - WINDOW_7D_SEC);
        }
      }
    }
  }
  return cloned;
}

export function applyLsSnapshotToSub(sub, lsSnapshot, isAdminAccount, poolTracked, nowTs = null) {
  if (!lsSnapshot || typeof lsSnapshot !== "object") {
    return { applied: false, reason: "empty" };
  }
  const bucketsIn = lsSnapshot.buckets;
  if (!bucketsIn || typeof bucketsIn !== "object" || Object.keys(bucketsIn).length === 0) {
    return { applied: false, reason: "no_buckets" };
  }

  const curNow = nowTs === null ? Date.now() / 1000.0 : Number(nowTs);
  const googleEmail = String(lsSnapshot.googleEmail || "").trim().toLowerCase();
  let primaryEmail = String(sub.primaryGoogleEmail || "").trim().toLowerCase();

  if (!googleEmail && !isAdminAccount && primaryEmail) {
    const knownResets = new Set();
    for (const bk of ["gemini", "claudeGpt"]) {
      const bs = sub[bk] && typeof sub[bk] === "object" ? sub[bk] : {};
      for (const rk of ["live5hResetIso", "live7dResetIso"]) {
        if (bs[rk]) knownResets.add(String(bs[rk]));
      }
    }
    let matchedReset = false;
    for (const bk of ["gemini", "claudeGpt"]) {
      const bi = bucketsIn[bk];
      if (bi && typeof bi === "object") {
        for (const [, wi] of extractLsWindows(bi, curNow)) {
          const rt = String(wi.resetTime || "").trim();
          if (rt && knownResets.has(rt)) {
            matchedReset = true;
            break;
          }
        }
      }
      if (matchedReset) break;
    }
    if (!matchedReset) {
      return { applied: false, ignored: "missing_email_non_admin" };
    }
  }

  if (googleEmail) {
    if (isAdminAccount || !primaryEmail) {
      sub.primaryGoogleEmail = googleEmail;
      primaryEmail = googleEmail;
    } else if (primaryEmail !== googleEmail) {
      return { applied: false, ignored: "non_primary_email", googleEmail };
    }
  }

  const results = [];
  for (const bkey of ["gemini", "claudeGpt"]) {
    const bInfo = bucketsIn[bkey];
    if (!bInfo || typeof bInfo !== "object") continue;
    if (!sub[bkey] || typeof sub[bkey] !== "object") sub[bkey] = {};
    const bSub = sub[bkey];
    const tracked = (poolTracked && poolTracked[bkey]) || {};

    for (const [winKey, wInfo] of extractLsWindows(bInfo, curNow)) {
      const rawFrac = wInfo.remainingFraction !== undefined && wInfo.remainingFraction !== null
        ? Number(wInfo.remainingFraction)
        : 1.0;
      const remFrac = Math.max(0.0, Math.min(1.0, rawFrac));
      const remPct = Math.round(remFrac * 1000000) / 10000;
      const resetIso = String(wInfo.resetTime || "").trim();
      const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;

      const is5h = winKey === "5h";
      const endK = is5h ? "session5hEnd" : "weekly7dEnd";
      const startK = is5h ? "session5hStart" : "weekly7dStart";
      const offK = is5h ? "baselineOffset5h" : "baselineOffset7d";
      const offCK = is5h ? "baselineCycle5hStart" : "baselineCycle7dStart";
      const liveRemK = is5h ? "live5hRemainingPct" : "live7dRemainingPct";
      const liveRstK = is5h ? "live5hResetIso" : "live7dResetIso";
      const liveUpdK = is5h ? "live5hUpdatedAt" : "live7dUpdatedAt";
      const lastRemK = is5h ? "lastRealRemaining5h" : "lastRealRemaining7d";
      const limK = is5h ? "limit5h" : "limit7d";
      const confK = is5h ? "confidence5h" : "confidence7d";
      const smpK = is5h ? "samples5h" : "samples7d";
      const splitK = is5h ? "baselineSplit5h" : "baselineSplit7d";

      if ((!resetIso || resetIso.startsWith("1970-") || resetTs <= 0.0) && remPct >= 99.9) {
        bSub[endK] = null;
        bSub[startK] = null;
        bSub[offK] = 0.0;
        bSub[offCK] = null;
        delete bSub[splitK];
        bSub[liveRemK] = 100.0;
        bSub[liveRstK] = null;
        bSub[liveUpdK] = utcIso(curNow);
        bSub[lastRemK] = 100.0;
        results.push({
          bucket: bkey,
          window: winKey,
          updatedCapacity: false,
          method: "idle_100",
          impliedLimit: null,
          newLimit: Number(bSub[limK] || (is5h ? 96.0 : 320.0)),
          baselineOffset: 0.0,
          confidence: parseInt(bSub[confK] || 0, 10),
          sampleCount: Array.isArray(bSub[smpK]) ? bSub[smpK].length : 0,
        });
        continue;
      }

      if (resetTs <= curNow) continue;

      const winSec = is5h ? WINDOW_5H_SEC : WINDOW_7D_SEC;
      const cycleStartIso = utcIso(resetTs - winSec);
      if (bSub[endK] && bSub[endK] !== resetIso) {
        bSub[offK] = 0.0;
        bSub[offCK] = null;
        delete bSub[splitK];
      }
      bSub[endK] = resetIso;
      bSub[startK] = cycleStartIso;
      bSub[liveRemK] = remPct;
      bSub[liveRstK] = resetIso;
      bSub[liveUpdK] = utcIso(curNow);
      const trackedVal = Number((is5h ? tracked.tracked5h : tracked.tracked7d) || 0);
      const res = applySmartCalibration(
        bSub,
        winKey,
        trackedVal,
        cycleStartIso,
        remPct,
        curNow,
        "ls_auto",
        false,
        resetIso
      );
      results.push({ bucket: bkey, ...res });
    }
  }

  if (results.length > 0) {
    sub.calibrated = true;
    sub.lastCalibratedAt = utcIso(curNow);
    sub.lastLsSyncAt = utcIso(curNow);
    sub.lastCalibrationResult = results;
  }

  return { applied: results.length > 0, results };
}

export function evaluatePolicy(accountStatus, rawModel = "", isSubagentHeavy = false) {
  const displayName = String(accountStatus.displayName || accountStatus.id || "Аккаунт");
  const enabled = Boolean(accountStatus.enabled ?? true);
  let mode = String(accountStatus.enforcementMode || "hard_block");
  if (!ENFORCEMENT_MODES.includes(mode)) mode = "hard_block";

  const warn1 = Number(accountStatus.warnPct1 || 80.0);
  const warn2 = Number(accountStatus.warnPct2 || 95.0);
  const bucket = classifyBucket(rawModel);
  const bucketLabel = bucket === "claudeGpt" ? "Claude / GPT" : "Gemini";

  if (!enabled) {
    return {
      action: "block",
      bucket,
      window: null,
      usedPctOfPersonal: 100.0,
      usedPctOfPlan: 0.0,
      resetInSec: 0,
      thresholdBucket: "disabled",
      reason: `⛔ Доступ для аккаунта «${displayName}» временно приостановлен администратором.`,
    };
  }

  const bData = accountStatus[bucket] || {};
  const w5 = bData.session5h || {};
  const w7 = bData.weekly7d || {};

  const p5 = Number(w5.personalPct || 0.0);
  const p7 = Number(w7.personalPct || 0.0);

  let winKey, winLabel, win, personalPct;
  if (p7 >= p5) {
    winKey = "7d";
    winLabel = "7-дневный";
    win = w7;
    personalPct = p7;
  } else {
    winKey = "5h";
    winLabel = "5-часовой";
    win = w5;
    personalPct = p5;
  }

  const sharePct = Number(win.sharePct || 50.0);
  const usedOfPlan = Number(win.planPct || 0.0);
  const resetInSec = parseInt(win.resetInSec || 0, 10);
  const resetStr = resetInSec > 0 ? formatDurationRu(resetInSec) : "после начала нового цикла";
  const heavy = isHeavyModel(rawModel) || Boolean(isSubagentHeavy);

  const r1 = (v) => Math.round(v * 10) / 10;

  if (personalPct >= 100.0) {
    if (mode === "hard_block") {
      return {
        action: "block",
        bucket,
        window: winKey,
        usedPctOfPersonal: r1(personalPct),
        usedPctOfPlan: r1(usedOfPlan),
        resetInSec,
        thresholdBucket: "100",
        reason:
          `⛔ Лимит Family Quota Guard исчерпан (${displayName}): ` +
          `пул ${bucketLabel} (${winLabel}) использован на ${personalPct.toFixed(1)}% ` +
          `от вашей квоты (${sharePct.toFixed(0)}% подписки). Сброс через ${resetStr}.`,
      };
    }
    if (mode === "heavy_only_block") {
      if (heavy) {
        return {
          action: "block",
          bucket,
          window: winKey,
          usedPctOfPersonal: r1(personalPct),
          usedPctOfPlan: r1(usedOfPlan),
          resetInSec,
          thresholdBucket: "100_heavy",
          reason:
            `⛔ Тяжёлая модель (${rawModel || "Pro/Claude"}) заблокирована (${displayName}): ` +
            `пул ${bucketLabel} (${winLabel}) достиг ${personalPct.toFixed(1)}% вашей квоты (${sharePct.toFixed(0)}% подписки). ` +
            `Переключитесь на лёгкую модель (Flash / Hydrogen) или дождитесь сброса через ${resetStr}.`,
        };
      }
      return {
        action: "warn",
        bucket,
        window: winKey,
        usedPctOfPersonal: r1(personalPct),
        usedPctOfPlan: r1(usedOfPlan),
        resetInSec,
        thresholdBucket: "100_light_ok",
        reason:
          `⚠️ **Family Quota Guard (${displayName}):** пул ${bucketLabel} (${winLabel}) достиг ` +
          `${personalPct.toFixed(1)}% вашей квоты. Тяжёлые модели заблокированы, но лёгкая модель (\`${rawModel}\`) разрешена.`,
      };
    }
    return {
      action: "warn",
      bucket,
      window: winKey,
      usedPctOfPersonal: r1(personalPct),
      usedPctOfPlan: r1(usedOfPlan),
      resetInSec,
      thresholdBucket: "100_warn",
      reason:
        `⚠️ **Family Quota Guard (${displayName}):** пул ${bucketLabel} (${winLabel}) достиг ` +
        `${personalPct.toFixed(1)}% вашей квоты (${sharePct.toFixed(0)}% подписки). Сброс через ${resetStr}.`,
    };
  }

  if (personalPct >= warn2) {
    return {
      action: "warn",
      bucket,
      window: winKey,
      usedPctOfPersonal: r1(personalPct),
      usedPctOfPlan: r1(usedOfPlan),
      resetInSec,
      thresholdBucket: "w2",
      reason:
        `⚠️ **Family Quota Guard (${displayName}):** использовано ${personalPct.toFixed(1)}% лимита ` +
        `${bucketLabel} (${winLabel}, квота ${sharePct.toFixed(0)}%). Сброс через ${resetStr}.`,
    };
  }

  if (personalPct >= warn1) {
    return {
      action: "warn",
      bucket,
      window: winKey,
      usedPctOfPersonal: r1(personalPct),
      usedPctOfPlan: r1(usedOfPlan),
      resetInSec,
      thresholdBucket: "w1",
      reason:
        `⚡ **Family Quota Guard (${displayName}):** использовано ${personalPct.toFixed(1)}% лимита ` +
        `${bucketLabel} (${winLabel}, квота ${sharePct.toFixed(0)}%).`,
    };
  }

  return {
    action: "allow",
    bucket,
    window: winKey,
    usedPctOfPersonal: r1(personalPct),
    usedPctOfPlan: r1(usedOfPlan),
    resetInSec,
    thresholdBucket: null,
    reason: "",
  };
}
