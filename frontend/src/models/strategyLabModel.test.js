import assert from "node:assert/strict";
import test from "node:test";

import {
  biasBand,
  blockerLabels,
  buildStrategyLanes,
  decisionLabel,
  hasExecutablePlan,
  hasWatchlistExecutablePlan,
  isExperimentalPilot,
  marketDiagnostics,
  passedCriterionLabels,
  positionPlan,
  signalLane,
} from "./strategyLabModel.js";

function signal(overrides = {}) {
  const base = {
    stock_id: "2330",
    strategy_id: "persistent_momentum_right_side",
    family: "persistent_momentum",
    decision: "buy_on_confirmation",
    execution_lane: "right_side",
    chase: "chase_allowed",
    is_active_signal: true,
    entry: { range: [100, 102], valid_bars: 1 },
    exit: { stop: 90, targets: [], time_stop_days: 20 },
    evidence_gate: { actionable: true, reason_codes: [] },
    market_view: { stance: "bullish", score: 55, bias_band: "strong_bullish", coverage_ratio: 0.8 },
    right_side: {
      status: "actionable",
      recommendation_score: 90,
      entry_policy: "next_session_stop_limit",
      trigger_price: 100,
      chase_cap: 102,
      stop: 90,
      max_position_pct: 5,
      market_regime_multiplier: 1,
      chip_position_multiplier: 0.5,
      effective_position_multiplier: 0.5,
      effective_max_position_pct: 2.5,
      starter_pct_of_planned_position: 35,
      suggested_initial_position_pct: 0.875,
    },
    exit_alert: { triggered: false, status: "available" },
  };
  return {
    ...base,
    ...overrides,
    entry: { ...base.entry, ...(overrides.entry || {}) },
    exit: { ...base.exit, ...(overrides.exit || {}) },
    evidence_gate: { ...base.evidence_gate, ...(overrides.evidence_gate || {}) },
    right_side: Object.prototype.hasOwnProperty.call(overrides, "right_side")
      ? (overrides.right_side == null ? null : { ...base.right_side, ...overrides.right_side })
      : base.right_side,
    exit_alert: { ...base.exit_alert, ...(overrides.exit_alert || {}) },
  };
}

test("right-side lane requires an executable confirmed plan", () => {
  const item = signal();
  assert.equal(signalLane(item), "right_side");
  assert.equal(hasExecutablePlan(item), true);

  const blocked = signal({
    decision: "wait_chip_confirmation",
    execution_lane: "confirmation",
    entry: { range: [], valid_bars: 0 },
    right_side: { status: "blocked_chip_confirmation", recommendation_score: 90 },
  });
  assert.equal(signalLane(blocked), "confirmation");
  assert.equal(hasExecutablePlan(blocked), false);
});

test("actionable and conditional signals without an entry range stay out of the right-side lane", () => {
  for (const status of ["actionable", "conditional"]) {
    const item = signal({
      entry: { range: [], valid_bars: 0 },
      right_side: { status, recommendation_score: 90 },
    });
    assert.equal(hasExecutablePlan(item), false, `${status} must not be executable`);
    assert.equal(signalLane(item), "confirmation", `${status} must fall back to confirmation`);
    const lanes = buildStrategyLanes({ current_signals: [item], right_side_candidates: [item] });
    assert.equal(lanes.right_side.length, 0, `${status} must not be recommended on the right side`);
    assert.equal(lanes.confirmation.length, 1, `${status} must remain visible as confirmation-only`);
  }
});

test("failed evidence stays out of the right-side lane", () => {
  const item = signal({
    evidence_gate: { actionable: false, reason_codes: ["out_of_sample_net_expectancy_not_positive"] },
  });
  assert.equal(hasExecutablePlan(item), false);
  assert.equal(signalLane(item), "confirmation");
  const lanes = buildStrategyLanes({ current_signals: [item], right_side_candidates: [item] });
  assert.equal(lanes.right_side.length, 0);
  assert.equal(lanes.confirmation.length, 1);
});

test("incomplete exit data stays out of the right-side lane", () => {
  const item = signal({
    exit_alert: { triggered: false, status: "insufficient" },
  });
  assert.equal(hasExecutablePlan(item), false);
  assert.equal(signalLane(item), "confirmation");
  const lanes = buildStrategyLanes({ current_signals: [item], right_side_candidates: [item] });
  assert.equal(lanes.right_side.length, 0);
  assert.equal(lanes.confirmation.length, 1);
});

