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
});

test("daily analysis patterns are never exposed under weekly or monthly timeframes", () => {
  const payload = { tf: "D", patterns: [{ pattern_id: "cup" }] };
  assert.equal(selectAnalysisPatternsForTimeframe(payload, "D").length, 1);
  assert.deepEqual(selectAnalysisPatternsForTimeframe(payload, "W"), []);
  assert.deepEqual(selectAnalysisPatternsForTimeframe(payload, "M"), []);
});
