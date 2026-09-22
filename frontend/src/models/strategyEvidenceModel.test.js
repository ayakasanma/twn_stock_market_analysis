import test from "node:test";
import assert from "node:assert/strict";
import { buildStrategyEvidence, evidenceNumber, formatProfitFactor, strategyFamilyLabel } from "./strategyEvidenceModel.js";

function family(id, overrides = {}) {
  return {
    family: id,
    direction: "long",
    metrics: { sample_count: 80, avg_return_pct: 1.2, profit_factor: 1.5, win_rate_pct: 55 },
    robustness: {
      scope: "selected_walk_forward_test_trades", distinct_stocks: 25,
      positive_test_years: 2, test_years: 3, worst_test_year_return_pct: -0.3,
      additional_round_trip_cost_pct: 0.2, stressed_avg_return_pct: 1,
      stressed_profit_factor: 1.3, stressed_win_rate_pct: 52,
    },
    selections: [],
    ...overrides,
  };
}

function payload(families, familyGates = {}) {
  return { families, evidence_policy: { family_gates: familyGates } };
}

test("shortlist requires the authoritative family gate; metrics cannot grant permission", () => {
  const input = payload([family("passed"), family("veto"), family("missing")], {
    passed: { actionable: true }, veto: { actionable: false },
  });
  assert.deepEqual(buildStrategyEvidence(input).long.map((row) => row.family), ["passed"]);
  const all = buildStrategyEvidence(input, { evidenceOnly: false }).long;
  assert.equal(all.find((row) => row.family === "veto").actionable, false);
  assert.equal(all.find((row) => row.family === "missing").actionable, null);
});

test("ranking uses selected OOS family stress evidence, never whole-history variants", () => {
  const lower = family("lower");
  const higher = family("higher", { robustness: { ...lower.robustness, stressed_avg_return_pct: 2 } });
  const unknown = family("unknown", { robustness: null });
  const input = payload([unknown, lower, higher], Object.fromEntries(["lower", "higher", "unknown"].map((id) => [id, { actionable: true }])));
  input.variants = [{ family: "lower", metrics: { avg_return_pct: 999, sample_count: 99999 } }];
  const before = JSON.stringify(input);
  const rows = buildStrategyEvidence(input).long;
  assert.deepEqual(rows.map((row) => row.family), ["higher", "lower", "unknown"]);
  assert.equal(rows[1].metrics.avgReturnPct, 1.2);
  assert.equal(rows[1].metrics.sampleCount, 80);
  assert.equal(rows[1].stressed.additionalCostPct, 0.2);
  assert.equal(rows[1].stressed.profitFactorLabel, "1.30");
  assert.equal(JSON.stringify(input), before, "sorting must not mutate the API payload");
});

test("evidence passes rank before failures; alternative ranks and ties are deterministic", () => {
  const input = payload([
    family("veto", { metrics: { sample_count: 9999, avg_return_pct: 999 } }),
    family("b", { metrics: { sample_count: 100, avg_return_pct: 1 } }),
    family("a", { metrics: { sample_count: 100, avg_return_pct: 2 } }),
    family("c", { metrics: { sample_count: 100, avg_return_pct: null } }),
  ], { veto: { actionable: false }, a: { actionable: true }, b: { actionable: true }, c: { actionable: true } });
  assert.deepEqual(buildStrategyEvidence(input, { evidenceOnly: false, sortBy: "expectancy" }).long.map((row) => row.family), ["a", "b", "c", "veto"]);
  assert.deepEqual(buildStrategyEvidence(input, { sortBy: "samples" }).long.map((row) => row.family), ["a", "b", "c"]);
});

test("avoidance and unknown directions never enter the long shortlist", () => {
  const input = payload([
    family("long"), family("distribution_warning", { direction: "avoid" }), family("unknown", { direction: undefined }),
  ], { long: { actionable: true }, distribution_warning: { actionable: true }, unknown: { actionable: true } });
  const result = buildStrategyEvidence(input, { evidenceOnly: false });
  assert.deepEqual(result.long.map((row) => row.family), ["long"]);
  assert.deepEqual(result.avoid.map((row) => row.family), ["distribution_warning"]);
  assert.equal(result.avoid[0].stressed, null);
  assert.equal(result.excludedUnknownDirectionCount, 1);
});