test("malformed price and stop contracts stay out of executable lanes", () => {
  const cases = [
    signal({ entry: { range: [102, 100] } }),
    signal({ entry: { range: [100, 102] }, exit: { stop: null } }),
    signal({ right_side: { trigger_price: 101 } }),
    signal({ right_side: { chase_cap: 99 } }),
    signal({ right_side: { stop: 100 } }),
    signal({ right_side: { entry_policy: "market" } }),
    signal({ entry: { valid_bars: 2 } }),
  ];
  for (const item of cases) {
    assert.equal(hasExecutablePlan(item), false);
    assert.equal(signalLane(item), "confirmation");
  }
});

test("right-side duplicated prices reject a single 0.01 market tick mismatch", () => {
  const cases = [
    signal({ entry: { range: [100.01, 102] } }),
    signal({ entry: { range: [100, 102.01] } }),
    signal({ right_side: { trigger_price: 100.01 } }),
    signal({ right_side: { chase_cap: 102.01 } }),
    signal({ exit: { stop: 90.01 } }),
    signal({ right_side: { stop: 90.01 } }),
  ];
  for (const item of cases) {
    assert.equal(hasExecutablePlan(item), false);
    assert.equal(signalLane(item), "confirmation");
  }
});

test("generic breakout or chase flags cannot impersonate the exact right-side contract", () => {
  for (const item of [
    signal({ execution_lane: "breakout", right_side: null }),
    signal({ execution_lane: "confirmation", chase: "chase_allowed", right_side: null }),
  ]) {
    assert.equal(signalLane(item), "confirmation");
    assert.equal(buildStrategyLanes({ current_signals: [item] }).right_side.length, 0);
  }

  const genericPilot = signal({
    strategy_id: "breakout_base",
    family: "breakout",
    execution_lane: "breakout",
    entry: { valid_bars: 3 },
  });
  genericPilot.right_side = {
    status: "experimental_pilot",
    effective_max_position_pct: 0.5,
    suggested_initial_position_pct: 0.25,
  };
  assert.equal(hasExecutablePlan(genericPilot), true, "the generic breakout remains a generic price plan");
  assert.equal(isExperimentalPilot(genericPilot), false);
  assert.equal(signalLane(genericPilot), "confirmation");
  assert.equal(buildStrategyLanes({ current_signals: [genericPilot] }).experimental.length, 0);
});

test("right-side execution requires an explicit chase-allowed final contract", () => {
  for (const item of [
    signal({ chase: "do_not_chase" }),
    signal({ integrated: { chase: "do_not_chase" } }),
  ]) {
    assert.equal(hasExecutablePlan(item), false);
    assert.equal(signalLane(item), "confirmation");
  }
});

test("all right-side lanes require a bounded internally consistent position contract", () => {
  const cases = [
    signal({ right_side: { market_regime_multiplier: null } }),
    signal({ right_side: { market_regime_multiplier: 0 } }),
    signal({ right_side: { market_regime_multiplier: 1.01 } }),
    signal({ right_side: { chip_position_multiplier: null } }),
    signal({ right_side: { chip_position_multiplier: 0 } }),
    signal({ right_side: { chip_position_multiplier: Number.POSITIVE_INFINITY } }),
    signal({ right_side: { effective_position_multiplier: 2 } }),
    signal({ right_side: { effective_max_position_pct: 6 } }),
    signal({ right_side: { suggested_initial_position_pct: 3 } }),
    signal({ right_side: { starter_pct_of_planned_position: 0 } }),
    signal({ right_side: { effective_max_position_pct: 2.4 } }),
  ];
  for (const item of cases) {
    assert.equal(hasExecutablePlan(item), false);
    assert.equal(signalLane(item), "confirmation");
  }
});

