/**
 * Exact JS port of shared/quota_core.py (v4.0) for Cloudflare Workers.
 * All quota percentages come directly from Google Antigravity Language Server.
 */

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
  "3p",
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
  ultra_5x: { label: "Google AI Ultra (5x)" },
  ultra_20x: { label: "Google AI Ultra (20x)" },
  pro: { label: "Google AI Pro" },
  custom: { label: "Custom" },
};

export const ENFORCEMENT_MODES = ["hard_block", "heavy_only_block", "warn_only"];

export const WINDOW_5H_SEC = 5 * 3600;
export const WINDOW_7D_SEC = 7 * 86400;
export const BUCKETS = ["gemini", "claudeGpt"];
export const WINDOWS = ["5h", "7d"];

function r1(v) {
  return Math.round(v * 10) / 10;
}

function r2(v) {
  return Math.round(v * 100) / 100;
}

function r4(v) {
  return Math.round(v * 10000) / 10000;
}

export function classifyBucket(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  return CLAUDE_GPT_KEYWORDS.some((kw) => low.includes(kw)) ? "claudeGpt" : "gemini";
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
  const s = String(tsStr).trim();
  if (!s) return 0.0;
  const ms = Date.parse(s);
  return Number.isFinite(ms) ? ms / 1000.0 : 0.0;
}

export function utcIso(tsSec = null) {
  const ms = tsSec === null ? Date.now() : Number(tsSec) * 1000;
  return new Date(ms).toISOString();
}

export function cleanResetIso(resetIso) {
  const s = String(resetIso || "").trim();
  if (!s || s.startsWith("1970-")) return "";
  return s;
}

