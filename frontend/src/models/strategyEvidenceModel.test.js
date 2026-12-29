import test from "node:test";
import assert from "node:assert/strict";
import {
  buildStockSignalMap,
  buildStrategyEvidence,
  computeCostSummary,
  evidenceNumber,
  exitReasonLabel,
  filterAndSortSignals,
  formatGateReason,
  formatProfitFactor,
  hasExecutableTradePlan,
  isStressFragile,
  isStressThin,
  MARKET_DRIVER_NAMES,
  marketDriverLabel,
  normalizeExitBreakdown,
  selectMarketViewDrivers,
  sortHorizonEntries,
  sortRegimeRows,
  strategyExitPolicyDescription,
  strategyExitPolicyLabel,
  strategyFamilyLabel,
  strategyRegimeLabel,
} from "./strategyEvidenceModel.js";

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
    family("b", { metrics: { sample_count: 100, avg_return_pct: 1, profit_factor: 1.2 } }),
    family("a", { metrics: { sample_count: 100, avg_return_pct: 2, profit_factor: 1.5 } }),
    family("c", { metrics: { sample_count: 100, avg_return_pct: null, profit_factor: null } }),
  ], { veto: { actionable: false }, a: { actionable: true }, b: { actionable: true }, c: { actionable: true } });
  assert.deepEqual(buildStrategyEvidence(input, { evidenceOnly: false, sortBy: "expectancy" }).long.map((row) => row.family), ["a", "b", "c", "veto"]);
  assert.deepEqual(buildStrategyEvidence(input, { sortBy: "samples" }).long.map((row) => row.family), ["a", "b", "c"]);
  assert.deepEqual(buildStrategyEvidence(input, { sortBy: "pf" }).long.map((row) => row.family), ["a", "b", "c"]);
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
  assert.deepEqual(row.selections.map((s) => s.year), [2024, 2025, 2026, 2027]);
  assert.equal(row.selections[0].training.avgReturnPct, 999);
  assert.equal(row.selections[0].test.avgReturnPct, 8);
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
  assert.equal(row.metrics.sleeveMaxDrawdownPct, null);
  assert.equal(row.metrics.payoffRatio, null);
  assert.equal(row.metrics.dailyTStat, null);
  assert.equal(row.metrics.profitFactorLabel, "未知");
  assert.equal(row.stressed, null);
  assert.equal(row.testYears, null);
  assert.equal(row.distinctStocks, null);
  assert.equal(row.latestTest, null);
  assert.deepEqual(row.byRegime, []);
  assert.deepEqual(row.exitBreakdown, []);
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

