/**
 * Family Quota Guard v5.0 ("Zero-Drift Edition")
 * Pure deterministic quota accounting, activity-weighted attribution,
 * strict pie invariant, manual unattributed distribution, and policy matrix.
 */

export const APP_VERSION = "5.0.0";
export const BUCKETS = ["gemini", "claudeGpt"];
export const WINDOWS = ["5h", "7d"];
export const POOL_KEYS = ["gemini_5h", "gemini_7d", "claudeGpt_5h", "claudeGpt_7d"];
export const ENFORCEMENT_MODES = ["hard_block", "heavy_only_block", "warn_only"];

export const WINDOW_5H_SEC = 5 * 3600;
export const ACTIVE_LEASE_TTL_SEC = 180.0;
export const STOPPED_SETTLE_SEC = 45.0;
export const RESET_SHIFT_SEC = 1800.0;
export const BIG_JUMP_RESET_PCT = 2.0;

export const MEMBER_PALETTE = [
  "#4f8cff",
  "#22c55e",
  "#f59e0b",
  "#ec4899",
  "#a855f7",
  "#06b6d4",
  "#f97316",
  "#14b8a6",
];

export const SUBSCRIPTION_PRESETS = {
  ultra_5x: { label: "Google AI Ultra (5x)" },
  ultra_20x: { label: "Google AI Ultra (20x)" },
  pro: { label: "Google AI Pro" },
  team_premium: { label: "Gemini Team Premium" },
  team_standard: { label: "Gemini Team Standard" },
  custom: { label: "Custom" },
};

