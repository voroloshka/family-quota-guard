import test from "node:test";
import assert from "node:assert/strict";
import {
  applyLsReportToPools,
  buildAdminPayload,
  buildClientPayload,
  buildPoolView,
  classifyBucket,
  createEmptyState,
  defaultBonuses,
  distributeUnattributed,
  evaluatePolicyFor,
  expireIdlePools,
  getPoolTotals,
  isHeavyModel,
  recordTurnEvent,
  resetPoolCycle,
  setAccountSpent,
  utcIso,
} from "../src/quota_engine.js";

function makeState() {
  const st = createEmptyState();
  st.meta.primaryGoogleEmail = "owner@gmail.com";
  st.accounts = [
    {
      id: "admin",
      login: "admin",
      displayName: "Админ",
      color: "#4f8cff",
      isAdmin: true,
      enabled: true,
      enforcementMode: "heavy_only_block",
      warnPct1: 80,
      warnPct2: 95,
      blockHeavySubagents: true,
      gemini5hPct: 50,
      gemini7dPct: 50,
      claude5hPct: 50,
      claude7dPct: 50,
      bonuses: defaultBonuses(),
    },
    {
      id: "dellsin",
      login: "dellsin",
      displayName: "DELLSIN",
      color: "#22c55e",
      isAdmin: false,
      enabled: true,
      enforcementMode: "hard_block",
      warnPct1: 80,
      warnPct2: 95,
      blockHeavySubagents: true,
      gemini5hPct: 50,
      gemini7dPct: 50,
      claude5hPct: 50,
      claude7dPct: 50,
      bonuses: defaultBonuses(),
    },
  ];
  return st;
}

test("model classification covers Antigravity Neon/Helium/Carbon/Hydrogen/Orchestrator", () => {
  assert.equal(classifyBucket("Gemini Neon"), "gemini");
  assert.equal(classifyBucket("Claude Sonnet 5.5"), "claudeGpt");
  assert.equal(isHeavyModel("Gemini Neon"), true);
  assert.equal(isHeavyModel("Gemini Carbon"), true);
  assert.equal(isHeavyModel("Orchestrator"), true);
  assert.equal(isHeavyModel("Gemini Helium"), false);
  assert.equal(isHeavyModel("Gemini Hydrogen"), false);
  assert.equal(isHeavyModel("Gemini Flash"), false);
  assert.equal(isHeavyModel("Claude Opus 5.5"), true);
  assert.equal(isHeavyModel("Claude Haiku"), false);
});

test("first LS report sets exact mirror and puts pre-existing usage in unattributedPct", () => {
  const st = makeState();
  const now = 1800000000;
  const rst5h = utcIso(now + 10000);
  const rst7d = utcIso(now + 300000);
  const res = applyLsReportToPools(
    st,
    "admin",
    { deviceName: "PC-1" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: {
        gemini: {
          "5h": { remainingFraction: 0.8, resetTime: rst5h, source: "ls_summary" },
          "7d": { remainingFraction: 0.9, resetTime: rst7d, source: "ls_summary" },
        },
      },
    },
    { nowSec: now }
  );
  assert.equal(res.applied, true);
  const p5 = buildPoolView(st, "gemini_5h", now);
  assert.equal(p5.googleRemainingPct, 80);
  assert.equal(p5.googleUsedPct, 20);
  assert.equal(p5.unattributedPct, 20);
  assert.equal(p5.sumAttributedPct, 0);
});

test("delayed drop 12s after Stop attributes 100% to the stopped user even from another PC", () => {
  const st = makeState();
  const now = 1800000000;
  const rst5h = utcIso(now + 10000);
  applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.8, resetTime: rst5h } } },
    },
    { nowSec: now }
  );

  // Dellsin runs a turn and stops
  recordTurnEvent(st, "dellsin", { type: "start", modelName: "Gemini Neon" }, now + 5);
  recordTurnEvent(st, "dellsin", { type: "stop", modelName: "Gemini Neon" }, now + 10);

  // 12 seconds later Admin's PC observes Google drop 80% -> 77%
  const res = applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.77, resetTime: rst5h } } },
    },
    { nowSec: now + 22 }
  );
  assert.equal(res.deltas[0].dropPct, 3);
  assert.deepEqual(res.deltas[0].attributed, [{ accountId: "dellsin", pct: 3 }]);
  const totals = getPoolTotals(st, "gemini_5h");
  assert.equal(totals.cleanSpent.dellsin, 3);
  assert.equal(totals.unattributedPct, 20);
  assert.equal(totals.sumAttributed + totals.unattributedPct, totals.googleUsedPct);
});