test("enriched OOS diagnostics, gate reasons, stress fragility, and exit_breakdown parse cleanly", () => {
  const input = payload([
    family("annual_high_proximity", {
      metrics: {
        sample_count: 13830, avg_return_pct: 0.811, median_return_pct: -2.831,
        p10_return_pct: -12.761, worst_return_pct: -33.959, avg_mae_pct: -8.049, avg_mfe_pct: 13.984,
        win_rate_pct: 41.19, win_rate_ci95: [40.37, 42.01], profit_factor: 1.148,
        max_drawdown_pct: -99.789, sleeve_max_drawdown_pct: -17.36,
        sleeve_max_drawdown_method: "daily_1_over_h_sleeve",
        avg_win_pct: 12.1, avg_loss_pct: -8.2, payoff_ratio: 1.48,
        daily_t_stat: 2.82, exit_day_count: 1820, avg_holding_days: 17.4, stability_grade: "B",
      },
      robustness: {
        scope: "selected_walk_forward_test_trades", distinct_stocks: 1578,
        positive_test_years: 6, test_years: 9, worst_test_year_return_pct: -2.511,
        additional_round_trip_cost_pct: 0.2, stressed_avg_return_pct: 0.611,
        stressed_profit_factor: 1.109, stressed_win_rate_pct: 40.37, cost_stress_pass: true,
      },
      by_regime: [
        { regime: "bear_high_vol", sample_count: 500, avg_return_pct: -1.2 },
        { regime: "bull_normal_vol", sample_count: 3000, avg_return_pct: 2.5 },
        { regime: "range_high_vol", sample_count: 1000, avg_return_pct: 0.7 },
      ],
      exit_breakdown: [
        { reason: "time_stop", count: 11000, share_pct: 79.5, avg_return_pct: 1.9 },
        { reason: "risk_stop", count: 2100, share_pct: 15.2, avg_return_pct: -12.4 },
        { reason: "gap_stop", count: 730, share_pct: 5.3, avg_return_pct: -15.1 },
      ],
    }),
    family("persistent_momentum", {
      robustness: {
        scope: "selected_walk_forward_test_trades", distinct_stocks: 1599,
        positive_test_years: 5, test_years: 9, worst_test_year_return_pct: -3.675,
        additional_round_trip_cost_pct: 0.2, stressed_avg_return_pct: -0.118,
        stressed_profit_factor: 0.982, stressed_win_rate_pct: 40.53, cost_stress_pass: false,
      },
    }),
    family("signed_volume_continuation", {
      robustness: {
        scope: "selected_walk_forward_test_trades", distinct_stocks: 1892,
        positive_test_years: 7, test_years: 9, worst_test_year_return_pct: -3.901,
        additional_round_trip_cost_pct: 0.2, stressed_avg_return_pct: 0.009,
        stressed_profit_factor: 1.002, stressed_win_rate_pct: 39.19, cost_stress_pass: true,
      },
    }),
    family("breakout", { metrics: { sample_count: 9847, avg_return_pct: -0.14, profit_factor: 0.962 } }),
  ], {
    annual_high_proximity: { actionable: true, reason_codes: [] },
    persistent_momentum: { actionable: true, reason_codes: [] },
    signed_volume_continuation: { actionable: true, reason_codes: [] },
    breakout: {
      actionable: false,
      reason_codes: ["out_of_sample_net_expectancy_not_positive", "out_of_sample_profit_factor_not_above_one"],
    },
  });

  const rows = buildStrategyEvidence(input, { evidenceOnly: false }).long;
  const ahp = rows.find((r) => r.family === "annual_high_proximity");
  const pm = rows.find((r) => r.family === "persistent_momentum");
  const sv = rows.find((r) => r.family === "signed_volume_continuation");
  const brk = rows.find((r) => r.family === "breakout");

  assert.equal(ahp.metrics.sleeveMaxDrawdownPct, -17.36);
  assert.equal(ahp.metrics.payoffRatio, 1.48);
  assert.equal(ahp.metrics.dailyTStat, 2.82);
  assert.equal(ahp.metrics.avgHoldingDays, 17.4);
  assert.deepEqual(ahp.byRegime.map((r) => r.regime), ["bull_normal_vol", "range_high_vol", "bear_high_vol"]);
  assert.deepEqual(ahp.exitBreakdown.map((e) => e.reason), ["time_stop", "risk_stop", "gap_stop"]);
  assert.equal(ahp.exitBreakdown[1].label, "風險停損");
  assert.equal(exitReasonLabel("stop_first_same_bar"), "同根先計停損");
  assert.equal(isStressFragile(ahp), false);
  assert.equal(isStressThin(ahp), false);
  assert.equal(isStressFragile(pm), true);
  assert.equal(isStressFragile(sv), false);
  assert.equal(isStressThin(sv), true);
  assert.equal(brk.gate.status, "fail");
  assert.deepEqual(brk.gate.reasonLabels, ["樣本外淨平均未大於 0%", "樣本外 PF 未大於 1.0"]);
  assert.equal(formatGateReason("out_of_sample_sample_insufficient"), "樣本外筆數不足（需 ≥ 30 筆）");
});