export function isCycleExpired(resetIso, nowTs = null) {
  const s = cleanResetIso(resetIso);
  if (!s) return false;
  const curNow = nowTs === null ? Date.now() / 1000.0 : Number(nowTs);
  const ts = parseIsoTs(s);
  return ts > 0.0 && ts <= curNow;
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

export function parseDurationToSec(text) {
  if (!text) return null;
  let total = 0;
  let matched = false;
  const re = /(\d+)\s*(d|д|h|ч|m|м|s|с)(?![a-zа-яё0-9_])/gi;
  let m;
  while ((m = re.exec(String(text).toLowerCase())) !== null) {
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
    const segments =
      rawLine.includes(",") || rawLine.includes(";")
        ? rawLine
            .split(/[,;]/)
            .map((s) => s.trim())
            .filter(Boolean)
        : [rawLine];

    for (const line of segments) {
      const low = line.toLowerCase();
      if (["claude", "gpt", "anthropic", "openai", "3p"].some((k) => low.includes(k))) {
        currentBucket = "claudeGpt";
      } else if (low.includes("gemini")) {
        currentBucket = "gemini";
      }
      const bucket = currentBucket || "gemini";
      const pctMatch = line.match(/(\d+(?:[.,]\d+)?)\s*%/);
      if (!pctMatch) continue;

      const pctVal = parseFloat(pctMatch[1].replace(",", "."));
      const isUsed = ["used", "использ", "израсход"].some((k) => low.includes(k));
      const remPct = r2(Math.max(0.0, Math.min(100.0, isUsed ? 100.0 - pctVal : pctVal)));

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

export function extractLsWindows(bInfo, curNow) {
  if (!bInfo || typeof bInfo !== "object") return [];
  if ((bInfo["5h"] && typeof bInfo["5h"] === "object") || (bInfo["7d"] && typeof bInfo["7d"] === "object")) {
    return WINDOWS.filter((wk) => bInfo[wk] && typeof bInfo[wk] === "object").map((wk) => [wk, bInfo[wk]]);
  }
  if (!("remainingFraction" in bInfo) && !("remaining_fraction" in bInfo)) return [];
  const resetIso = cleanResetIso(bInfo.resetTime ?? bInfo.reset_time);
  const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;
  if (resetTs > curNow) {
    const wk = resetTs - curNow <= WINDOW_5H_SEC + 300 ? "5h" : "7d";
    return [[wk, bInfo]];
  }
  if (!resetIso) {
    return [["5h", bInfo]];
  }
  return [];
}

export function computeGoogleSyncDeltas(
  sub,
  lsSnapshot,
  accountId,
  isAdmin,
  clientDeltas = null,
  clientPreTs = 0.0,
  isTurnSync = false,
  activeBucket = "",
  nowTs = null
) {
  if (!lsSnapshot || typeof lsSnapshot !== "object") {
    return { applied: false, ignored: "empty", resetWindows: [], deltas: [] };
  }
  const bucketsIn = lsSnapshot.buckets;
  if (!bucketsIn || typeof bucketsIn !== "object" || Object.keys(bucketsIn).length === 0) {
    return { applied: false, ignored: "no_buckets", resetWindows: [], deltas: [] };
  }

  const curNow = nowTs === null ? Date.now() / 1000.0 : Number(nowTs);
  const googleEmail = String(lsSnapshot.googleEmail || "").trim().toLowerCase();
  let primaryEmail = String(sub.primaryGoogleEmail || "").trim().toLowerCase();

  if (!googleEmail && !isAdmin && primaryEmail) {
    const knownResets = new Set();
    for (const bk of BUCKETS) {
      const bs = sub[bk] && typeof sub[bk] === "object" ? sub[bk] : {};
      for (const rk of ["live5hResetIso", "live7dResetIso"]) {
        const val = cleanResetIso(bs[rk]);
        if (val) knownResets.add(val);
      }
    }
    let matchedReset = false;
    for (const bk of BUCKETS) {
      const bi = bucketsIn[bk];
      if (bi && typeof bi === "object") {
        for (const [, wi] of extractLsWindows(bi, curNow)) {
          const rt = cleanResetIso(wi.resetTime ?? wi.reset_time);
          if (rt && knownResets.has(rt)) {
            matchedReset = true;
            break;
          }
        }
      }
      if (matchedReset) break;
    }
    if (knownResets.size > 0 && !matchedReset) {
      return { applied: false, ignored: "missing_email_non_admin", resetWindows: [], deltas: [] };
    }
  }

  if (googleEmail) {
    if (isAdmin || !primaryEmail) {
      sub.primaryGoogleEmail = googleEmail;
      primaryEmail = googleEmail;
    } else if (primaryEmail !== googleEmail) {
      return { applied: false, ignored: "non_primary_email", resetWindows: [], deltas: [] };
    }
  }

  const resetWindows = [];
  const deltasOut = [];
  let appliedAny = false;

  for (const bkey of BUCKETS) {
    const bInfo = bucketsIn[bkey];
    if (!bInfo || typeof bInfo !== "object") continue;
    sub[bkey] = sub[bkey] && typeof sub[bkey] === "object" ? sub[bkey] : {};
    const bSub = sub[bkey];
    const cBDeltas = clientDeltas && typeof clientDeltas === "object" ? clientDeltas[bkey] : null;

    for (const [winKey, wInfo] of extractLsWindows(bInfo, curNow)) {
      let rawRf = wInfo.remainingFraction;
      if (rawRf === undefined || rawRf === null) rawRf = wInfo.remaining_fraction;
      const rstNew = cleanResetIso(wInfo.resetTime ?? wInfo.reset_time);
      let remFrac;
      if (rawRf === undefined || rawRf === null) {
        remFrac = rstNew && parseIsoTs(rstNew) > curNow ? 0.0 : 1.0;
      } else {
        const parsed = Number(rawRf);
        if (!Number.isFinite(parsed)) continue;
        remFrac = Math.max(0.0, Math.min(1.0, parsed));
      }
      const remNew = r4(remFrac * 100.0);

      if (rstNew && parseIsoTs(rstNew) > 0 && parseIsoTs(rstNew) <= curNow) {
        continue;
      }

      const is5h = winKey === "5h";
      const liveRemK = is5h ? "live5hRemainingPct" : "live7dRemainingPct";
      const liveRstK = is5h ? "live5hResetIso" : "live7dResetIso";
      const liveUpdK = is5h ? "live5hUpdatedAt" : "live7dUpdatedAt";
      const initBaseK = is5h ? "initialBaseline5hPct" : "initialBaseline7dPct";
      const lastSyncTsK = is5h ? "lastSyncTs5h" : "lastSyncTs7d";
      const lastSyncAccK = is5h ? "lastSyncAcc5h" : "lastSyncAcc7d";

      const remOldRaw = bSub[liveRemK];
      let remOld = remOldRaw !== undefined && remOldRaw !== null ? Number(remOldRaw) : null;
      const rstOld = cleanResetIso(bSub[liveRstK]);

      const idle100 = !rstNew && remNew >= 99.9;
      const rstOldTs = rstOld ? parseIsoTs(rstOld) : 0.0;
      const rstNewTs = rstNew ? parseIsoTs(rstNew) : 0.0;

      let isNewCycle = false;
      if (idle100) {
        if (rstOld || (remOld !== null && remOld < 99.9) || Number(bSub[initBaseK] || 0) > 0) {
          isNewCycle = true;
        }
      } else if (rstOld && rstOldTs > 0 && rstOldTs <= curNow) {
        isNewCycle = true;
      } else if (rstOld && rstNew && Math.abs(rstNewTs - rstOldTs) > 1800.0) {
        isNewCycle = true;
      } else if (remOld !== null && remNew > remOld + 3.0) {
        isNewCycle = true;
      }

      if (isNewCycle) {
        resetWindows.push([bkey, winKey, rstNew]);
        bSub[initBaseK] = 0.0;
        remOld = 100.0;
      }

      const usedNew = r4(Math.max(0.0, 100.0 - remNew));
      let attributedDelta = 0.0;

      if (idle100) {
        attributedDelta = 0.0;
        bSub[initBaseK] = 0.0;
      } else {
        const cdRaw = cBDeltas && typeof cBDeltas === "object" ? cBDeltas[winKey] : null;
        let cdVal = null;
        if (cdRaw !== undefined && cdRaw !== null && typeof cdRaw !== "boolean") {
          const parsedCd = Number(cdRaw);
          if (Number.isFinite(parsedCd) && parsedCd >= 0.0) {
            cdVal = Math.min(100.0, parsedCd);
          }
        }

        if (remOld === null) {
          if (isTurnSync && cdVal !== null) {
            attributedDelta = r4(Math.min(usedNew, cdVal));
            bSub[initBaseK] = r4(Math.max(0.0, usedNew - attributedDelta));
          } else {
            attributedDelta = 0.0;
            bSub[initBaseK] = usedNew;
          }
        } else {
          const serverDrop = Math.max(0.0, r4(remOld - remNew));
          if (!isTurnSync) {
            attributedDelta = 0.0;
            if (serverDrop > 0.0) {
              bSub[initBaseK] = r4(Number(bSub[initBaseK] || 0.0) + serverDrop);
            }
          } else if (cdVal !== null) {
            const lastTsPrev = Number(bSub[lastSyncTsK] || 0.0);
            const lastAccPrev = String(bSub[lastSyncAccK] || "");
            const preTs = Number(clientPreTs || 0.0);
            const otherSynced = preTs > 0.0 && lastTsPrev > preTs && lastAccPrev !== accountId;
            attributedDelta = r4(otherSynced ? Math.min(serverDrop, cdVal) : cdVal);
            if (serverDrop > attributedDelta) {
              bSub[initBaseK] = r4(Number(bSub[initBaseK] || 0.0) + (serverDrop - attributedDelta));
            }
          } else {
            attributedDelta = serverDrop;
          }
        }
      }

      bSub[liveRemK] = remNew;
      bSub[liveRstK] = rstNew || null;
      bSub[liveUpdK] = utcIso(curNow);
      bSub[lastSyncTsK] = curNow;
      bSub[lastSyncAccK] = accountId;
      appliedAny = true;
      deltasOut.push({
        bucket: bkey,
        window: winKey,
        deltaPlanPct: attributedDelta,
        resetIso: rstNew,
        remainingPct: remNew,
        isNewCycle,
      });
    }
  }

  if (appliedAny) {
    sub.calibrated = true;
    sub.lastLsSyncAt = utcIso(curNow);
  }

  return { applied: appliedAny, ignored: null, resetWindows, deltas: deltasOut };
}

export function evaluatePolicy(accountStatus, rawModel = "", isSubagentHeavy = false) {
  const displayName = String(accountStatus.displayName || accountStatus.id || "Аккаунт");
  const enabled = Boolean(accountStatus.enabled ?? true);
  let mode = String(accountStatus.enforcementMode || "hard_block");
  if (!ENFORCEMENT_MODES.includes(mode)) mode = "hard_block";

  const warn1 = Number(accountStatus.warnPct1 || 80.0);
  const warn2 = Number(accountStatus.warnPct2 || 95.0);
  const blockHeavySub = Boolean(accountStatus.blockHeavySubagents ?? true);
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
  const g5Rem = w5.familyRemainingPct !== undefined && w5.familyRemainingPct !== null ? Number(w5.familyRemainingPct) : 100.0;
  const g7Rem = w7.familyRemainingPct !== undefined && w7.familyRemainingPct !== null ? Number(w7.familyRemainingPct) : 100.0;
  const heavy = isHeavyModel(rawModel) || Boolean(isSubagentHeavy);

  let exhaustedWin = null;
  if (w5.quotaSource === "google_ls" && g5Rem <= 0.2) {
    exhaustedWin = ["5h", "5-часовой", w5, g5Rem];
  } else if (w7.quotaSource === "google_ls" && g7Rem <= 0.2) {
    exhaustedWin = ["7d", "7-дневный", w7, g7Rem];
  }

  if (exhaustedWin) {
    const [wk, wl, wobj, rem] = exhaustedWin;
    const rstSec = parseInt(wobj.resetInSec || 0, 10);
    const rstStr = rstSec > 0 ? formatDurationRu(rstSec) : "после сброса Google";
    if (mode === "hard_block" || (mode === "heavy_only_block" && heavy)) {
      return {
        action: "block",
        bucket,
        window: wk,
        usedPctOfPersonal: r1(Number(wobj.personalPct || 0.0)),
        usedPctOfPlan: r1(Number(wobj.planPct || 0.0)),
        resetInSec: rstSec,
        thresholdBucket: "google_exhausted",
        reason: `⛔ Общий пул Google (${bucketLabel}, ${wl}) исчерпан (осталось ${rem.toFixed(1)}%). Сброс через ${rstStr}.`,
      };
    }
    return {
      action: "warn",
      bucket,
      window: wk,
      usedPctOfPersonal: r1(Number(wobj.personalPct || 0.0)),
      usedPctOfPlan: r1(Number(wobj.planPct || 0.0)),
      resetInSec: rstSec,
      thresholdBucket: "google_exhausted_warn",
      reason: `⚠️ **Family Quota Guard:** общий пул Google (${bucketLabel}, ${wl}) почти исчерпан (осталось ${rem.toFixed(1)}%). Сброс через ${rstStr}.`,
    };
  }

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

  if (isSubagentHeavy && blockHeavySub && personalPct >= warn1 && (mode === "hard_block" || mode === "heavy_only_block")) {
    return {
      action: "block",
      bucket,
      window: winKey,
      usedPctOfPersonal: r1(personalPct),
      usedPctOfPlan: r1(usedOfPlan),
      resetInSec,
      thresholdBucket: "heavy_subagent_warn",
      reason: `⛔ Тяжёлый субагент (${rawModel || "Pro/Claude"}) заблокирован (${displayName}): использовано ${personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}, порог ${warn1.toFixed(0)}%). Переключитесь на лёгкую модель (Flash / Hydrogen) или дождитесь сброса через ${resetStr}.`,
    };
  }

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
        reason: `⛔ Лимит Family Quota Guard исчерпан (${displayName}): пул ${bucketLabel} (${winLabel}) использован на ${personalPct.toFixed(1)}% от вашей квоты (${sharePct.toFixed(0)}% подписки). Сброс через ${resetStr}.`,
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
          reason: `⛔ Тяжёлая модель (${rawModel || "Pro/Claude"}) заблокирована (${displayName}): пул ${bucketLabel} (${winLabel}) достиг ${personalPct.toFixed(1)}% вашей квоты (${sharePct.toFixed(0)}% подписки). Переключитесь на лёгкую модель (Flash / Hydrogen) или дождитесь сброса через ${resetStr}.`,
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
        reason: `⚠️ **Family Quota Guard (${displayName}):** пул ${bucketLabel} (${winLabel}) достиг ${personalPct.toFixed(1)}% вашей квоты. Тяжёлые модели заблокированы, но лёгкая модель (\`${rawModel}\`) разрешена.`,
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
      reason: `⚠️ **Family Quota Guard (${displayName}):** пул ${bucketLabel} (${winLabel}) достиг ${personalPct.toFixed(1)}% вашей квоты (${sharePct.toFixed(0)}% подписки). Сброс через ${resetStr}.`,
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
      reason: `⚠️ **Family Quota Guard (${displayName}):** использовано ${personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}, квота ${sharePct.toFixed(0)}%). Сброс через ${resetStr}.`,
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
      reason: `⚡ **Family Quota Guard (${displayName}):** использовано ${personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}, квота ${sharePct.toFixed(0)}%).`,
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