test("latest OOS fold is separate from aggregate and from training or unselected years", () => {
  const item = family("test", { selections: [
    { test_year: 2026, selected_strategy_id: "base", test: { sample_count: 0, avg_return_pct: null } },
    { test_year: 2024, selected_strategy_id: "base", test: { sample_count: 10, avg_return_pct: 8 }, training: { avg_return_pct: 999 } },
    { test_year: 2027, selected_strategy_id: null, reason: "training_sample_insufficient" },
    { test_year: 2025, selected_strategy_id: "filtered", test: { sample_count: 20, avg_return_pct: -2 } },
  ] });
  const row = buildStrategyEvidence(payload([item]), { evidenceOnly: false }).long[0];
  assert.equal(row.latestTest.year, 2026);
  assert.equal(row.latestTest.sampleCount, 0);
  assert.equal(row.latestTest.avgReturnPct, null);
  assert.equal(row.metrics.avgReturnPct, 1.2);
  assert.equal(row.positiveYears, 2);
  assert.equal(row.testYears, 3);
  const aliases = family("aliases", { selections: [{ year: 2025, selected_strategy_id: "fixed", test_samples: 12, test: { avg_return_pct: 0.8 } }] });
  assert.equal(buildStrategyEvidence(payload([aliases]), { evidenceOnly: false }).long[0].latestTest.sampleCount, 12);
});

test("missing, malformed, and wrong-scope evidence stays unknown, never zero", () => {
  for (const value of [null, undefined, "", " ", false, true, NaN, Infinity, {}, []]) assert.equal(evidenceNumber(value), null);
  assert.equal(evidenceNumber(0), 0);
  const item = family("missing", { metrics: {}, robustness: { scope: "whole_history", stressed_avg_return_pct: 999, test_years: 5, positive_test_years: 5 } });
  const row = buildStrategyEvidence(payload([item]), { evidenceOnly: false }).long[0];
  assert.equal(row.metrics.sampleCount, null);
  assert.equal(row.metrics.avgReturnPct, null);
  assert.equal(row.metrics.profitFactorLabel, "未知");
  assert.equal(row.stressed, null);
  assert.equal(row.testYears, null);
  assert.equal(row.distinctStocks, null);
  assert.equal(row.latestTest, null);
  assert.deepEqual(buildStrategyEvidence(null), { long: [], avoid: [], excludedUnknownDirectionCount: 0 });
});

test("profit factor null is infinite only for an explicitly nonempty 100%-win sample", () => {
  assert.equal(formatProfitFactor({ profit_factor: 1.25 }), "1.25");
  assert.equal(formatProfitFactor({ profit_factor: 0 }), "0.00");
  assert.equal(formatProfitFactor({ profit_factor: null, win_rate_pct: 100, sample_count: 3 }), "∞（無虧損）");
  for (const metrics of [
    {}, { profit_factor: null }, { profit_factor: null, win_rate_pct: 99, sample_count: 3 },
    { win_rate_pct: 100, sample_count: 3 }, { profit_factor: null, win_rate_pct: 100, sample_count: 0 },
    { profit_factor: null, win_rate_pct: 101, sample_count: 3 },
    { profit_factor: Infinity, win_rate_pct: 100, sample_count: 3 },
    { profit_factor: "", win_rate_pct: 100, sample_count: 3 },
  ]) assert.equal(formatProfitFactor(metrics), "未知");
});

test("both new research family names resolve", () => {
  assert.equal(strategyFamilyLabel("trend_filtered_reversion"), "上升趨勢短線超跌");
  assert.equal(strategyFamilyLabel("annual_high_proximity"), "年度高點附近趨勢");
  assert.match(buildStrategyEvidence(payload([family("annual_high_proximity")]), { evidenceOnly: false }).long[0].hypothesis, /不代表已證明獲利/);
});