test("sortHorizonEntries orders chronologically (1d..20d) and sortRegimeRows orders bull->range->bear", () => {
  const sortedH = sortHorizonEntries({ "10d": { avg_return_pct: 1 }, "1d": { avg_return_pct: 2 }, "20d": { avg_return_pct: 3 }, "3d": { avg_return_pct: 4 }, "5d": { avg_return_pct: 5 } });
  assert.deepEqual(sortedH.map((e) => e.horizon), ["1d", "3d", "5d", "10d", "20d"]);
  const sortedR = sortRegimeRows([
    { regime: "range_normal_vol" }, { regime: "bear_high_vol" }, { regime: "bull_high_vol" },
    { regime: "bull_normal_vol" }, { regime: "bear_normal_vol" }, { regime: "range_high_vol" },
  ]);
  assert.deepEqual(sortedR.map((r) => r.regime), [
    "bull_normal_vol", "bull_high_vol", "range_normal_vol", "range_high_vol", "bear_normal_vol", "bear_high_vol",
  ]);
  assert.equal(strategyRegimeLabel("range_high_vol"), "區間／高波動");
});

test("normalizeExitBreakdown handles both array and object payloads fail-softly", () => {
  const fromDict = normalizeExitBreakdown({ gap_stop: { count: 10, avg_return_pct: -12 }, time_stop: { count: 90, avg_return_pct: 2.1 } });
  assert.deepEqual(fromDict.map((x) => x.reason), ["time_stop", "gap_stop"]);
  assert.equal(fromDict[0].sharePct, 90);
  assert.deepEqual(normalizeExitBreakdown(null), []);
});

test("computeCostSummary computes exact explicit + round-trip slippage total", () => {
  const summary = computeCostSummary({
    buy_commission_pct: 0.1425,
    sell_commission_pct: 0.1425,
    sell_tax_pct: 0.3,
    round_trip_explicit_cost_pct: 0.585,
    slippage_bps_per_side: 10.0,
  });
  assert.equal(summary.explicitPct, 0.585);
  assert.equal(summary.roundTripSlippagePct, 0.2);
  assert.ok(Math.abs(summary.totalRoundTripPct - 0.785) < 1e-9);
  assert.equal(computeCostSummary(null), null);
});

test("hasExecutableTradePlan strictly enforces evidence_gate.actionable === true", () => {
  const valid = {
    is_active_signal: true,
    decision: "wait_pullback",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  assert.equal(hasExecutableTradePlan(valid), true);
  assert.equal(hasExecutableTradePlan({ ...valid, evidence_gate: { actionable: false } }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, evidence_gate: { actionable: "true" } }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, evidence_gate: {} }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, evidence_gate: null }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, decision: "wait_entry_open" }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, decision: "avoid_or_reduce" }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, decision: "wait_backtest_evidence" }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, is_active_signal: false }), false);
  assert.equal(hasExecutableTradePlan({ ...valid, entry: { range: [100, null] } }), false);
});

