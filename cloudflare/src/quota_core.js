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
  ultra_5x: { label: "Google AI Ultra (5x)", limit5h: 47.6, limit7d: 247.1 },
  ultra_20x: { label: "Google AI Ultra (20x)", limit5h: 190.4, limit7d: 988.4 },
  pro: { label: "Google AI Pro", limit5h: 9.52, limit7d: 49.42 },
  custom: { label: "Custom", limit5h: 47.6, limit7d: 247.1 },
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

export function computeCycleBounds(eventsTs, anchorIso, durationSec, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : nowSec;
  const sortedTs = eventsTs.filter((t) => t <= curNow).sort((a, b) => a - b);
  const anchorTs = anchorIso ? parseIsoTs(anchorIso) : 0.0;

  if (anchorTs > 0) {
    let cycleStart = anchorTs;
    while (curNow >= cycleStart + durationSec) {
      const boundary = cycleStart + durationSec;
      const nextTs = sortedTs.find((t) => t >= boundary);
      if (nextTs === undefined) return [null, 0, false];
      cycleStart = nextTs;
    }
    const activeTs = sortedTs.filter((t) => t >= cycleStart && t <= curNow);
    const active = activeTs.length > 0 || curNow < anchorTs + durationSec;
    const resetInSec = active ? Math.max(0, Math.floor(cycleStart + durationSec - curNow)) : 0;
    return [cycleStart, resetInSec, active];
  }

  const cutoff = curNow - durationSec;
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
  forceAbsolute = false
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

  const r1 = (v) => Math.round(v * 10) / 10;
  const r3 = (v) => Math.round(v * 1000) / 1000;
  const r4 = (v) => Math.round(v * 10000) / 10000;

  const rem = Math.max(0.0, Math.min(99.9, Number(remainingPct)));
  const realUsedPct = 100.0 - rem;
  bSub[remKey] = r1(rem);

  const curLimit = Number(bSub[limitKey] || (wSuf === "5h" ? 47.6 : 247.1));
  let samples = Array.isArray(bSub[samplesKey]) ? [...bSub[samplesKey]] : [];
  const prevObs = bSub[obsKey] && typeof bSub[obsKey] === "object" ? bSub[obsKey] : null;

  let method = "baseline_only";
  let impliedLimit = null;
  let updatedCapacity = false;

  if (
    prevObs !== null &&
    cycleStartIso &&
    prevObs.cycleStart === cycleStartIso &&
    curNow > Number(prevObs.ts || 0)
  ) {
    const deltaUnits = Number(familyUsedUnits) - Number(prevObs.familyUsedUnits || 0);
    const deltaPct = Number(prevObs.remainingPct || 0) - rem;
    if (deltaUnits > 0.05 && deltaPct >= 3.0) {
      const implied = deltaUnits / (deltaPct / 100.0);
      if (implied >= 1.0 && implied <= curLimit * 5.0) {
        const weight = Math.pow(deltaPct / 100.0, 2) * 1.5;
        samples.push({
          ts: curNow,
          impliedLimit: r3(implied),
          weight: r4(weight),
          source: "delta",
          deltaPct: r1(deltaPct),
        });
        method = "delta";
        impliedLimit = r3(implied);
      }
    }
  }

  if (method === "baseline_only") {
    const hasNonzeroBaseline =
      bSub[offsetCycleKey] === cycleStartIso && Number(bSub[offsetKey] || 0) > 0;
    if (source === "auto_exhausted" && familyUsedUnits > 0) {
      const implied = realUsedPct > 0 ? Number(familyUsedUnits) / (realUsedPct / 100.0) : 0;
      if (implied >= 0.2 * curLimit && implied <= 3.0 * curLimit) {
        samples.push({
          ts: curNow,
          impliedLimit: r3(implied),
          weight: 2.0,
          source: "auto_exhausted",
          deltaPct: r1(realUsedPct),
        });
        method = "auto_exhausted";
        impliedLimit = r3(implied);
      }
    } else if (
      familyUsedUnits > 0 &&
      realUsedPct >= 5.0 &&
      (forceAbsolute || !hasNonzeroBaseline || samples.length === 0)
    ) {
      const implied = Number(familyUsedUnits) / (realUsedPct / 100.0);
      if (implied >= 1.0) {
        let weight = Math.pow(realUsedPct / 100.0, 2);
        if (realUsedPct < 15.0) weight *= 0.5;
        samples.push({
          ts: curNow,
          impliedLimit: r3(implied),
          weight: r4(weight),
          source: "absolute",
          deltaPct: r1(realUsedPct),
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
      newLimit = Math.max(1.0, r3(weightedSum / totalW));
      bSub[limitKey] = newLimit;
      updatedCapacity = method !== "baseline_only";
      confidence = Math.min(99, Math.round(100.0 * (1.0 - Math.exp(-totalW * 2.2))));
    }
  }

  bSub[samplesKey] = samples;
  bSub[confKey] = confidence;

  const targetUnits = newLimit * (realUsedPct / 100.0);
  const offset = Math.max(0.0, r3(targetUnits - Number(familyUsedUnits)));
  bSub[offsetKey] = offset;
  bSub[offsetCycleKey] = cycleStartIso;

  bSub[obsKey] = {
    ts: curNow,
    cycleStart: cycleStartIso,
    familyUsedUnits: r3(Number(familyUsedUnits)),
    remainingPct: r1(rem),
  };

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