test("all right-side statuses bind effective size to market times chip multipliers", () => {
  for (const status of ["actionable", "conditional", "experimental_pilot"]) {
    const position = status === "experimental_pilot"
      ? {
        max_position_pct: 1,
        effective_max_position_pct: 0.5,
        starter_pct_of_planned_position: 50,
        suggested_initial_position_pct: 0.25,
      }
      : {};
    const mismatched = signal({ right_side: {
      status,
      market_regime_multiplier: 1,
      chip_position_multiplier: 1,
      effective_position_multiplier: 0.5,
      ...position,
    } });
    assert.equal(hasExecutablePlan(mismatched), false, `${status}: 1 x 1 cannot equal 0.5`);
    assert.equal(signalLane(mismatched), "confirmation");

    const boundary = signal({ right_side: {
      status,
      market_regime_multiplier: 1,
      chip_position_multiplier: 1,
      effective_position_multiplier: 1,
      max_position_pct: status === "experimental_pilot" ? 0.5 : 5,
      effective_max_position_pct: status === "experimental_pilot" ? 0.5 : 5,
      starter_pct_of_planned_position: status === "experimental_pilot" ? 50 : 100,
      suggested_initial_position_pct: status === "experimental_pilot" ? 0.25 : 5,
    } });
    assert.equal(hasExecutablePlan(boundary), true, `${status}: 1 x 1 boundary must remain valid`);
    assert.equal(
      signalLane(boundary),
      status === "experimental_pilot" ? "experimental" : "right_side",
    );
  }
});

test("position arithmetic allows three-decimal rounding but rejects larger drift", () => {
  const rounded = signal({ right_side: {
    market_regime_multiplier: 0.5,
    chip_position_multiplier: 0.35,
    effective_position_multiplier: 0.175,
    max_position_pct: 3,
    effective_max_position_pct: 0.525,
    starter_pct_of_planned_position: 25,
    suggested_initial_position_pct: 0.131,
  } });
  assert.equal(hasExecutablePlan(rounded), true);
  assert.equal(hasExecutablePlan(signal({ right_side: { effective_max_position_pct: 2.502 } })), false);
});

test("pullback lane also requires a complete executable plan", () => {
  const valid = signal({
    decision: "wait_pullback",
    execution_lane: "pullback",
    chase: "pullback_only",
    right_side: null,
    entry: { range: [96, 98], valid_bars: 3 },
    exit: { stop: 92 },
  });
  assert.equal(signalLane(valid), "pullback");
  const blocked = signal({
    decision: "wait_pullback",
    execution_lane: "pullback",
    chase: "pullback_only",
    right_side: null,
    entry: { range: [], valid_bars: 0 },
    exit: { stop: null },
    evidence_gate: { actionable: false },
  });
  assert.equal(hasExecutablePlan(blocked), false);
  assert.equal(signalLane(blocked), "confirmation");
});

test("pullback and risk signals cannot leak into right-side recommendations", () => {
  assert.equal(signalLane(signal({ decision: "wait_pullback", execution_lane: "pullback", chase: "pullback_only" })), "pullback");
  assert.equal(signalLane(signal({ decision: "avoid_or_reduce", execution_lane: "risk", market_view: { stance: "bullish", score: 70 } })), "risk");
  assert.equal(signalLane(signal({ exit_alert: { triggered: true } })), "risk");
});

test("lane builder de-duplicates the same stock and keeps strategy confluence", () => {
  const first = signal();
  const second = signal({ strategy_id: "signed_volume_right_side", family: "signed_volume_continuation", right_side: { status: "conditional", recommendation_score: 80 } });
  const lanes = buildStrategyLanes({ current_signals: [first, second], right_side_candidates: [first] });
  assert.equal(lanes.right_side.length, 1);
  assert.equal(lanes.right_side[0].confluence_count, 2);
  assert.deepEqual(new Set(lanes.right_side[0].confluence_families), new Set(["persistent_momentum", "signed_volume_continuation"]));
});

test("one stock appears in only its highest-priority safe lane", () => {
  const pilot = signal({
    strategy_id: "signed_volume_right_side",
    right_side: {
      status: "experimental_pilot",
      max_position_pct: 2,
      market_regime_multiplier: 0.5,
      chip_position_multiplier: 0.5,
      effective_position_multiplier: 0.25,
      effective_max_position_pct: 0.5,
      starter_pct_of_planned_position: 50,
      suggested_initial_position_pct: 0.25,
    },
  });
  const watch = signal({
    strategy_id: "breakout_right_side",
    decision: "wait_right_side_confirmation",
    execution_lane: "confirmation",
    chase: "do_not_chase",
    entry: { range: [], valid_bars: 0 },
    evidence_gate: { actionable: false },
    right_side: { status: "watch" },
  });
  const lanes = buildStrategyLanes({
    current_signals: [pilot, watch],
    right_side_candidates: [pilot, watch],
  });
  assert.equal(lanes.experimental.length, 1);
  assert.equal(lanes.experimental[0].stock_id, "2330");
  assert.equal(lanes.experimental[0].confluence_count, 1);
  assert.equal(lanes.confirmation.length, 0);
});