test("filterAndSortSignals prioritizes actionable plans before avoid/blocked and detects multi-family conflicts", () => {
  const signals = [
    {
      stock_id: "3005", name: "神基", family: "distribution_warning", decision: "avoid_or_reduce",
      evidence_gate: { actionable: true, direction: "avoid" },
      market_view: { stance: "bullish", score: 54 },
      technical: { day_return_pct: -2.1, ma20_gap_pct: 9.0, volume_ratio: 2.4, median_turnover_20d_million: 120 },
      backtest: { walk_forward_market: { avg_return_pct: 0.177, profit_factor: 1.051 } },
      entry: { range: [] },
    },
    {
      stock_id: "4105", name: "東洋", family: "breakout", decision: "wait_backtest_evidence",
      evidence_gate: { actionable: false, direction: "long" },
      market_view: { stance: "bullish", score: 74 },
      technical: { day_return_pct: 4.5, ma20_gap_pct: 6.2, volume_ratio: 3.1, median_turnover_20d_million: 80 },
      backtest: { walk_forward_market: { avg_return_pct: -0.14, profit_factor: 0.962 } },
      entry: { range: [] },
    },
    {
      stock_id: "1477", name: "聚陽", family: "signed_volume_continuation", decision: "wait_pullback",
      evidence_gate: { actionable: true, direction: "long" },
      market_view: { stance: "bullish", score: 42 },
      chip_confirmation: { status: "pass", pass_count: 3, required_count: 3 },
      technical: { day_return_pct: 0.52, ma20_gap_pct: 8.2, volume_ratio: 0.21, median_turnover_20d_million: 250 },
      backtest: { walk_forward_market: { avg_return_pct: 0.209, profit_factor: 1.036 } },
      entry: { range: [267.15, 275.25] },
    },
    {
      stock_id: "3005", name: "神基", family: "annual_high_proximity", decision: "wait_entry_open",
      evidence_gate: { actionable: true, direction: "long" },
      market_view: { stance: "bullish", score: 54 },
      chip_confirmation: { status: "pass", pass_count: 3, required_count: 3 },
      technical: { day_return_pct: -2.1, ma20_gap_pct: 9.0, volume_ratio: 2.4, median_turnover_20d_million: 120 },
      backtest: { walk_forward_market: { avg_return_pct: 0.811, profit_factor: 1.148 } },
      entry: { range: [] },
    },
  ];

  const stockMap = buildStockSignalMap(signals);
  assert.equal(stockMap.get("3005").count, 2);
  assert.equal(stockMap.get("3005").hasConflict, true);
  assert.equal(stockMap.get("1477").hasConflict, false);

  // Default priority puts wait_pullback -> wait_entry_open -> avoid_or_reduce -> wait_backtest_evidence
  const defaultOrder = filterAndSortSignals(signals);
  assert.deepEqual(defaultOrder.map((s) => `${s.stock_id}:${s.decision}`), [
    "1477:wait_pullback",
    "3005:wait_entry_open",
    "3005:avoid_or_reduce",
    "4105:wait_backtest_evidence",
  ]);

  assert.equal(filterAndSortSignals(signals, { bucket: "trade_plan" }).length, 1);
  assert.equal(filterAndSortSignals(signals, { bucket: "research_only" }).length, 1);
  assert.equal(filterAndSortSignals(signals, { bucket: "multi_family" }).length, 2);
  assert.equal(filterAndSortSignals(signals, { chipPassedOnly: true }).length, 2);
  assert.equal(filterAndSortSignals(signals, { minTurnoverMillion: 200 }).length, 1);
  assert.deepEqual(filterAndSortSignals(signals, { sortBy: "ma20_gap" }).map((s) => s.stock_id), ["4105", "1477", "3005", "3005"]);
  assert.deepEqual(filterAndSortSignals(signals, { sortBy: "turnover" }).map((s) => s.stock_id), ["1477", "3005", "3005", "4105"]);
});

test("strategyExitPolicyDescription localizes known exit policies and preserves fallback", () => {
  assert.match(strategyExitPolicyDescription("avoidance_horizon", "raw"), /固定觀察期避跌效益/);
  assert.match(strategyExitPolicyDescription("bracket_trailing", "raw"), /\+8%.*次根 K 棒/);
  assert.match(strategyExitPolicyDescription("time_or_emergency_stop", "raw"), /災難停損線/);
  assert.equal(strategyExitPolicyDescription("custom_policy", "Custom English fallback"), "Custom English fallback");
  assert.equal(strategyExitPolicyDescription("custom_policy", null), "");
});

test("marketDriverLabel localizes calibrated and legacy market_view drivers with safe fallback", () => {
  assert.equal(MARKET_DRIVER_NAMES.annual_high_proximity, "年度高點接近度");
  assert.equal(MARKET_DRIVER_NAMES.volatility, "低波動防禦");
  assert.equal(marketDriverLabel("annual_high_proximity"), "年度高點接近度");
  assert.equal(marketDriverLabel("volatility"), "低波動防禦");
  assert.equal(marketDriverLabel("trend"), "趨勢");
  assert.equal(marketDriverLabel("signed_volume"), "量價延續");
  assert.equal(marketDriverLabel("industry_relative_strength"), "產業相對強弱");
  assert.equal(marketDriverLabel("chip"), "籌碼");
  assert.equal(marketDriverLabel("valuation"), "估值");
  assert.equal(marketDriverLabel("custom_alpha_factor"), "custom_alpha_factor");
  assert.equal(marketDriverLabel(""), "");
  assert.equal(marketDriverLabel(null), "");
  assert.equal(marketDriverLabel(undefined), "");

  for (const protoKey of ["toString", "constructor", "valueOf", "__proto__"]) {
    const label = marketDriverLabel(protoKey);
    assert.equal(typeof label, "string");
    assert.equal(label, protoKey);
  }
});

