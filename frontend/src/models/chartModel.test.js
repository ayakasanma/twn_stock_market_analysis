import assert from "node:assert/strict";
import test from "node:test";
import {
  assessStrategyDecisionDate,
  assessWatchlistRowDate,
  isStrategyDecisionExecutable,
  isWatchlistPlanExecutable,
  latestIsoDate,
  mergeChartMarkers,
  normalizeChartBars,
  normalizeIsoDate,
  resolveLatestKlineBarDate,
  resolveManifestKlineDate,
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

test("ISO date normalization and manifest/bar resolution validate real calendar dates", () => {
  assert.equal(normalizeIsoDate("2026-12-28"), "2026-12-28");
  assert.equal(normalizeIsoDate(" 2026-12-28T13:45:00+08:00 "), "2026-12-28");
  assert.equal(normalizeIsoDate("2024-02-29"), "2024-02-29");
  for (const bad of ["2026-02-29", "2026-02-30", "2026-13-01", "2026/12/28", "not-a-date", "", "  ", null, undefined, 20261228, true]) {
    assert.equal(normalizeIsoDate(bad), null);
  }
  assert.equal(latestIsoDate("2026-12-24", "bad", "2026-12-28", "2026-12-26"), "2026-12-28");
  assert.equal(latestIsoDate(null, "", "bad"), null);

  assert.equal(
    resolveManifestKlineDate({
      as_of: "2026-12-24",
      production_freshness: { target_date: "2026-12-24" },
      incremental_updates: { kline: { as_of: "2026-12-28" } },
    }),
    "2026-12-28",
  );
  assert.equal(
    resolveManifestKlineDate({
      as_of: "2026-12-28",
      production_freshness: { target_date: "2026-12-28" },
    }),
    "2026-12-28",
  );
  assert.equal(
    resolveLatestKlineBarDate([
      { date: "2026-12-24" },
      { date: "2026-12-28" },
      { date: "2026-12-26" },
    ]),
    "2026-12-28",
  );
});

test("strategy decisions become non-executable historical signals once K-lines advance past strategy date", () => {
  const decision = {
    as_of: "2026-12-24",
    signal_date: "2026-12-24",
    signal_age_bars: 0,
    is_active_signal: true,
    final_decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105], valid_bars: 3 },
  };

  // Fresh equal dates remain executable
  const freshStatus = assessStrategyDecisionDate(decision, {
    latestKlineDate: "2026-12-24",
    analysisAsOf: "2026-12-24",
  });
  assert.equal(freshStatus.status, "current");
  assert.equal(freshStatus.isConsistent, true);
  assert.equal(freshStatus.isHistorical, false);
  assert.equal(isStrategyDecisionExecutable(decision, { latestKlineDate: "2026-12-24", analysisAsOf: "2026-12-24" }), true);

  // Static mode after market-close K-line patch (K-line 12/28 > strategy/analysis 12/24)
  const staleStatic = assessStrategyDecisionDate(decision, {
    latestKlineDate: "2026-12-28",
    marketKlineDate: "2026-12-28",
    analysisAsOf: "2026-12-24",
  });
  assert.equal(staleStatic.status, "historical");
  assert.equal(staleStatic.isConsistent, false);
  assert.equal(staleStatic.isHistorical, true);
  assert.equal(staleStatic.strategyDate, "2026-12-24");
  assert.equal(staleStatic.latestKlineDate, "2026-12-28");
  assert.equal(staleStatic.label, "歷史訊號");
  assert.equal(staleStatic.detail, "歷史訊號（策略日 2026-12-24，K 線已更新至 2026-12-28）");
  assert.equal(isStrategyDecisionExecutable(decision, { latestKlineDate: "2026-12-28", analysisAsOf: "2026-12-24" }), false);
  assert.equal(isStrategyDecisionExecutable(decision, "2026-12-28"), false);

  // Live API mode where analysis.as_of updated to 12/28 while cached strategy_decision.as_of is still 12/24
  const staleLive = assessStrategyDecisionDate(decision, { analysisAsOf: "2026-12-28" });
  assert.equal(staleLive.status, "historical");
  assert.equal(staleLive.isHistorical, true);
  assert.equal(staleLive.isConsistent, false);
  assert.equal(isStrategyDecisionExecutable(decision, { analysisAsOf: "2026-12-28" }), false);

  // Suspended stock whose own K-line stayed at 12/24 while market K-line moved to 12/28
  assert.equal(
    isStrategyDecisionExecutable(decision, { latestKlineDate: "2026-12-24", marketKlineDate: "2026-12-28" }),
    false,
  );
});

test("multi-bar confirmation windows stay executable only when evaluated on latest K-line date and within valid_bars", () => {
  const inWindow = {
    as_of: "2026-12-28",
    signal_date: "2026-12-24",
    signal_age_bars: 2,
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105], valid_bars: 3 },
  };
  assert.equal(isStrategyDecisionExecutable(inWindow, "2026-12-28"), true);
  // Once next trading day K-line arrives, decision.as_of lags behind
  assert.equal(isStrategyDecisionExecutable(inWindow, "2026-12-29"), false);
  // Exceeding valid_bars fails closed as historical
  assert.equal(isStrategyDecisionExecutable({ ...inWindow, signal_age_bars: 4 }, "2026-12-28"), false);
  // Older signal_date without explicit valid_bars window fails closed as historical
  const noWindow = {
    as_of: "2026-12-28",
    signal_date: "2026-12-24",
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  const noWindowStatus = assessStrategyDecisionDate(noWindow, "2026-12-28");
  assert.equal(noWindowStatus.status, "historical");
  assert.equal(noWindowStatus.isHistorical, true);
  assert.equal(isStrategyDecisionExecutable(noWindow, "2026-12-28"), false);
});