test("evidence and chip blockers remain explicit and never become a price plan", () => {
  const item = signal({
    decision: "wait_backtest_evidence",
    execution_lane: "evidence",
    entry: { range: [], valid_bars: 0 },
    evidence_gate: { actionable: false, reason_codes: ["out_of_sample_net_expectancy_not_positive"] },
    right_side: { status: "watch", blocking_reasons: ["current_regime_evidence"] },
    chip_confirmation: { status: "fail", pass_count: 1, required_count: 3 },
  });
  assert.equal(hasExecutablePlan(item), false);
  assert.deepEqual(blockerLabels(item), [
    "目前盤勢下的樣本證據不足",
    "時間切分驗證淨期望尚未轉正",
    "近期籌碼僅通過 1/3",
  ]);
});

test("bias bands preserve weak directional states instead of overstating them", () => {
  assert.equal(biasBand({ score: 7 }), "weak_bullish");
  assert.equal(biasBand({ score: -4 }), "weak_bearish");
  assert.equal(biasBand({ score: 52 }), "strong_bullish");
  assert.equal(biasBand({ score: 52, quality_status: "quarantined" }), "unavailable");
});

test("market diagnostics prefer backend summary and safely fall back to decisions", () => {
  const declared = marketDiagnostics({
    market_context: { total: 100, bullish_count: 30, bearish_count: 70, bullish_ratio: 0.3, average_coverage_ratio: 0.7, interpretation: "weak_market_breadth_not_threshold_strictness" },
    regime: { breadth_above_ma20: 0.25, median_return_20d: -8 },
  });
  assert.equal(declared.bullish_ratio, 0.3);
  assert.equal(declared.breadth_above_ma20, 0.25);

  const fallback = marketDiagnostics({ stock_decisions: [
    { market_view: { stance: "bullish", coverage_ratio: 0.8 } },
    { market_view: { stance: "bearish", coverage_ratio: 0.6 } },
  ] });
  assert.equal(fallback.total, 2);
  assert.equal(fallback.bullish_ratio, 0.5);
  assert.equal(fallback.average_coverage_ratio, 0.7);
});

test("position plan applies market and chip multiplier to the disclosed cap", () => {
  const plan = positionPlan(signal({ right_side: {
    market_regime_multiplier: 0.5,
    chip_position_multiplier: 0.35,
    effective_position_multiplier: 0.175,
    starter_pct_of_planned_position: 25,
    max_position_pct: 3,
    effective_max_position_pct: 0.525,
    suggested_initial_position_pct: 0.131,
  } }));
  assert.equal(plan.multiplier_pct, 17.5);
  assert.equal(plan.starter_pct, 25);
  assert.equal(plan.base_max_pct, 3);
  assert.ok(Math.abs(plan.adjusted_max_pct - 0.525) < 1e-10);
  assert.equal(plan.initial_pct, 0.131);
  assert.equal(plan.is_integrated, false);
  assert.equal(plan.valuation_multiplier_pct, null);
});

test("integrated valuation reduction takes priority in the displayed position plan", () => {
  const plan = positionPlan(signal({
    right_side: {
      effective_position_multiplier: 0.5,
      starter_pct_of_planned_position: 25,
      max_position_pct: 3,
      effective_max_position_pct: 1.5,
      suggested_initial_position_pct: 0.375,
    },
    integrated: {
      valuation_position_multiplier: 0.65,
      effective_max_position_pct: 0.975,
      suggested_initial_position_pct: 0.244,
    },
  }));
  assert.equal(plan.multiplier_pct, 32.5);
  assert.equal(plan.starter_pct, 25);
  assert.equal(plan.base_max_pct, 3);
  assert.equal(plan.adjusted_max_pct, 0.975);
  assert.equal(plan.initial_pct, 0.244);
  assert.equal(plan.is_integrated, true);
  assert.equal(plan.valuation_multiplier_pct, 65);
  assert.equal(plan.is_valid, true);
});