test("selectMarketViewDrivers filters non-scoring drivers, ranks by |score * weight|, and breaks ties deterministically", () => {
  const view = {
    drivers: [
      { id: "theme_opportunity", weight: 0.1, score: 50 },
      { id: "data_quality", weight: 0.0, score: null },
      { id: "trend", weight: 0.0, score: 90 },
      { id: "signed_volume", weight: -0.1, score: 80 },
      { id: "chip", weight: 0.2, score: Number.NaN },
      { id: "valuation", weight: 0.2, score: null },
      { id: "bad_weight", weight: Number.NaN, score: 99 },
      { id: "volatility", weight: 0.63, score: -50 }, // |impact| = 31.5
      { id: "annual_high_proximity", weight: 0.27, score: 100 }, // |impact| = 27.0
      { id: "zeta_tie", weight: 0.5, score: 40 }, // |impact| = 20.0
      { id: "alpha_tie", weight: 0.5, score: -40 }, // |impact| = 20.0 (tie -> alpha_tie before zeta_tie)
      { id: "implicit_unit_weight", score: 10 }, // weight omitted -> defaults to 1, |impact| = 10.0
    ],
  };

  assert.deepEqual(
    selectMarketViewDrivers(view).map((d) => d.id),
    ["volatility", "annual_high_proximity", "alpha_tie"],
  );
  assert.deepEqual(
    selectMarketViewDrivers(view, 5).map((d) => d.id),
    ["volatility", "annual_high_proximity", "alpha_tie", "zeta_tie", "implicit_unit_weight"],
  );
  assert.deepEqual(selectMarketViewDrivers(view, 0), []);
  assert.deepEqual(selectMarketViewDrivers(null), []);
  assert.deepEqual(selectMarketViewDrivers({ drivers: null }), []);
});

test("selectMarketViewDrivers rejects empty/whitespace/nullish and padded excluded IDs and trims tie-break keys", () => {
  const malformedView = {
    drivers: [
      { id: "", weight: 0.5, score: 95 },
      { id: "   ", weight: 0.5, score: 90 },
      { id: "\t\n", weight: 0.5, score: 85 },
      { id: null, weight: 0.5, score: 80 },
      { id: undefined, weight: 0.5, score: 75 },
      { weight: 0.5, score: 70 },
      { id: " theme_opportunity ", weight: 0.5, score: 65 },
      { id: " data_quality ", weight: 0.5, score: 60 },
      { id: "volatility", weight: 0.63, score: 10 },
    ],
  };
  assert.deepEqual(
    selectMarketViewDrivers(malformedView).map((d) => d.id),
    ["volatility"],
  );

  const paddedTieDrivers = [
    { id: "  zeta_tie  ", weight: 0.5, score: 40 },
    { id: "alpha_tie", weight: 0.5, score: -40 },
    { id: "  beta_tie ", weight: 0.5, score: 40 },
  ];
  assert.deepEqual(
    selectMarketViewDrivers({ drivers: paddedTieDrivers }).map((d) => d.id.trim()),
    ["alpha_tie", "beta_tie", "zeta_tie"],
  );
  assert.deepEqual(
    selectMarketViewDrivers({ drivers: [...paddedTieDrivers].reverse() }).map((d) => d.id.trim()),
    ["alpha_tie", "beta_tie", "zeta_tie"],
  );
});