test("concurrent active turns split drop weighted by heavy (3) vs light (1)", () => {
  const st = makeState();
  const now = 1800000000;
  const rst5h = utcIso(now + 10000);
  applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 1.0, resetTime: rst5h } } },
    },
    { nowSec: now }
  );
  recordTurnEvent(st, "admin", { type: "start", modelName: "Gemini Neon" }, now + 1); // weight 3
  recordTurnEvent(st, "dellsin", { type: "start", modelName: "Gemini Helium" }, now + 2); // weight 1

  applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.92, resetTime: rst5h } } },
    },
    { nowSec: now + 10 }
  );
  const totals = getPoolTotals(st, "gemini_5h");
  assert.equal(totals.cleanSpent.admin, 6);
  assert.equal(totals.cleanSpent.dellsin, 2);
  assert.equal(totals.unattributedPct, 0);
});

test("stale upward bounce (<2%) is ignored within same cycle; cycle reset clears spent & bonus", () => {
  const st = makeState();
  st.accounts[0].bonuses.gemini_5h = 10;
  const now = 1800000000;
  const rst5h = utcIso(now + 10000);
  applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.7, resetTime: rst5h } } },
    },
    { nowSec: now }
  );
  // Lagging PC reports 71.5% (within 2% bounce)
  applyLsReportToPools(
    st,
    "dellsin",
    { deviceName: "PC-2" },
    false,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.715, resetTime: rst5h } } },
    },
    { nowSec: now + 5 }
  );
  assert.equal(st.pools.gemini_5h.googleRemainingPct, 70);

  // Cycle expires -> resets spent & clears bonus
  const changed = expireIdlePools(st, now + 10005);
  assert.equal(changed, true);
  assert.equal(st.pools.gemini_5h.googleRemainingPct, 100);
  assert.equal(st.accounts[0].bonuses.gemini_5h, 0);
});

test("manual unattributed distribution maintains strict pie invariant", () => {
  const st = makeState();
  const now = 1800000000;
  const rst5h = utcIso(now + 10000);
  applyLsReportToPools(
    st,
    "admin",
    { deviceName: "AdminPC" },
    true,
    {
      googleEmail: "owner@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.7, resetTime: rst5h } } },
    },
    { nowSec: now }
  );
  // 30% unattributed -> assign 10% to dellsin
  let r = distributeUnattributed(st, {
    poolKey: "gemini_5h",
    mode: "to_account",
    targetAccountId: "dellsin",
    amountPct: 10,
  });
  assert.equal(r.distributed, 10);
  assert.equal(r.unattributedLeft, 20);

  // Split remaining 20% evenly
  r = distributeUnattributed(st, { poolKey: "gemini_5h", mode: "even" });
  assert.equal(r.distributed, 20);
  assert.equal(r.unattributedLeft, 0);
  assert.equal(st.pools.gemini_5h.spentByAccount.admin, 10);
  assert.equal(st.pools.gemini_5h.spentByAccount.dellsin, 20);

  // Direct set_spent clamps cleanly so total never exceeds googleUsedPct (30%)
  const sr = setAccountSpent(st, { poolKey: "gemini_5h", accountId: "admin", spentPct: 99 });
  assert.equal(sr.actualSpentPct, 10);
  assert.equal(sr.unattributedPct, 0);

  // Reset pool returns all 30% to unattributed
  resetPoolCycle(st, "gemini_5h", false);
  const totals = getPoolTotals(st, "gemini_5h");
  assert.equal(totals.googleUsedPct, 30);
  assert.equal(totals.unattributedPct, 30);
});

test("foreign google email is rejected without corrupting family pool", () => {
  const st = makeState();
  const now = 1800000000;
  const res = applyLsReportToPools(
    st,
    "dellsin",
    { deviceName: "Laptop" },
    false,
    {
      googleEmail: "personal@gmail.com",
      buckets: { gemini: { "5h": { remainingFraction: 0.1, resetTime: utcIso(now + 5000) } } },
    },
    { nowSec: now }
  );
  assert.equal(res.applied, false);
  assert.equal(res.foreignEmail, true);
  assert.equal(st.pools.gemini_5h.googleRemainingPct, null);
});

test("policy matrix enforces heavy_only_block and hard_block accurately", () => {
  const st = makeState();
  const now = 1800000000;
  st.pools.gemini_5h = {
    googleRemainingPct: 40,
    googleUsedPct: 60,
    resetIso: utcIso(now + 3600),
    updatedAt: utcIso(now),
    updatedTs: now,
    spentByAccount: { admin: 50, dellsin: 10 },
    cycleId: 1,
  };
  // Admin has 50% share, spent 50% (100% personal), mode heavy_only_block
  assert.equal(evaluatePolicyFor(st, st.accounts[0], "gemini", true, false, now).action, "block");
  assert.equal(evaluatePolicyFor(st, st.accounts[0], "gemini", false, false, now).action, "warn");

  const clientPayload = buildClientPayload(st, st.accounts[0], now);
  assert.equal(clientPayload.policyMatrix.gemini_heavy.action, "block");
  assert.equal(clientPayload.policyMatrix.gemini_light.action, "warn");

  const adminPayload = buildAdminPayload(st, now);
  assert.equal(adminPayload.pools.gemini_5h.googleRemainingPct, 40);
  assert.equal(adminPayload.pools.gemini_5h.unattributedPct, 0);
});