test("partial or inconsistent integrated positions invalidate the final execution plan", () => {
  const cases = [
    { valuation_position_multiplier: 0.65, effective_max_position_pct: 1.625 },
    { valuation_position_multiplier: 0.65, effective_position_multiplier: 0.325, effective_max_position_pct: 100, suggested_initial_position_pct: 50 },
    { valuation_position_multiplier: 0.65, effective_position_multiplier: 0.4, effective_max_position_pct: 1.625, suggested_initial_position_pct: 0.569 },
  ];
  for (const integrated of cases) {
    const item = signal({ integrated });
    assert.equal(hasExecutablePlan(item), false);
    assert.equal(signalLane(item), "confirmation");
    assert.deepEqual(positionPlan(item), {
      multiplier_pct: null,
      starter_pct: null,
      base_max_pct: null,
      adjusted_max_pct: null,
      initial_pct: null,
      is_integrated: false,
      valuation_multiplier_pct: null,
      is_valid: false,
    });
  }
});

function watchlistRow(overrides = {}) {
  const validation = signal();
  const base = {
    strategy_validation: validation,
    valuation_tier: "合理",
    chase: "chase_allowed",
    suggest_buy_range: [100, 102],
    suggest_stop_loss: 90,
    entry_plan: {
      buy_range: [100, 102],
      risk_stop: 90,
      tranches: [],
      order_type: "next_session_stop_limit",
      trigger_price: 100,
      chase_cap: 102,
      valid_bars: 1,
    },
    exit_plan: { stop: 90, targets: [], time_stop_days: 20 },
    position_plan: {
      base_max_position_pct: 5,
      canonical_position_multiplier: 0.5,
      valuation_position_multiplier: 1,
      effective_position_multiplier: 0.5,
      effective_max_position_pct: 2.5,
      suggested_initial_position_pct: 0.875,
    },
  };
  return { ...base, ...overrides };
}

test("watchlist execution requires every duplicated price, stop, and position contract to agree", () => {
  assert.equal(hasWatchlistExecutablePlan(watchlistRow()), true);
  const cases = [
    watchlistRow({ entry_plan: { ...watchlistRow().entry_plan, buy_range: [99, 102] } }),
    watchlistRow({ entry_plan: { ...watchlistRow().entry_plan, risk_stop: 91 } }),
    watchlistRow({ exit_plan: { ...watchlistRow().exit_plan, stop: 91 } }),
    watchlistRow({ chase: "do_not_chase" }),
    watchlistRow({ position_plan: { ...watchlistRow().position_plan, effective_max_position_pct: 100 } }),
    watchlistRow({ position_plan: { ...watchlistRow().position_plan, canonical_position_multiplier: null } }),
  ];
  for (const row of cases) assert.equal(hasWatchlistExecutablePlan(row), false);
});

test("watchlist rejects a single 0.01 tick mismatch on every duplicated price surface", () => {
  const base = watchlistRow();
  const cases = [
    watchlistRow({ suggest_buy_range: [100.01, 102] }),
    watchlistRow({ suggest_buy_range: [100, 102.01] }),
    watchlistRow({ suggest_stop_loss: 90.01 }),
    watchlistRow({ entry_plan: { ...base.entry_plan, buy_range: [100.01, 102] } }),
    watchlistRow({ entry_plan: { ...base.entry_plan, buy_range: [100, 102.01] } }),
    watchlistRow({ entry_plan: { ...base.entry_plan, risk_stop: 90.01 } }),
    watchlistRow({ entry_plan: { ...base.entry_plan, trigger_price: 100.01 } }),
    watchlistRow({ entry_plan: { ...base.entry_plan, chase_cap: 102.01 } }),
    watchlistRow({ exit_plan: { ...base.exit_plan, stop: 90.01 } }),
  ];
  for (const row of cases) assert.equal(hasWatchlistExecutablePlan(row), false);
});