const CLAUDE_GPT_KEYWORDS = [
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

const LIGHT_MODEL_KEYWORDS = ["helium", "hydrogen", "flash", "haiku"];
const HEAVY_MODEL_KEYWORDS = [
  "neon",
  "carbon",
  "argon",
  "pro",
  "orchestrator",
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

export const ALLOWED_PLUGIN_UPDATE_PREFIX =
  "https://github.com/voroloshka/family-quota-guard/releases/";
export const SHA256_HEX_RE = /^[0-9a-f]{64}$/;

export function r1(v) {
  return Math.round(Number(v || 0) * 10) / 10;
}

export function r2(v) {
  return Math.round(Number(v || 0) * 100) / 100;
}

export function utcIso(tsSec = null) {
  const ms = tsSec === null ? Date.now() : Number(tsSec) * 1000.0;
  return new Date(ms).toISOString().replace(".000Z", "Z");
}

export function parseIsoTs(raw) {
  if (!raw) return 0.0;
  const s = String(raw).trim();
  if (!s) return 0.0;
  const ms = Date.parse(s);
  return Number.isFinite(ms) ? ms / 1000.0 : 0.0;
}

export function cleanResetIso(raw) {
  if (raw === null || raw === undefined) return "";
  if (typeof raw === "object") {
    const secs = Number(raw.seconds);
    if (Number.isFinite(secs) && secs > 0) {
      const nanos = Number(raw.nanos || 0);
      return cleanResetIso(utcIso(secs + nanos / 1e9));
    }
    return "";
  }
  const s = String(raw).trim();
  if (!s || s.startsWith("1970-")) return "";
  const ts = parseIsoTs(s);
  if (ts <= 0) return "";
  return new Date(ts * 1000.0).toISOString();
}

export function isCycleExpired(resetIso, nowSec = null) {
  const clean = cleanResetIso(resetIso);
  if (!clean) return false;
  const cur = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const ts = parseIsoTs(clean);
  return ts > 0 && ts <= cur;
}

export function poolKeyOf(bucket, winKey) {
  return `${bucket}_${winKey}`;
}

export function splitPoolKey(poolKey) {
  if (poolKey === "gemini_5h") return ["gemini", "5h"];
  if (poolKey === "gemini_7d") return ["gemini", "7d"];
  if (poolKey === "claudeGpt_5h") return ["claudeGpt", "5h"];
  if (poolKey === "claudeGpt_7d") return ["claudeGpt", "7d"];
  return null;
}

export function poolLabelRu(poolKey) {
  return (
    {
      gemini_5h: "Gemini (5ч)",
      gemini_7d: "Gemini (7д)",
      claudeGpt_5h: "Claude / GPT (5ч)",
      claudeGpt_7d: "Claude / GPT (7д)",
    }[poolKey] || poolKey
  );
}

export function formatDurationRu(seconds) {
  const sec = Math.max(0, Math.floor(Number(seconds || 0)));
  if (sec === 0) return "0м";
  const days = Math.floor(sec / 86400);
  const hours = Math.floor((sec % 86400) / 3600);
  const mins = Math.floor((sec % 3600) / 60);
  const parts = [];
  if (days) parts.push(`${days}д`);
  if (hours) parts.push(`${hours}ч`);
  if (mins || parts.length === 0) parts.push(`${mins}м`);
  return parts.join(" ");
}

export function classifyBucket(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  if (CLAUDE_GPT_KEYWORDS.some((kw) => low.includes(kw))) return "claudeGpt";
  return "gemini";
}

export function isHeavyModel(rawModel) {
  const low = String(rawModel || "").toLowerCase();
  if (!low) return false;
  // Orchestrator pairs a heavy planner with a fast executor — treat as heavy overall
  if (low.includes("orchestrator")) return true;
  if (LIGHT_MODEL_KEYWORDS.some((kw) => low.includes(kw))) return false;
  if (HEAVY_MODEL_KEYWORDS.some((kw) => low.includes(kw))) return true;
  return false;
}

export function stepWeight(rawModel) {
  return isHeavyModel(rawModel) ? 3.0 : 1.0;
}

export function pickColor(index) {
  return MEMBER_PALETTE[Math.abs(Number(index || 0)) % MEMBER_PALETTE.length];
}

export function defaultPoolState() {
  return {
    googleRemainingPct: null,
    googleUsedPct: 0.0,
    resetIso: null,
    updatedAt: null,
    updatedTs: 0.0,
    sourceAccountId: null,
    sourceDeviceName: null,
    sourceKind: null,
    spentByAccount: {},
    cycleId: 1,
  };
}

export function defaultPools() {
  return {
    gemini_5h: defaultPoolState(),
    gemini_7d: defaultPoolState(),
    claudeGpt_5h: defaultPoolState(),
    claudeGpt_7d: defaultPoolState(),
  };
}

export function defaultBonuses() {
  return {
    gemini_5h: 0.0,
    gemini_7d: 0.0,
    claudeGpt_5h: 0.0,
    claudeGpt_7d: 0.0,
  };
}

export function defaultMeta() {
  return {
    migratedV4: false,
    rev: 1,
    plan: "ultra_5x",
    planLabel: SUBSCRIPTION_PRESETS.ultra_5x.label,
    primaryGoogleEmail: "",
    defaultEnforcementMode: "hard_block",
    warnPct1: 80.0,
    warnPct2: 95.0,
    blockHeavySubagents: true,
    offlineBehavior: "use_cache",
    pluginUpdate: {
      enabled: false,
      latestVersion: "",
      downloadUrl: "",
      sha256: "",
      notes: "",
      updatedAt: null,
    },
  };
}

export function createEmptyState() {
  return {
    meta: defaultMeta(),
    pools: defaultPools(),
    accounts: [],
    devices: [],
    leases: {},
    audit: [],
  };
}

export function normalizePluginUpdate(raw, prev = null) {
  const cur = {
    enabled: false,
    latestVersion: "",
    downloadUrl: "",
    sha256: "",
    notes: "",
    updatedAt: null,
    ...(prev && typeof prev === "object" ? prev : {}),
  };
  if ("enabled" in raw) cur.enabled = Boolean(raw.enabled);
  if ("latestVersion" in raw) {
    cur.latestVersion = String(raw.latestVersion || "").trim().replace(/^v/i, "");
  }
  if ("downloadUrl" in raw) {
    const url = String(raw.downloadUrl || "").trim();
    if (url && !url.startsWith(ALLOWED_PLUGIN_UPDATE_PREFIX)) {
      throw new Error(
        `downloadUrl must start with ${ALLOWED_PLUGIN_UPDATE_PREFIX}`
      );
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

export function getShareForPool(account, poolKey) {
  if (!account) return 0.0;
  if (poolKey === "gemini_5h") return Number(account.gemini5hPct ?? 50);
  if (poolKey === "gemini_7d") return Number(account.gemini7dPct ?? 50);
  if (poolKey === "claudeGpt_5h") return Number(account.claude5hPct ?? 50);
  if (poolKey === "claudeGpt_7d") return Number(account.claude7dPct ?? 50);
  return 0.0;
}

export function getBonusForPool(account, poolKey) {
  if (!account || !account.bonuses || typeof account.bonuses !== "object") return 0.0;
  return Math.max(0.0, Number(account.bonuses[poolKey] || 0.0));
}

function clearBonusesForPool(state, poolKey) {
  for (const acc of state.accounts) {
    if (acc.bonuses && typeof acc.bonuses === "object" && Number(acc.bonuses[poolKey] || 0) > 0) {
      acc.bonuses[poolKey] = 0.0;
      acc._dirty = true;
    }
  }
}

export function normalizePoolSpent(pool) {
  const spent = pool.spentByAccount && typeof pool.spentByAccount === "object" ? pool.spentByAccount : {};
  let total = 0.0;
  for (const [k, v] of Object.entries(spent)) {
    const clean = Math.max(0.0, r2(Number(v || 0)));
    if (clean < 0.005) {
      delete spent[k];
    } else {
      spent[k] = clean;
      total += clean;
    }
  }
  pool.spentByAccount = spent;
  const maxUsed = Math.max(0.0, r2(Number(pool.googleUsedPct || 0)));
  if (total > maxUsed && total > 0) {
    const ratio = maxUsed / total;
    let running = 0.0;
    const keys = Object.keys(spent);
    keys.forEach((k, idx) => {
      if (idx === keys.length - 1) {
        spent[k] = Math.max(0.0, r2(maxUsed - running));
      } else {
        spent[k] = Math.max(0.0, r2(spent[k] * ratio));
        running += spent[k];
      }
      if (spent[k] < 0.005) delete spent[k];
    });
  }
}

export function expireIdlePools(state, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  let mutated = false;
  for (const pk of POOL_KEYS) {
    const pool = state.pools[pk];
    if (!pool || !pool.resetIso) continue;
    if (isCycleExpired(pool.resetIso, curNow)) {
      pool.googleRemainingPct = 100.0;
      pool.googleUsedPct = 0.0;
      pool.resetIso = null;
      pool.spentByAccount = {};
      pool.cycleId = Number(pool.cycleId || 1) + 1;
      pool.updatedAt = utcIso(curNow);
      pool.updatedTs = curNow;
      clearBonusesForPool(state, pk);
      mutated = true;
    }
  }
  return mutated;
}

export function pruneExpiredLeases(state, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  if (!state.leases || typeof state.leases !== "object") {
    state.leases = {};
    return false;
  }
  let changed = false;
  for (const [k, lease] of Object.entries(state.leases)) {
    if (!lease || typeof lease !== "object") {
      delete state.leases[k];
      changed = true;
      continue;
    }
    const stoppedTs = Number(lease.stoppedTs || 0);
    const lastTs = Number(lease.lastActivityTs || lease.startedTs || 0);
    if (stoppedTs > 0 && curNow - stoppedTs > STOPPED_SETTLE_SEC) {
      delete state.leases[k];
      changed = true;
    } else if (stoppedTs === 0 && curNow - lastTs > ACTIVE_LEASE_TTL_SEC) {
      delete state.leases[k];
      changed = true;
    }
  }
  return changed;
}

export function recordTurnEvent(state, accountId, evt, nowSec = null) {
  if (!accountId || !evt || typeof evt !== "object") return false;
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const type = String(evt.type || "").toLowerCase();
  if (type !== "start" && type !== "step" && type !== "stop") return false;

  const modelName = String(evt.modelName || evt.model || "");
  const bucket = evt.bucket === "claudeGpt" || evt.bucket === "gemini"
    ? evt.bucket
    : classifyBucket(modelName);
  const key = `${accountId}:${bucket}`;
  const weight = stepWeight(modelName);

  if (!state.leases || typeof state.leases !== "object") state.leases = {};
  let lease = state.leases[key];

  if (type === "start") {
    lease = {
      accountId,
      bucket,
      deviceId: String(evt.deviceId || ""),
      deviceName: String(evt.deviceName || ""),
      modelName,
      startedTs: curNow,
      lastActivityTs: curNow,
      stoppedTs: 0.0,
      weightSum: weight,
      lastStepTs: curNow,
    };
    state.leases[key] = lease;
  } else if (type === "step") {
    if (!lease || lease.stoppedTs > 0) {
      lease = {
        accountId,
        bucket,
        deviceId: String(evt.deviceId || ""),
        deviceName: String(evt.deviceName || ""),
        modelName,
        startedTs: curNow,
        lastActivityTs: curNow,
        stoppedTs: 0.0,
        weightSum: weight,
        lastStepTs: curNow,
      };
      state.leases[key] = lease;
    } else {
      if (modelName) lease.modelName = modelName;
      if (evt.deviceName) lease.deviceName = String(evt.deviceName);
      if (evt.deviceId) lease.deviceId = String(evt.deviceId);
      lease.lastActivityTs = curNow;
      lease.weightSum = Math.min(30.0, Number(lease.weightSum || 0) + weight);
      lease.lastStepTs = curNow;
    }
  } else if (type === "stop") {
    if (!lease) {
      lease = {
        accountId,
        bucket,
        deviceId: String(evt.deviceId || ""),
        deviceName: String(evt.deviceName || ""),
        modelName,
        startedTs: curNow,
        lastActivityTs: curNow,
        stoppedTs: curNow,
        weightSum: weight,
        lastStepTs: curNow,
      };
      state.leases[key] = lease;
    } else {
      if (modelName) lease.modelName = modelName;
      lease.lastActivityTs = curNow;
      lease.stoppedTs = curNow;
      if (!lease.weightSum || lease.weightSum < 1.0) lease.weightSum = weight;
    }
  }
  return true;
}

function activeCandidatesForBucket(state, bucket, nowSec, activeHint = null) {
  pruneExpiredLeases(state, nowSec);
  const byAcc = new Map();
  for (const lease of Object.values(state.leases || {})) {
    if (!lease || lease.bucket !== bucket) continue;
    const stoppedTs = Number(lease.stoppedTs || 0);
    const lastTs = Number(lease.lastActivityTs || 0);
    const validActive = stoppedTs === 0 && nowSec - lastTs <= ACTIVE_LEASE_TTL_SEC;
    const validSettling = stoppedTs > 0 && nowSec - stoppedTs <= STOPPED_SETTLE_SEC;
    if (!validActive && !validSettling) continue;
    const w = Math.max(1.0, Number(lease.weightSum || 1.0));
    byAcc.set(lease.accountId, Math.max(byAcc.get(lease.accountId) || 0, w));
  }
  if (
    byAcc.size === 0 &&
    activeHint &&
    activeHint.accountId &&
    activeHint.bucket === bucket
  ) {
    byAcc.set(activeHint.accountId, Math.max(1.0, stepWeight(activeHint.modelName || "")));
  }
  return Array.from(byAcc.entries()).map(([accountId, weight]) => ({ accountId, weight }));
}

export function extractLsWindows(bInfo, curNow) {
  if (!bInfo || typeof bInfo !== "object") return [];
  if (
    (bInfo["5h"] && typeof bInfo["5h"] === "object") ||
    (bInfo["7d"] && typeof bInfo["7d"] === "object")
  ) {
    return WINDOWS.filter((wk) => bInfo[wk] && typeof bInfo[wk] === "object").map((wk) => [
      wk,
      bInfo[wk],
    ]);
  }
  if (!("remainingFraction" in bInfo) && !("remaining_fraction" in bInfo)) return [];
  const resetIso = cleanResetIso(bInfo.resetTime ?? bInfo.reset_time);
  const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;
  if (resetTs > curNow) {
    const wk = resetTs - curNow <= WINDOW_5H_SEC + 300 ? "5h" : "7d";
    return [[wk, bInfo]];
  }
  if (!resetIso) return [["5h", bInfo]];
  return [];
}

/**
 * Apply a direct Google LS snapshot onto the authoritative server pools.
 * Returns { applied, mutated, reason, foreignEmail, resets, deltas }.
 */
export function applyLsReportToPools(
  state,
  accountId,
  devInfo,
  isAdmin,
  lsSnapshot,
  opts = {}
) {
  const curNow = opts.nowSec === undefined || opts.nowSec === null ? Date.now() / 1000.0 : Number(opts.nowSec);
  const forceCalibrate = Boolean(opts.forceCalibrate);

  let mutated = expireIdlePools(state, curNow);

  if (!lsSnapshot || typeof lsSnapshot !== "object") {
    return { applied: false, mutated, reason: "empty_snapshot", foreignEmail: false, resets: [], deltas: [] };
  }
  const bucketsIn = lsSnapshot.buckets;
  if (!bucketsIn || typeof bucketsIn !== "object" || Object.keys(bucketsIn).length === 0) {
    return { applied: false, mutated, reason: "no_buckets", foreignEmail: false, resets: [], deltas: [] };
  }

  const incomingEmail = String(lsSnapshot.googleEmail || "").trim().toLowerCase();
  let primaryEmail = String(state.meta.primaryGoogleEmail || "").trim().toLowerCase();

  if (incomingEmail) {
    if (!primaryEmail) {
      if (isAdmin) {
        state.meta.primaryGoogleEmail = incomingEmail;
        primaryEmail = incomingEmail;
        mutated = true;
      }
    } else if (primaryEmail !== incomingEmail) {
      return {
        applied: false,
        mutated,
        reason: "foreign_google_email",
        foreignEmail: true,
        foreignEmailValue: incomingEmail,
        resets: [],
        deltas: [],
      };
    }
  } else if (!isAdmin && primaryEmail) {
    const knownResets = POOL_KEYS.map((pk) => cleanResetIso(state.pools[pk]?.resetIso)).filter(Boolean);
    if (knownResets.length > 0) {
      let matched = false;
      for (const bk of BUCKETS) {
        const bi = bucketsIn[bk];
        if (!bi || typeof bi !== "object") continue;
        for (const [, wi] of extractLsWindows(bi, curNow)) {
          const rt = cleanResetIso(wi.resetTime ?? wi.reset_time);
          if (!rt) continue;
          const rtTs = parseIsoTs(rt);
          if (knownResets.some((kr) => Math.abs(parseIsoTs(kr) - rtTs) <= RESET_SHIFT_SEC)) {
            matched = true;
            break;
          }
        }
        if (matched) break;
      }
      if (!matched) {
        return {
          applied: false,
          mutated,
          reason: "missing_email_non_admin",
          foreignEmail: false,
          resets: [],
          deltas: [],
        };
      }
    }
  }

  const devName = String(devInfo?.deviceName || devInfo?.hostname || accountId || "ПК");
  const resets = [];
  const deltas = [];
  let appliedAny = false;

  for (const bkey of BUCKETS) {
    const bInfo = bucketsIn[bkey];
    if (!bInfo || typeof bInfo !== "object") continue;

    for (const [winKey, wInfo] of extractLsWindows(bInfo, curNow)) {
      let rawRf = wInfo.remainingFraction;
      if (rawRf === undefined || rawRf === null) rawRf = wInfo.remaining_fraction;
      const rstNew = cleanResetIso(wInfo.resetTime ?? wInfo.reset_time);
      const rstNewTs = rstNew ? parseIsoTs(rstNew) : 0.0;
      if (rstNew && rstNewTs > 0 && rstNewTs <= curNow) continue;

      let remFrac;
      if (rawRf === undefined || rawRf === null) {
        remFrac = rstNew && rstNewTs > curNow ? 0.0 : 1.0;
      } else {
        const parsed = Number(rawRf);
        if (!Number.isFinite(parsed)) continue;
        remFrac = Math.max(0.0, Math.min(1.0, parsed));
      }

      const remNew = r2(remFrac * 100.0);
      const usedNew = r2(Math.max(0.0, 100.0 - remNew));
      const pk = poolKeyOf(bkey, winKey);
      const pool = state.pools[pk] || (state.pools[pk] = defaultPoolState());

      const prevRem = pool.googleRemainingPct === null || pool.googleRemainingPct === undefined
        ? null
        : Number(pool.googleRemainingPct);
      const prevRst = cleanResetIso(pool.resetIso);
      const prevRstTs = prevRst ? parseIsoTs(prevRst) : 0.0;
      const idle100 = !rstNew && remNew >= 99.9;

      let isNewCycle = false;
      if (idle100) {
        if (prevRst || (prevRem !== null && prevRem < 99.9)) isNewCycle = true;
      } else if (prevRst && prevRstTs > 0 && prevRstTs <= curNow) {
        isNewCycle = true;
      } else if (prevRst && rstNew && Math.abs(rstNewTs - prevRstTs) > RESET_SHIFT_SEC) {
        isNewCycle = true;
      } else if (prevRem !== null && remNew > prevRem + BIG_JUMP_RESET_PCT) {
        isNewCycle = true;
      }

      const sourceKind = String(wInfo.source || "ls_summary");

      if (isNewCycle) {
        pool.spentByAccount = {};
        pool.cycleId = Number(pool.cycleId || 1) + 1;
        clearBonusesForPool(state, pk);
        resets.push(pk);
        mutated = true;
      } else if (
        !forceCalibrate &&
        prevRem !== null &&
        remNew > prevRem &&
        remNew - prevRem <= BIG_JUMP_RESET_PCT
      ) {
        // Ignore stale upward bounce (< 2.0%) from a slower secondary PC within the same cycle
        if (!pool.resetIso && rstNew) {
          pool.resetIso = rstNew;
          mutated = true;
        }
        appliedAny = true;
        continue;
      }

      if (prevRem === null || isNewCycle) {
        pool.googleRemainingPct = remNew;
        pool.googleUsedPct = usedNew;
        pool.resetIso = rstNew || null;
        pool.updatedAt = utcIso(curNow);
        pool.updatedTs = curNow;
        pool.sourceAccountId = accountId;
        pool.sourceDeviceName = devName;
        pool.sourceKind = sourceKind;
        normalizePoolSpent(pool);
        appliedAny = true;
        mutated = true;
        deltas.push({ poolKey: pk, dropPct: 0.0, attributed: [], isNewCycle });
        continue;
      }

      const drop = r2(prevRem - remNew);
      if (forceCalibrate && remNew > prevRem) {
        pool.googleRemainingPct = remNew;
        pool.googleUsedPct = usedNew;
        normalizePoolSpent(pool);
        mutated = true;
      } else if (drop > 0.0) {
        const candidates = activeCandidatesForBucket(state, bkey, curNow, opts.activeHint || null);
        const attributed = [];
        if (candidates.length === 1) {
          const cid = candidates[0].accountId;
          pool.spentByAccount[cid] = r2(Number(pool.spentByAccount[cid] || 0) + drop);
          attributed.push({ accountId: cid, pct: drop });
        } else if (candidates.length > 1) {
          const sumW = candidates.reduce((s, c) => s + c.weight, 0);
          let assigned = 0.0;
          candidates.forEach((c, idx) => {
            const share = idx === candidates.length - 1
              ? Math.max(0.0, r2(drop - assigned))
              : Math.max(0.0, r2((drop * c.weight) / sumW));
            if (share > 0) {
              pool.spentByAccount[c.accountId] = r2(
                Number(pool.spentByAccount[c.accountId] || 0) + share
              );
              attributed.push({ accountId: c.accountId, pct: share });
              assigned += share;
            }
          });
        }
        pool.googleRemainingPct = remNew;
        pool.googleUsedPct = usedNew;
        normalizePoolSpent(pool);
        deltas.push({ poolKey: pk, dropPct: drop, attributed, isNewCycle: false });
        mutated = true;
      }

      // Refresh timestamp / resetIso metadata
      if (rstNew && rstNew !== pool.resetIso) {
        pool.resetIso = rstNew;
        mutated = true;
      }
      if (drop > 0 || !pool.updatedTs || curNow - pool.updatedTs >= 15.0) {
        pool.updatedAt = utcIso(curNow);
        pool.updatedTs = curNow;
        pool.sourceAccountId = accountId;
        pool.sourceDeviceName = devName;
        pool.sourceKind = sourceKind;
      }
      appliedAny = true;
    }
  }

  return {
    applied: appliedAny,
    mutated,
    reason: appliedAny ? "ok" : "no_valid_windows",
    foreignEmail: false,
    resets,
    deltas,
  };
}

export function getPoolTotals(state, poolKey) {
  const pool = state.pools[poolKey] || defaultPoolState();
  const hasLive = pool.googleRemainingPct !== null && pool.googleRemainingPct !== undefined;
  const googleRemainingPct = hasLive ? Math.max(0.0, Math.min(100.0, r2(pool.googleRemainingPct))) : 100.0;
  const googleUsedPct = hasLive ? Math.max(0.0, r2(100.0 - googleRemainingPct)) : 0.0;

  let sumAttributed = 0.0;
  const cleanSpent = {};
  for (const [accId, raw] of Object.entries(pool.spentByAccount || {})) {
    const val = Math.max(0.0, r2(Number(raw || 0)));
    if (val > 0) {
      cleanSpent[accId] = val;
      sumAttributed += val;
    }
  }
  sumAttributed = r2(sumAttributed);
  const unattributedPct = Math.max(0.0, r2(googleUsedPct - sumAttributed));
  return {
    hasLive,
    googleRemainingPct,
    googleUsedPct,
    sumAttributed,
    unattributedPct,
    cleanSpent,
  };
}

export function distributeUnattributed(state, { poolKey, mode, targetAccountId, amountPct } = {}) {
  if (!POOL_KEYS.includes(poolKey)) {
    throw new Error("Некорректный пул квоты");
  }
  const pool = state.pools[poolKey];
  const { unattributedPct } = getPoolTotals(state, poolKey);
  if (unattributedPct <= 0.005) {
    return { distributed: 0.0, unattributedLeft: 0.0, allocations: [] };
  }
  const reqAmt = amountPct === undefined || amountPct === null || amountPct === ""
    ? unattributedPct
    : Math.max(0.0, Math.min(unattributedPct, r2(Number(amountPct))));
  if (!Number.isFinite(reqAmt) || reqAmt <= 0.0) {
    throw new Error("Сумма распределения должна быть больше 0");
  }

  const allocations = [];
  if (mode === "to_account") {
    const acc = state.accounts.find((a) => a.id === targetAccountId);
    if (!acc) throw new Error("Участник не найден");
    pool.spentByAccount[acc.id] = r2(Number(pool.spentByAccount[acc.id] || 0) + reqAmt);
    allocations.push({ accountId: acc.id, pct: reqAmt });
  } else if (mode === "even" || mode === "by_share") {
    const targets = state.accounts.filter((a) => a.enabled);
    if (targets.length === 0) throw new Error("Нет активных участников");
    const weights = targets.map((a) =>
      mode === "by_share" ? Math.max(0.1, getShareForPool(a, poolKey)) : 1.0
    );
    const totalW = weights.reduce((s, w) => s + w, 0);
    let assigned = 0.0;
    targets.forEach((acc, idx) => {
      const slice = idx === targets.length - 1
        ? Math.max(0.0, r2(reqAmt - assigned))
        : Math.max(0.0, r2((reqAmt * weights[idx]) / totalW));
      if (slice > 0) {
        pool.spentByAccount[acc.id] = r2(Number(pool.spentByAccount[acc.id] || 0) + slice);
        allocations.push({ accountId: acc.id, pct: slice });
        assigned += slice;
      }
    });
  } else {
    throw new Error("Неизвестный режим распределения");
  }

  normalizePoolSpent(pool);
  const after = getPoolTotals(state, poolKey);
  return {
    distributed: r2(reqAmt),
    unattributedLeft: after.unattributedPct,
    allocations,
  };
}

export function setAccountSpent(state, { poolKey, accountId, spentPct } = {}) {
  if (!POOL_KEYS.includes(poolKey)) {
    throw new Error("Некорректный пул квоты");
  }
  const acc = state.accounts.find((a) => a.id === accountId);
  if (!acc) throw new Error("Участник не найден");
  const pool = state.pools[poolKey];
  const { googleUsedPct, cleanSpent } = getPoolTotals(state, poolKey);
  const otherSpent = Object.entries(cleanSpent)
    .filter(([id]) => id !== accountId)
    .reduce((s, [, v]) => s + v, 0);
  const maxForAcc = Math.max(0.0, r2(googleUsedPct - otherSpent));
  const rawVal = Number(spentPct);
  if (!Number.isFinite(rawVal) || rawVal < 0) {
    throw new Error("Некорректное значение потраченных %");
  }
  const clamped = Math.min(maxForAcc, r2(rawVal));
  if (clamped < 0.005) {
    delete pool.spentByAccount[accountId];
  } else {
    pool.spentByAccount[accountId] = clamped;
  }
  normalizePoolSpent(pool);
  const after = getPoolTotals(state, poolKey);
  return {
    accountId,
    poolKey,
    actualSpentPct: clamped,
    maxAllowedPct: maxForAcc,
    unattributedPct: after.unattributedPct,
  };
}

export function resetPoolCycle(state, poolKey, hardReset = false) {
  if (!POOL_KEYS.includes(poolKey)) throw new Error("Некорректный пул квоты");
  const pool = state.pools[poolKey];
  pool.spentByAccount = {};
  pool.cycleId = Number(pool.cycleId || 1) + 1;
  clearBonusesForPool(state, poolKey);
  if (hardReset) {
    pool.googleRemainingPct = null;
    pool.googleUsedPct = 0.0;
    pool.resetIso = null;
    pool.updatedAt = null;
    pool.updatedTs = 0.0;
    pool.sourceAccountId = null;
    pool.sourceDeviceName = null;
    pool.sourceKind = null;
  }
  return { ok: true, poolKey, hardReset };
}

export function buildPoolView(state, poolKey, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const pool = state.pools[poolKey] || defaultPoolState();
  const { hasLive, googleRemainingPct, googleUsedPct, sumAttributed, unattributedPct, cleanSpent } =
    getPoolTotals(state, poolKey);

  const resetIso = cleanResetIso(pool.resetIso) || null;
  const resetTs = resetIso ? parseIsoTs(resetIso) : 0.0;
  const resetInSec = resetTs > curNow ? Math.max(0, Math.floor(resetTs - curNow)) : 0;
  const updatedTs = Number(pool.updatedTs || 0);
  const ageSec = updatedTs > 0 ? Math.max(0, Math.floor(curNow - updatedTs)) : null;
  const is5h = poolKey.endsWith("_5h");
  const stale = hasLive && ageSec !== null && ageSec > (is5h ? 900 : 3600);

  const slices = [];
  for (const acc of state.accounts) {
    const spentPct = r2(cleanSpent[acc.id] || 0.0);
    if (spentPct <= 0) continue;
    slices.push({
      accountId: acc.id,
      displayName: acc.displayName,
      color: acc.color || "#4f8cff",
      spentPct,
      sharePct: r1(getShareForPool(acc, poolKey) + getBonusForPool(acc, poolKey)),
    });
  }

  return {
    poolKey,
    label: poolLabelRu(poolKey),
    hasLive,
    googleRemainingPct: r1(googleRemainingPct),
    googleRemainingExactPct: googleRemainingPct,
    googleUsedPct: r1(googleUsedPct),
    sumAttributedPct: r1(sumAttributed),
    unattributedPct: r1(unattributedPct),
    resetIso,
    resetInSec,
    updatedAt: pool.updatedAt || null,
    ageSec,
    stale,
    sourceAccountId: pool.sourceAccountId || null,
    sourceDeviceName: pool.sourceDeviceName || null,
    sourceKind: pool.sourceKind || null,
    cycleId: Number(pool.cycleId || 1),
    slices,
  };
}

export function buildMemberPoolStats(state, account, poolKey, nowSec = null) {
  const pv = buildPoolView(state, poolKey, nowSec);
  const sharePct = r1(getShareForPool(account, poolKey));
  const bonusPct = r1(getBonusForPool(account, poolKey));
  const totalQuotaPct = r1(sharePct + bonusPct);
  const spentPct = r2(Number((state.pools[poolKey]?.spentByAccount || {})[account.id] || 0));
  const effQuota = Math.max(0.1, totalQuotaPct);
  const personalUsedPct = r1((spentPct / effQuota) * 100.0);
  const personalLeftPlanPct = Math.max(0.0, r2(totalQuotaPct - spentPct));
  const effectiveAvailablePlanPct = r1(Math.min(personalLeftPlanPct, pv.googleRemainingPct));
  const personalRemainingPct = r1(Math.max(0.0, 100.0 - personalUsedPct));

  return {
    poolKey,
    sharePct,
    bonusPct,
    totalQuotaPct,
    spentPlanPct: r1(spentPct),
    personalPct: personalUsedPct,
    personalRemainingPct,
    effectiveAvailablePlanPct,
    googleRemainingPct: pv.googleRemainingPct,
    googleUsedPct: pv.googleUsedPct,
    unattributedPct: pv.unattributedPct,
    resetIso: pv.resetIso,
    resetInSec: pv.resetInSec,
    hasLive: pv.hasLive,
    stale: pv.stale,
    ageSec: pv.ageSec,
    sourceDeviceName: pv.sourceDeviceName,
  };
}

export function evaluatePolicyFor(state, account, bucket, isHeavy, isSubagentHeavy, nowSec = null) {
  const displayName = String(account.displayName || account.id);
  const bucketLabel = bucket === "claudeGpt" ? "Claude / GPT" : "Gemini";
  let mode = String(account.enforcementMode || state.meta.defaultEnforcementMode || "hard_block");
  if (!ENFORCEMENT_MODES.includes(mode)) mode = "hard_block";
  const warn1 = Number(account.warnPct1 ?? state.meta.warnPct1 ?? 80);
  const warn2 = Number(account.warnPct2 ?? state.meta.warnPct2 ?? 95);
  const blockHeavySub = account.blockHeavySubagents !== false;

  if (!account.enabled) {
    return {
      action: "block",
      bucket,
      window: null,
      thresholdBucket: "disabled",
      reason: `⛔ Доступ для аккаунта «${displayName}» временно приостановлен администратором.`,
    };
  }

  const w5 = buildMemberPoolStats(state, account, poolKeyOf(bucket, "5h"), nowSec);
  const w7 = buildMemberPoolStats(state, account, poolKeyOf(bucket, "7d"), nowSec);
  const heavy = Boolean(isHeavy || isSubagentHeavy);

  let exhausted = null;
  if (w5.hasLive && w5.googleRemainingPct <= 0.2) exhausted = ["5h", "5-часовой", w5];
  else if (w7.hasLive && w7.googleRemainingPct <= 0.2) exhausted = ["7d", "7-дневный", w7];

  if (exhausted) {
    const [wk, wl, wobj] = exhausted;
    const rstStr = wobj.resetInSec > 0 ? formatDurationRu(wobj.resetInSec) : "после сброса Google";
    if (mode === "hard_block" || (mode === "heavy_only_block" && heavy)) {
      return {
        action: "block",
        bucket,
        window: wk,
        thresholdBucket: "google_exhausted",
        reason: `⛔ Общий пул Google (${bucketLabel}, ${wl}) исчерпан (осталось ${wobj.googleRemainingPct.toFixed(1)}%). Сброс через ${rstStr}.`,
      };
    }
    return {
      action: "warn",
      bucket,
      window: wk,
      thresholdBucket: "google_exhausted_warn",
      reason: `⚠️ Family Quota Guard: общий пул Google (${bucketLabel}, ${wl}) почти исчерпан (осталось ${wobj.googleRemainingPct.toFixed(1)}%). Сброс через ${rstStr}.`,
    };
  }

  const use7d = w7.personalPct >= w5.personalPct;
  const winKey = use7d ? "7d" : "5h";
  const winLabel = use7d ? "7-дневный" : "5-часовой";
  const win = use7d ? w7 : w5;
  const rstStr = win.resetInSec > 0 ? formatDurationRu(win.resetInSec) : "после сброса";

  if (
    isSubagentHeavy &&
    blockHeavySub &&
    win.personalPct >= warn1 &&
    (mode === "hard_block" || mode === "heavy_only_block")
  ) {
    return {
      action: "block",
      bucket,
      window: winKey,
      thresholdBucket: "heavy_subagent_warn",
      reason: `⛔ Тяжёлый субагент заблокирован (${displayName}): ${win.personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}, порог ${warn1.toFixed(0)}%). Переключитесь на Helium / Flash или дождитесь сброса через ${rstStr}.`,
    };
  }

  if (win.personalPct >= 100.0) {
    if (mode === "hard_block") {
      return {
        action: "block",
        bucket,
        window: winKey,
        thresholdBucket: "100",
        reason: `⛔ Лимит исчерпан (${displayName}): пул ${bucketLabel} (${winLabel}) — ${win.personalPct.toFixed(1)}% вашей квоты (${win.totalQuotaPct}% подписки). Сброс через ${rstStr}.`,
      };
    }
    if (mode === "heavy_only_block") {
      if (heavy) {
        return {
          action: "block",
          bucket,
          window: winKey,
          thresholdBucket: "100_heavy",
          reason: `⛔ Тяжёлая модель заблокирована (${displayName}): пул ${bucketLabel} (${winLabel}) достиг ${win.personalPct.toFixed(1)}% вашей квоты. Лёгкие модели (Helium / Flash / Hydrogen) разрешены. Сброс через ${rstStr}.`,
        };
      }
      return {
        action: "warn",
        bucket,
        window: winKey,
        thresholdBucket: "100_light_ok",
        reason: `⚠️ Family Quota Guard (${displayName}): ${bucketLabel} (${winLabel}) на ${win.personalPct.toFixed(1)}%. Тяжёлые модели на паузе, лёгкие (Helium / Flash) разрешены.`,
      };
    }
    return {
      action: "warn",
      bucket,
      window: winKey,
      thresholdBucket: "100_warn",
      reason: `⚠️ Family Quota Guard (${displayName}): пул ${bucketLabel} (${winLabel}) достиг ${win.personalPct.toFixed(1)}% вашей квоты (${win.totalQuotaPct}% подписки). Сброс через ${rstStr}.`,
    };
  }

  if (win.personalPct >= warn2) {
    return {
      action: "warn",
      bucket,
      window: winKey,
      thresholdBucket: "w2",
      reason: `⚠️ Family Quota Guard (${displayName}): использовано ${win.personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}). Доступно ${win.effectiveAvailablePlanPct.toFixed(1)}% подписки. Сброс через ${rstStr}.`,
    };
  }
  if (win.personalPct >= warn1) {
    return {
      action: "warn",
      bucket,
      window: winKey,
      thresholdBucket: "w1",
      reason: `⚡ Family Quota Guard (${displayName}): использовано ${win.personalPct.toFixed(1)}% лимита ${bucketLabel} (${winLabel}).`,
    };
  }
  return {
    action: "allow",
    bucket,
    window: winKey,
    thresholdBucket: null,
    reason: "",
  };
}

export function buildPolicyMatrix(state, account, nowSec = null) {
  return {
    gemini_light: evaluatePolicyFor(state, account, "gemini", false, false, nowSec),
    gemini_heavy: evaluatePolicyFor(state, account, "gemini", true, false, nowSec),
    gemini_heavy_subagent: evaluatePolicyFor(state, account, "gemini", true, true, nowSec),
    claudeGpt_light: evaluatePolicyFor(state, account, "claudeGpt", false, false, nowSec),
    claudeGpt_heavy: evaluatePolicyFor(state, account, "claudeGpt", true, false, nowSec),
    claudeGpt_heavy_subagent: evaluatePolicyFor(state, account, "claudeGpt", true, true, nowSec),
  };
}

function activeLeaseViewForAccount(state, accountId, nowSec) {
  pruneExpiredLeases(state, nowSec);
  let best = null;
  for (const lease of Object.values(state.leases || {})) {
    if (!lease || lease.accountId !== accountId) continue;
    const isActiveNow = lease.stoppedTs === 0 && nowSec - lease.lastActivityTs <= 60;
    const isSettling = lease.stoppedTs > 0 && nowSec - lease.stoppedTs <= STOPPED_SETTLE_SEC;
    if (!isActiveNow && !isSettling) continue;
    if (!best || lease.lastActivityTs > best.lastActivityTs) {
      best = {
        bucket: lease.bucket,
        modelName: lease.modelName || "",
        deviceName: lease.deviceName || "",
        status: isActiveNow ? "active" : "settling",
        lastActivityTs: lease.lastActivityTs,
      };
    }
  }
  return best;
}

export function buildPublicAccount(state, account, nowSec = null, includeSecrets = false) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const memberPools = {};
  for (const pk of POOL_KEYS) {
    memberPools[pk] = buildMemberPoolStats(state, account, pk, curNow);
  }
  const devs = state.devices
    .filter((d) => d.accountId === account.id)
    .map((d) => ({
      deviceId: d.deviceId,
      deviceName: d.deviceName || d.hostname || d.deviceId,
      hostname: d.hostname || "",
      platform: d.platform || "",
      pluginVersion: d.pluginVersion || "",
      enabled: d.enabled !== false,
      lastSeenAt: d.lastSeenAt || null,
      lastModel: d.lastModel || "",
    }));

  const out = {
    id: account.id,
    login: String(account.login || account.id).toLowerCase(),
    displayName: account.displayName,
    color: account.color || "#4f8cff",
    isAdmin: Boolean(account.isAdmin),
    enabled: Boolean(account.enabled),
    hasPassword: Boolean(account.passwordHash),
    enforcementMode: account.enforcementMode || "hard_block",
    warnPct1: Number(account.warnPct1 ?? 80),
    warnPct2: Number(account.warnPct2 ?? 95),
    blockHeavySubagents: account.blockHeavySubagents !== false,
    gemini5hPct: r1(account.gemini5hPct ?? 50),
    gemini7dPct: r1(account.gemini7dPct ?? 50),
    claude5hPct: r1(account.claude5hPct ?? 50),
    claude7dPct: r1(account.claude7dPct ?? 50),
    bonuses: {
      gemini_5h: r1(getBonusForPool(account, "gemini_5h")),
      gemini_7d: r1(getBonusForPool(account, "gemini_7d")),
      claudeGpt_5h: r1(getBonusForPool(account, "claudeGpt_5h")),
      claudeGpt_7d: r1(getBonusForPool(account, "claudeGpt_7d")),
    },
    lastSeenAt: account.lastSeenAt || null,
    lastHostname: account.lastHostname || "",
    lastModel: account.lastModel || "",
    activeTurn: activeLeaseViewForAccount(state, account.id, curNow),
    deviceCount: devs.length,
    devices: devs,
    pools: memberPools,
  };
  if (includeSecrets) {
    out.inviteCode = account.inviteCode || "";
  }
  return out;
}

export function buildClientPayload(state, account, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const pools = {};
  for (const pk of POOL_KEYS) pools[pk] = buildPoolView(state, pk, curNow);

  return {
    ok: true,
    version: APP_VERSION,
    rev: Number(state.meta.rev || 1),
    generatedAt: utcIso(curNow),
    plan: {
      id: state.meta.plan || "ultra_5x",
      label: state.meta.planLabel || SUBSCRIPTION_PRESETS.ultra_5x.label,
      primaryGoogleEmail: state.meta.primaryGoogleEmail || "",
    },
    pools,
    account: buildPublicAccount(state, account, curNow, false),
    policyMatrix: buildPolicyMatrix(state, account, curNow),
    pluginUpdate: state.meta.pluginUpdate || {},
    offlineBehavior: state.meta.offlineBehavior || "use_cache",
  };
}

export function buildAdminPayload(state, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const pools = {};
  for (const pk of POOL_KEYS) pools[pk] = buildPoolView(state, pk, curNow);

  return {
    ok: true,
    version: APP_VERSION,
    rev: Number(state.meta.rev || 1),
    generatedAt: utcIso(curNow),
    meta: {
      plan: state.meta.plan || "ultra_5x",
      planLabel: state.meta.planLabel || SUBSCRIPTION_PRESETS.ultra_5x.label,
      primaryGoogleEmail: state.meta.primaryGoogleEmail || "",
      defaultEnforcementMode: state.meta.defaultEnforcementMode || "hard_block",
      warnPct1: Number(state.meta.warnPct1 ?? 80),
      warnPct2: Number(state.meta.warnPct2 ?? 95),
      blockHeavySubagents: state.meta.blockHeavySubagents !== false,
      offlineBehavior: state.meta.offlineBehavior || "use_cache",
      migratedV4: Boolean(state.meta.migratedV4),
      pluginUpdate: state.meta.pluginUpdate || {},
    },
    pools,
    accounts: state.accounts.map((a) => buildPublicAccount(state, a, curNow, true)),
    audit: (state.audit || []).slice(-40).reverse(),
  };
}

/**
 * Legacy v4.1 compatibility account shape so existing v4.1 plugins continue working
 * smoothly while they auto-update via `pluginUpdate`.
 */
export function buildLegacyAccountView(state, account, nowSec = null) {
  const curNow = nowSec === null ? Date.now() / 1000.0 : Number(nowSec);
  const fmtWin = (pk) => {
    const pv = buildPoolView(state, pk, curNow);
    const ms = buildMemberPoolStats(state, account, pk, curNow);
    return {
      familyUsedUnits: pv.googleUsedPct,
      familyLimitUnits: 100.0,
      familyPct: pv.googleUsedPct,
      familyRemainingPct: pv.googleRemainingPct,
      quotaSource: pv.hasLive ? "google_ls" : "awaiting_ls",
      liveUpdatedAt: pv.updatedAt,
      stale: pv.stale,
      sumAccountsPlanPct: pv.sumAttributedPct,
      unattributedPlanPct: pv.unattributedPct,
      usedUnits: ms.spentPlanPct,
      personalLimitUnits: ms.totalQuotaPct,
      sharePct: ms.totalQuotaPct,
      personalPct: ms.personalPct,
      personalRemainingPct: ms.personalRemainingPct,
      planPct: ms.spentPlanPct,
      resetInSec: pv.resetInSec,
      resetIso: pv.resetIso,
      active: pv.resetInSec > 0,
    };
  };
  return {
    id: account.id,
    login: String(account.login || account.id).toLowerCase(),
    displayName: account.displayName,
    isAdmin: Boolean(account.isAdmin),
    enabled: Boolean(account.enabled),
    enforcementMode: account.enforcementMode || "hard_block",
    warnPct1: Number(account.warnPct1 ?? 80),
    warnPct2: Number(account.warnPct2 ?? 95),
    blockHeavySubagents: account.blockHeavySubagents !== false,
    gemini5hPct: r1(account.gemini5hPct ?? 50),
    gemini7dPct: r1(account.gemini7dPct ?? 50),
    claude5hPct: r1(account.claude5hPct ?? 50),
    claude7dPct: r1(account.claude7dPct ?? 50),
    gemini: {
      session5h: fmtWin("gemini_5h"),
      weekly7d: fmtWin("gemini_7d"),
    },
    claudeGpt: {
      session5h: fmtWin("claudeGpt_5h"),
      weekly7d: fmtWin("claudeGpt_7d"),
    },
    subscription: {
      plan: state.meta.plan || "ultra_5x",
      planLabel: state.meta.planLabel || SUBSCRIPTION_PRESETS.ultra_5x.label,
      calibrated: POOL_KEYS.some((pk) => Boolean(state.pools[pk]?.googleRemainingPct !== null)),
      primaryGoogleEmail: state.meta.primaryGoogleEmail || null,
    },
  };
}
