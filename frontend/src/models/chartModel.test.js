import assert from "node:assert/strict";
import test from "node:test";
import {
  isStrategyDecisionExecutable,
  isWatchlistPlanExecutable,
  mergeChartMarkers,
  normalizeChartBars,
  selectAnalysisPatternsForTimeframe,
} from "./chartModel.js";

test("normalizeChartBars sorts, deduplicates, and aligns candles with volume bars", () => {
  const { candles, volumes } = normalizeChartBars([
    { date: "2026-08-20", open: 100, high: 105, low: 99, close: 104, volume: 1200 },
    { date: "2026-08-18", open: 95, high: 98, low: 94, close: 96, volume: 800 },
    { date: "2026-08-20", open: 101, high: 106, low: 100, close: 103, volume: 9999 },
    { date: "2026-08-19", open: null, high: 100, low: 95, close: 98, volume: 500 },
  ]);
  assert.deepEqual(candles.map((bar) => bar.time), ["2026-08-18", "2026-08-20"]);
  assert.deepEqual(volumes.map((bar) => bar.time), ["2026-08-18", "2026-08-20"]);
  assert.equal(volumes.length, candles.length);
  assert.equal(volumes[1].value, 1200);
});

test("mergeChartMarkers merges pattern and branch markers in ascending time order", () => {
  const merged = mergeChartMarkers(
    [{ time: "2026-08-20", text: "P1" }],
    [{ time: "2026-08-18", text: "B1" }, { time: "2026-08-22", text: "B2" }],
  );
  assert.deepEqual(merged.map((m) => `${m.time}:${m.text}`), [
    "2026-08-18:B1",
    "2026-08-20:P1",
    "2026-08-22:B2",
  ]);
});

test("strategy and watchlist execution gates fail closed unless evidence_gate.actionable === true", () => {
  const validDecision = {
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  assert.equal(isStrategyDecisionExecutable(validDecision), true);
  assert.equal(isStrategyDecisionExecutable({ ...validDecision, evidence_gate: undefined }), false);
  assert.equal(isStrategyDecisionExecutable({ ...validDecision, evidence_gate: { actionable: null } }), false);
  assert.equal(isStrategyDecisionExecutable({ ...validDecision, evidence_gate: { actionable: false } }), false);

  const validRow = {
    suggest_buy_range: [100, 105],
    strategy_validation: {
      is_active_signal: true,
      decision: "wait_pullback",
      evidence_gate: { actionable: true },
    },
  };
  assert.equal(isWatchlistPlanExecutable(validRow), true);
  assert.equal(isWatchlistPlanExecutable({ ...validRow, strategy_validation: { ...validRow.strategy_validation, evidence_gate: undefined } }), false);
  assert.equal(isWatchlistPlanExecutable({ ...validRow, strategy_validation: { ...validRow.strategy_validation, evidence_gate: { actionable: false } } }), false);

  for (const badRange of [[-5, -1], [0, 100], [110, 100], [Number.NaN, 105], [100, Number.POSITIVE_INFINITY], [true, 105]]) {
    assert.equal(
      isStrategyDecisionExecutable({ ...validDecision, entry: { range: badRange } }),
      false,
      `expected isStrategyDecisionExecutable to reject ${JSON.stringify(badRange)}`,
    );
    assert.equal(
      isWatchlistPlanExecutable({ ...validRow, suggest_buy_range: badRange }),
      false,
      `expected isWatchlistPlanExecutable to reject ${JSON.stringify(badRange)}`,
    );
  }
});

test("daily analysis patterns are never exposed under weekly or monthly timeframes", () => {
  const payload = { tf: "D", patterns: [{ pattern_id: "cup" }] };
  assert.equal(selectAnalysisPatternsForTimeframe(payload, "D").length, 1);
  assert.deepEqual(selectAnalysisPatternsForTimeframe(payload, "W"), []);
  assert.deepEqual(selectAnalysisPatternsForTimeframe(payload, "M"), []);
});

test("normalizeChartBars drops non-positive OHLC, inverted high/low envelopes, and negative volume", () => {
  const { candles, volumes } = normalizeChartBars([
    { date: "2026-08-18", open: -10, high: -5, low: -20, close: -8, volume: 100 },
    { date: "2026-08-19", open: 0, high: 10, low: 0, close: 5, volume: 100 },
    { date: "2026-08-20", open: 100, high: 90, low: 110, close: 100, volume: 500 },
    { date: "2026-08-21", open: 100, high: 102, low: 101, close: 100, volume: 500 },
    { date: "2026-08-22", open: 100, high: 105, low: 98, close: 103, volume: -100 },
    { date: "2026-08-23", open: 100, high: 99, low: 95, close: 98, volume: 500 },
    { date: "2026-08-24", open: 100, high: 106, low: 98, close: 104, volume: 1200 },
    { date: "2026-08-25", open: 100, high: 104, low: 99, close: 102, volume: 0 },
  ]);
  assert.deepEqual(candles.map((b) => b.time), ["2026-08-24", "2026-08-25"]);
  assert.deepEqual(volumes.map((v) => v.time), ["2026-08-24", "2026-08-25"]);
  assert.equal(volumes[0].value, 1200);
  assert.equal(volumes[1].value, 0);
});