test("watchlist valuation-adjusted position contract remains executable only when arithmetic is exact", () => {
  const valid = watchlistRow({
    valuation_tier: "昂貴",
    position_plan: {
      base_max_position_pct: 5,
      canonical_position_multiplier: 0.5,
      valuation_position_multiplier: 0.65,
      effective_position_multiplier: 0.325,
      effective_max_position_pct: 1.625,
      suggested_initial_position_pct: 0.569,
    },
  });
  assert.equal(hasWatchlistExecutablePlan(valid), true);
  assert.equal(hasWatchlistExecutablePlan({ ...valid, valuation_tier: "合理" }), false);
});

test("watchlist keeps a valid pullback plan executable without a right-side position payload", () => {
  const validation = signal({
    decision: "wait_pullback",
    execution_lane: "pullback",
    chase: "pullback_only",
    right_side: null,
    entry: { range: [96, 98], valid_bars: 3 },
    exit: { stop: 92 },
  });
  const row = {
    strategy_validation: validation,
    valuation_tier: "合理",
    chase: "pullback_only",
    suggest_buy_range: [96, 98],
    suggest_stop_loss: 92,
    entry_plan: {
      buy_range: [96, 98],
      risk_stop: 92,
      tranches: [{ label: "第一筆", weight_pct: 30, limit_price: 98 }],
    },
    exit_plan: { stop: 92, targets: [110], time_stop_days: 10 },
    position_plan: null,
  };
  assert.equal(hasWatchlistExecutablePlan(row), true);
});

test("counter-regime pilot remains executable only with explicit risk data and tiny canonical cap", () => {
  const pilot = signal({
    exit_alert: { triggered: false, status: "available" },
    right_side: {
      status: "experimental_pilot",
      risk_class: "counter_regime_experimental",
      max_position_pct: 2,
      market_regime_multiplier: 0.5,
      chip_position_multiplier: 0.5,
      effective_position_multiplier: 0.25,
      effective_max_position_pct: 0.5,
      starter_pct_of_planned_position: 50,
      suggested_initial_position_pct: 0.25,
    },
  });
  assert.equal(signalLane(pilot), "experimental");
  assert.equal(hasExecutablePlan(pilot), true);
  assert.equal(isExperimentalPilot(pilot), true);
  const lanes = buildStrategyLanes({ current_signals: [pilot], right_side_candidates: [pilot] });
  assert.equal(lanes.right_side.length, 0);
  assert.equal(lanes.experimental.length, 1);
  assert.equal(lanes.counts.experimental, 1);
  const oversized = signal({
    exit_alert: { triggered: false, status: "available" },
    right_side: {
      status: "experimental_pilot",
      max_position_pct: 2,
      market_regime_multiplier: 0.75,
      chip_position_multiplier: 0.5,
      effective_position_multiplier: 0.375,
      effective_max_position_pct: 0.75,
      starter_pct_of_planned_position: 33.333,
      suggested_initial_position_pct: 0.25,
    },
  });
  assert.equal(signalLane(oversized), "confirmation");
  assert.equal(hasExecutablePlan(oversized), false);
  const missingRiskData = signal({
    decision: "wait_chip_confirmation",
    chase: "do_not_chase",
    execution_lane: "confirmation",
    entry: { range: [], valid_bars: 0 },
    exit_alert: { triggered: false, status: "insufficient" },
    right_side: { status: "blocked_exit_data" },
  });
  assert.equal(signalLane(missingRiskData), "confirmation");
  assert.equal(hasExecutablePlan(missingRiskData), false);
});

test("next-open research stays labelled as waiting with no executable plan", () => {
  const waiting = signal({
    family: "annual_high_proximity",
    decision: "wait_entry_open",
    execution_lane: "confirmation",
    entry: { range: [], valid_bars: 0 },
    exit: { stop: null, targets: [], time_stop_days: 20, policy: "time_or_emergency_stop" },
    right_side: null,
  });
  assert.equal(decisionLabel(waiting.decision), "等待隔日開盤確認");
  assert.equal(signalLane(waiting), "confirmation");
  assert.equal(hasExecutablePlan(waiting), false);
});

test("right-side evidence is labelled as retrospective temporal validation", () => {
  const labels = passedCriterionLabels(signal({ right_side: {
    criteria: [{ id: "fixed_rule_temporal_validation", state: "pass", weight: 25 }],
  } }));
  assert.deepEqual(labels, ["固定規則時間切分驗證"]);
});