test("fresh non-executable wait/avoid decisions with signal_age_bars 1..3 and valid_bars=0 are not falsely flagged historical", () => {
  for (const [decisionKind, actionable] of [
    ["wait_chip_confirmation", true],
    ["wait_backtest_evidence", false],
    ["wait_integrated_confirmation", true],
    ["avoid_or_reduce", true],
    ["wait_entry_open", true],
  ]) {
    const freshBlocked = {
      as_of: "2026-12-28",
      signal_date: "2026-12-24",
      signal_age_bars: 2,
      is_active_signal: true,
      decision: decisionKind,
      final_decision: decisionKind,
      evidence_gate: { actionable },
      entry: { range: [], valid_bars: 0 },
    };
    const status = assessStrategyDecisionDate(freshBlocked, {
      latestKlineDate: "2026-12-28",
      analysisAsOf: "2026-12-28",
    });
    assert.equal(status.status, "current", `${decisionKind} should be current on matching as_of`);
    assert.equal(status.isHistorical, false, `${decisionKind} must not be falsely labeled historical`);
    assert.equal(status.isConsistent, true);
    assert.equal(isStrategyDecisionExecutable(freshBlocked, "2026-12-28"), false);

    // 1-arg call without external date also must not falsely flag historical
    assert.equal(assessStrategyDecisionDate(freshBlocked).isHistorical, false);

    // Once K-line advances past as_of, it DOES become historical
    const staleBlocked = assessStrategyDecisionDate(freshBlocked, "2026-12-29");
    assert.equal(staleBlocked.status, "historical");
    assert.equal(staleBlocked.isHistorical, true);
    assert.equal(staleBlocked.detail, "歷史訊號（策略日 2026-12-28，K 線已更新至 2026-12-29）");

    // Beyond the 3-bar confirmation lookback (age > 3) still marks historical
    const expiredBlocked = assessStrategyDecisionDate({ ...freshBlocked, signal_age_bars: 4 }, "2026-12-28");
    assert.equal(expiredBlocked.status, "historical");
    assert.equal(expiredBlocked.isHistorical, true);
  }
});

test("strategy date checks fail closed on missing dates (with reference), invalid dates, and reversed dates", () => {
  const undated = {
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  // Explicit K-line date requires a verifiable strategy/analysis date
  const missingStatus = assessStrategyDecisionDate(undated, { latestKlineDate: "2026-12-28" });
  assert.equal(missingStatus.status, "missing_strategy_date");
  assert.equal(missingStatus.isConsistent, false);
  assert.equal(isStrategyDecisionExecutable(undated, { latestKlineDate: "2026-12-28" }), false);

  // Fallback to analysisAsOf when decision lacks as_of/signal_date
  assert.equal(isStrategyDecisionExecutable(undated, { latestKlineDate: "2026-12-28", analysisAsOf: "2026-12-28" }), true);
  assert.equal(isStrategyDecisionExecutable(undated, { latestKlineDate: "2026-12-28", analysisAsOf: "2026-12-24" }), false);

  // Decision with only signal_date
  assert.equal(isStrategyDecisionExecutable({ ...undated, signal_date: "2026-12-28" }, "2026-12-28"), true);
  assert.equal(isStrategyDecisionExecutable({ ...undated, signal_date: "2026-12-24" }, "2026-12-28"), false);

  // Malformed dates always fail closed
  assert.equal(isStrategyDecisionExecutable({ ...undated, as_of: "2026-02-30" }, "2026-12-28"), false);
  assert.equal(isStrategyDecisionExecutable({ ...undated, as_of: "2026-12-28" }, "bad-date"), false);
  assert.equal(isStrategyDecisionExecutable({ ...undated, as_of: "2026-12-24", signal_date: "2026-12-28" }), false);

  // Strategy date newer than loaded K-line fails closed
  const newerStrategy = assessStrategyDecisionDate({ ...undated, as_of: "2026-12-29" }, "2026-12-28");
  assert.equal(newerStrategy.status, "kline_older_than_strategy");
  assert.equal(newerStrategy.isConsistent, false);
  assert.equal(isStrategyDecisionExecutable({ ...undated, as_of: "2026-12-29" }, "2026-12-28"), false);
});

test("watchlist plan executability enforces both manifest K-line date and live row.as_of consistency", () => {
  const row = {
    stock_id: "2330",
    as_of: "2026-12-24",
    suggest_buy_range: [1000, 1020],
    strategy_validation: {
      as_of: "2026-12-24",
      signal_date: "2026-12-24",
      is_active_signal: true,
      decision: "wait_pullback",
      evidence_gate: { actionable: true },
    },
  };
  assert.equal(isWatchlistPlanExecutable(row, { latestKlineDate: "2026-12-24", payloadAsOf: "2026-12-24" }), true);

  // Static mode: manifest K-line updated to 12/28 while entry-signals row is still 12/24
  const staleStatus = assessWatchlistRowDate(row, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" });
  assert.equal(staleStatus.isHistorical, true);
  assert.equal(staleStatus.detail, "歷史訊號（策略日 2026-12-24，K 線已更新至 2026-12-28）");
  assert.equal(isWatchlistPlanExecutable(row, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" }), false);

  // Live API mode: row.as_of is 12/28 while cached strategy_validation.as_of is 12/24 (even 1-arg call)
  const liveMismatchRow = { ...row, as_of: "2026-12-28" };
  assert.equal(assessWatchlistRowDate(liveMismatchRow).isHistorical, true);
  assert.equal(isWatchlistPlanExecutable(liveMismatchRow), false);

  // Suspended stock row lagging market payloadAsOf
  assert.equal(isWatchlistPlanExecutable(row, { payloadAsOf: "2026-12-28" }), false);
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