test("labelers, hypotheses, and decision priority ignore Object.prototype keys", () => {
  for (const protoKey of ["toString", "constructor", "valueOf", "__proto__"]) {
    assert.equal(strategyFamilyLabel(protoKey), protoKey);
    assert.equal(strategyRegimeLabel(protoKey), protoKey);
    assert.equal(strategyExitPolicyLabel(protoKey), "出場規則未標示");
    assert.equal(strategyExitPolicyDescription(protoKey, "fallback desc"), "fallback desc");
    assert.equal(formatGateReason(protoKey), protoKey);
    assert.equal(exitReasonLabel(protoKey), protoKey);
  }
  const ev = buildStrategyEvidence({
    families: [family("constructor"), family("__proto__")],
    evidence_policy: { family_gates: {} },
  }, { evidenceOnly: false });
  assert.equal(ev.long.length, 2);
  for (const row of ev.long) {
    assert.equal(row.hypothesis, null);
    assert.equal(typeof row.label, "string");
  }

  const ranked = filterAndSortSignals([
    { stock_id: "2330", family: "breakout", decision: "toString", evidence_gate: { actionable: true } },
    { stock_id: "2317", family: "breakout", decision: "buy_on_confirmation", evidence_gate: { actionable: true } },
    { stock_id: "2454", family: "breakout", decision: "constructor", evidence_gate: { actionable: true } },
  ], { sortBy: "priority" });
  assert.deepEqual(ranked.map((s) => s.stock_id), ["2317", "2330", "2454"]);
});

test("multi_family filter trims stock_id and hasExecutableTradePlan rejects non-positive or inverted ranges", () => {
  const signals = [
    { stock_id: " 2330 ", family: "breakout", decision: "buy_on_confirmation", evidence_gate: { actionable: true } },
    { stock_id: "2330", family: "annual_high_proximity", decision: "wait_pullback", evidence_gate: { actionable: true } },
    { stock_id: "2317", family: "breakout", decision: "buy_on_confirmation", evidence_gate: { actionable: true } },
  ];
  const multi = filterAndSortSignals(signals, { bucket: "multi_family" });
  assert.equal(multi.length, 2);
  assert.deepEqual(multi.map((s) => s.stock_id.trim()), ["2330", "2330"]);

  const baseItem = {
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
  };
  assert.equal(hasExecutableTradePlan({ ...baseItem, entry: { range: [98.5, 102.0] } }), true);
  assert.equal(hasExecutableTradePlan({ ...baseItem, entry: { range: [100, 100] } }), true);
  for (const badRange of [[-10, -5], [-1, 10], [0, 0], [0, 50], [200, 100], [Number.NaN, 100], [true, 100], [100, Number.POSITIVE_INFINITY]]) {
    assert.equal(
      hasExecutableTradePlan({ ...baseItem, entry: { range: badRange } }),
      false,
      `expected false for range ${JSON.stringify(badRange)}`,
    );
  }
});

test("hasExecutableTradePlan honors final_decision veto in lockstep with chartModel", () => {
  const vetoed = {
    is_active_signal: true,
    decision: "buy_on_confirmation",
    final_decision: "wait_integrated_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  assert.equal(hasExecutableTradePlan(vetoed), false);
  assert.equal(
    hasExecutableTradePlan({ ...vetoed, final_decision: "wait_chip_confirmation" }),
    false,
  );
  assert.equal(
    hasExecutableTradePlan({ ...vetoed, final_decision: "avoid_or_reduce" }),
    false,
  );
  assert.equal(
    hasExecutableTradePlan({ ...vetoed, decision: "wait_for_signal", final_decision: "wait_pullback" }),
    true,
  );
});

test("hasExecutableTradePlan and trade_plan bucket suppress stale historical signals after K-line updates", () => {
  const signal = {
    stock_id: "2330",
    name: "台積電",
    family: "ma20_pullback",
    as_of: "2026-12-24",
    signal_date: "2026-12-24",
    signal_age_bars: 0,
    is_active_signal: true,
    decision: "wait_pullback",
    evidence_gate: { actionable: true, direction: "long" },
    entry: { range: [1000, 1020], valid_bars: 3 },
  };
  assert.equal(hasExecutableTradePlan(signal, { latestKlineDate: "2026-12-24", payloadAsOf: "2026-12-24" }), true);
  assert.equal(hasExecutableTradePlan(signal, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" }), false);
  assert.equal(
    filterAndSortSignals([signal], {
      bucket: "trade_plan",
      dateContext: { latestKlineDate: "2026-12-24", payloadAsOf: "2026-12-24" },
    }).length,
    1,
  );
  assert.equal(
    filterAndSortSignals([signal], {
      bucket: "trade_plan",
      dateContext: { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" },
    }).length,
    0,
  );
});
