import assert from "node:assert/strict";
import test from "node:test";
import {
  assessStrategyDecisionDate,
  assessWatchlistRowDate,
  describeWatchlistBlock,
  detectStandardTrendlines,
  isScreenerStale,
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

function makeTradingDates(count, startIso = "2026-01-05") {
  const dates = [];
  const cursor = new Date(`${startIso}T00:00:00Z`);
  while (dates.length < count) {
    const day = cursor.getUTCDay();
    if (day !== 0 && day !== 6) {
      dates.push(cursor.toISOString().slice(0, 10));
    }
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  return dates;
}

function buildLinearWaveBars(keyframes, totalBars, { spread = 2.0, startIso = "2026-01-05" } = {}) {
  const dates = makeTradingDates(totalBars, startIso);
  const sortedKeys = keyframes.slice().sort((a, b) => a[0] - b[0]);
  const bars = [];
  for (let i = 0; i < totalBars; i++) {
    let mid = sortedKeys[0][1];
    if (i >= sortedKeys[sortedKeys.length - 1][0]) {
      mid = sortedKeys[sortedKeys.length - 1][1];
    } else {
      for (let k = 0; k < sortedKeys.length - 1; k++) {
        const [x0, y0] = sortedKeys[k];
        const [x1, y1] = sortedKeys[k + 1];
        if (i >= x0 && i <= x1) {
          const t = x1 === x0 ? 0 : (i - x0) / (x1 - x0);
          mid = y0 + (y1 - y0) * t;
          break;
        }
      }
    }
    const open = Number((mid - spread * 0.25).toFixed(2));
    const close = Number((mid + spread * 0.25).toFixed(2));
    const low = Number((mid - spread).toFixed(2));
    const high = Number((mid + spread).toFixed(2));
    bars.push({ date: dates[i], open, high, low, close, volume: 1000 });
  }
  return bars;
}

test("detectStandardTrendlines identifies a 3-touch confirmed uptrend support line and extends to latest bar", () => {
  // Rising lows along y = 100 + 0.5 * (i - 10) at i=10 (100), i=35 (112.5), i=60 (125)
  // with higher highs in between and after (122 -> 136 -> 150).
  const bars = buildLinearWaveBars([
    [0, 114],
    [10, 102],
    [22, 122],
    [35, 114.5],
    [48, 136],
    [60, 127],
    [74, 150],
  ], 75, { spread: 2.0 });

  const result = detectStandardTrendlines(bars, { tf: "D" });
  assert.ok(result.uptrend, "expected confirmed uptrend support line");
  assert.equal(result.downtrend, null, "pure uptrend must not fabricate a downtrend resistance line");
  assert.equal(result.lines.length, 1);
  assert.equal(result.uptrend.type, "uptrend");
  assert.equal(result.uptrend.confirmed, true);
  assert.ok(result.uptrend.touches >= 3);
  assert.equal(result.uptrend.traderVicConfirmed, true);
  assert.equal(result.uptrend.status, "intact");
  assert.equal(result.uptrend.statusLabel, "有效守穩");
  assert.ok(result.uptrend.slopePerBar > 0);
  // Must extend continuously through the latest bar
  assert.equal(result.uptrend.points[0].time, result.uptrend.anchorA.date);
  assert.equal(result.uptrend.points[result.uptrend.points.length - 1].time, bars[bars.length - 1].date);
  assert.ok(result.uptrend.currentValue > 130 && result.uptrend.currentValue < 135);
  assert.ok(result.uptrend.distancePct > 0);
});

test("detectStandardTrendlines flags an active pullback near support as testing", () => {
  // Rising lows along y = 100 + 0.5 * (i - 10): i=10 -> 100, i=35 -> 112.5, i=60 -> 125, i=74 -> 132.
  const bars = buildLinearWaveBars([
    [0, 114],
    [10, 102],
    [22, 122],
    [35, 114.5],
    [48, 136],
    [60, 127],
    [68, 146],
    [74, 134.2], // low = 132.2, right on projected support ~132
  ], 75, { spread: 2.0 });

  const result = detectStandardTrendlines(bars, { tf: "D" });
  assert.ok(result.uptrend);
  assert.equal(result.uptrend.status, "testing");
  assert.equal(result.uptrend.statusLabel, "貼近測試");
});

test("detectStandardTrendlines identifies a 3-touch confirmed downtrend resistance line and forbids rising support", () => {
  // Falling highs along y = 200 - 0.8 * (i - 10): i=10 (200), i=35 (180), i=60 (160)
  // with lower lows (168 -> 148 -> 128).
  const bars = buildLinearWaveBars([
    [0, 184],
    [10, 198],
    [22, 168],
    [35, 178],
    [48, 148],
    [60, 158],
    [74, 132],
  ], 75, { spread: 2.0 });

  const result = detectStandardTrendlines(bars, { tf: "D" });
  assert.ok(result.downtrend, "expected confirmed downtrend resistance line");
  assert.equal(result.uptrend, null, "pure downtrend must not draw a bogus uptrend support line");
  assert.equal(result.downtrend.confirmed, true);
  assert.ok(result.downtrend.touches >= 3);
  assert.equal(result.downtrend.traderVicConfirmed, true);
  assert.equal(result.downtrend.status, "intact");
  assert.equal(result.downtrend.statusLabel, "有效承壓");
  assert.ok(result.downtrend.slopePerBar < 0);
  assert.equal(result.downtrend.points[result.downtrend.points.length - 1].time, bars[bars.length - 1].date);
});

test("detectStandardTrendlines rejects lines that slice through intervening candle closes", () => {
  // Two rising swing lows at i=10 (100) and i=50 (120), but price crashes to 92 at i=30 right through the line.
  const bars = buildLinearWaveBars([
    [0, 118],
    [10, 102],
    [20, 118],
    [30, 94],  // slices far below the line connecting (10, 100) -> (50, 120)
    [40, 132],
    [50, 122],
    [65, 140],
  ], 66, { spread: 2.0 });

  const result = detectStandardTrendlines(bars, { tf: "D" });
  if (result.uptrend) {
    assert.notEqual(
      result.uptrend.anchorA.date,
      bars[10].date,
      "line starting at i=10 slices through i=30 close and must be rejected",
    );
  }
});

test("detectStandardTrendlines detects recent decisive breakout and rejects stale or whipsawed breaks", () => {
  // Confirmed downtrend highs at i=10 (200), i=30 (184), i=50 (168), slope=-0.8/bar -> i=64 line=156.8
  // Decisive breakout on i=62..64 (2 bars ago).
  const freshBreakBars = buildLinearWaveBars([
    [0, 184],
    [10, 198],
    [20, 170],
    [30, 182],
    [40, 152],
    [50, 166],
    [57, 144],
    [62, 166],
    [64, 172],
  ], 65, { spread: 2.0 });

  const fresh = detectStandardTrendlines(freshBreakBars, { tf: "D" });
  assert.ok(fresh.downtrend, "recent decisive breakout should remain visible as broken_up");
  assert.equal(fresh.downtrend.status, "broken_up");
  assert.ok(fresh.downtrend.breakAgeBars != null && fresh.downtrend.breakAgeBars <= 10);
  assert.ok(fresh.downtrend.breakDate);
  assert.ok(fresh.downtrend.distancePct > 0);

  // Failed breakout / whipsaw: broke above on i=60..61, then dumped back below the line at i=64.
  const whipsawBars = buildLinearWaveBars([
    [0, 184],
    [10, 198],
    [20, 170],
    [30, 182],
    [40, 152],
    [50, 166],
    [56, 146],
    [60, 168],
    [64, 142], // back below projected resistance (~156.8)
  ], 65, { spread: 2.0 });
  const whipsaw = detectStandardTrendlines(whipsawBars, { tf: "D" });
  assert.notEqual(
    whipsaw.downtrend?.status,
    "broken_up",
    "whipsawed failed breakout must not be labeled broken_up when close fell back below the line",
  );

  // Stale break: broke above > 15 bars ago (beyond maxBreakAge=10) -> should be dropped.
  const staleBreakBars = buildLinearWaveBars([
    [0, 184],
    [10, 198],
    [20, 170],
    [30, 182],
    [40, 152],
    [50, 166],
    [56, 176],
    [76, 182],
  ], 77, { spread: 2.0 });
  const stale = detectStandardTrendlines(staleBreakBars, { tf: "D" });
  assert.equal(stale.downtrend, null, "breakout older than maxBreakAge must be dropped");
});

test("detectStandardTrendlines enforces Trader Vic anti-crash law and avoids fake left-edge window pivots", () => {
  // Inverted-V bubble & crash: 100 (i=10) -> 200 (i=40) -> crashes to 108 (i=80) -> weak bounce to 118 (i=90).
  // Retracement = (200 - 108) / (200 - 100) = 92% > 78.6% with no new high after i=80.
  const crashBars = buildLinearWaveBars([
    [0, 120],
    [10, 102],
    [40, 198],
    [80, 110],
    [90, 118],
  ], 91, { spread: 2.0 });
  const crashRes = detectStandardTrendlines(crashBars, { tf: "D" });
  assert.equal(crashRes.uptrend, null, "inverted-V crash retracing >78.6% without new high must not form an uptrend line");

  // Full 260-bar history where bar 80 (start of last-180 lookback) is merely mid-rally (NOT a swing low).
  // Price rose smoothly from 60 at i=60 through 100 at i=80 to 180 at i=130, then pulled back to 112 at i=240.
  const longHistory = buildLinearWaveBars([
    [0, 90],
    [60, 62],
    [80, 100],  // exact offsetInFull for lookback=180 — mid-rally, NOT a real swing low!
    [130, 180],
    [240, 114],
    [259, 124],
  ], 260, { spread: 2.0 });
  const longRes = detectStandardTrendlines(longHistory, { tf: "D" });
  if (longRes.uptrend) {
    assert.notEqual(
      longRes.uptrend.anchorA.date,
      longHistory[80].date,
      "mid-rally bar at the 180-bar lookback cutoff must never be treated as a real swing pivot",
    );
  }
});

test("detectStandardTrendlines detects both rising support and falling resistance in a symmetrical triangle", () => {
  // Converging highs: i=10 (160), i=34 (150), i=58 (140)
  // Converging lows:  i=22 (100), i=46 (112), i=70 (124)
  const triBars = buildLinearWaveBars([
    [0, 130],
    [10, 158],
    [22, 102],
    [34, 148],
    [46, 114],
    [58, 138],
    [70, 126],
    [76, 131],
  ], 77, { spread: 2.0 });

  const res = detectStandardTrendlines(triBars, { tf: "D" });
  assert.ok(res.uptrend, "expected rising support of symmetrical triangle");
  assert.ok(res.downtrend, "expected falling resistance of symmetrical triangle");
  assert.equal(res.lines.length, 2);
  assert.ok(res.uptrend.slopePerBar > 0);
  assert.ok(res.downtrend.slopePerBar < 0);
  assert.ok(res.downtrend.currentValue > res.uptrend.currentValue);
});

test("detectStandardTrendlines stays empty on flat sideways chop and handles W/M timeframes and short inputs", () => {
  const flatBars = makeTradingDates(80).map((date, i) => {
    const mid = 100 + Math.sin(i * 0.5) * 0.4;
    return { date, open: mid - 0.2, high: mid + 0.5, low: mid - 0.5, close: mid + 0.2, volume: 500 };
  });
  const flatRes = detectStandardTrendlines(flatBars, { tf: "D" });
  assert.deepEqual(flatRes.lines, []);

  assert.deepEqual(detectStandardTrendlines([], { tf: "D" }).lines, []);
  assert.deepEqual(detectStandardTrendlines(flatBars.slice(0, 10), { tf: "D" }).lines, []);

  // Weekly 3-touch uptrend on shorter 40-week series
  const weeklyBars = buildLinearWaveBars([
    [0, 116],
    [5, 102],
    [12, 128],
    [19, 116],
    [26, 145],
    [33, 130],
    [39, 156],
  ], 40, { spread: 2.0 });
  const wRes = detectStandardTrendlines(weeklyBars, { tf: "W" });
  assert.ok(wRes.uptrend, "expected valid weekly uptrend support line");
  assert.equal(wRes.meta.tf, "W");

  // Monthly 3-touch downtrend on 30-month series
  const monthlyBars = buildLinearWaveBars([
    [0, 180],
    [4, 200],
    [10, 160],
    [15, 178],
    [21, 136],
    [25, 158],
    [29, 128],
  ], 30, { spread: 2.0 });
  const mRes = detectStandardTrendlines(monthlyBars, { tf: "M" });
  assert.ok(mRes.downtrend, "expected valid monthly downtrend resistance line");
  assert.equal(mRes.meta.tf, "M");
});

test("detectStandardTrendlines classifies breakout and testing volume ratios and protects partial W/M bars", () => {
  // Breakout on last bars with 2.0x expanded volume -> 帶量突破
  const highVolBreak = buildLinearWaveBars([
    [0, 184],
    [10, 198],
    [20, 170],
    [30, 182],
    [40, 152],
    [50, 166],
    [57, 144],
    [62, 166],
    [64, 172],
  ], 65, { spread: 2.0 });
  for (let i = 60; i < highVolBreak.length; i++) highVolBreak[i].volume = 2000;
  const hvRes = detectStandardTrendlines(highVolBreak, { tf: "D" });
  assert.ok(hvRes.downtrend);
  assert.equal(hvRes.downtrend.status, "broken_up");
  assert.equal(hvRes.downtrend.volumeConfirmed, true);
  assert.equal(hvRes.downtrend.volumeTag, "帶量");
  assert.ok(hvRes.downtrend.breakVolumeRatio >= 1.5);
  assert.match(hvRes.downtrend.statusLabel, /帶量突破 \(\d+\.\dx\)/);

  // Weak-volume breakout (0.6x) -> 縮量突破
  const lowVolBreak = highVolBreak.map((b, idx) => ({ ...b, volume: idx >= 60 ? 600 : 1000 }));
  const lvRes = detectStandardTrendlines(lowVolBreak, { tf: "D" });
  assert.ok(lvRes.downtrend);
  assert.equal(lvRes.downtrend.status, "broken_up");
  assert.equal(lvRes.downtrend.volumeConfirmed, false);
  assert.equal(lvRes.downtrend.volumeTag, "縮量");
  assert.match(lvRes.downtrend.statusLabel, /縮量突破 \(\d+\.\dx\)/);

  // Zero-volume global index -> no fabricated ratio or NaN label
  const noVolBreak = highVolBreak.map((b) => ({ ...b, volume: 0 }));
  const nvRes = detectStandardTrendlines(noVolBreak, { tf: "D" });
  assert.ok(nvRes.downtrend);
  assert.equal(nvRes.downtrend.breakVolumeRatio, null);
  assert.equal(nvRes.downtrend.volumeTag, null);
  assert.doesNotMatch(nvRes.downtrend.statusLabel, /x\)|NaN/);

  // Daily testing bar with shrinking volume (0.6x) -> 縮量測試
  const testBars = buildLinearWaveBars([
    [0, 114],
    [10, 102],
    [22, 122],
    [35, 114.5],
    [48, 136],
    [60, 127],
    [68, 146],
    [74, 134.2],
  ], 75, { spread: 2.0 });
  testBars[74].volume = 600;
  const shrinkTest = detectStandardTrendlines(testBars, { tf: "D" });
  assert.ok(shrinkTest.uptrend);
  assert.equal(shrinkTest.uptrend.status, "testing");
  assert.equal(shrinkTest.uptrend.volumeTag, "縮量");
  assert.match(shrinkTest.uptrend.statusLabel, /縮量測試 \(0\.6x\)/);

  // Weekly latest testing bar with low volume (incomplete week) must NOT warn 縮量測試
  const weeklyTest = buildLinearWaveBars([
    [0, 116],
    [5, 102],
    [12, 128],
    [19, 116],
    [26, 145],
    [33, 130],
    [37, 152],
    [39, 138], // low = 136, right on projected support (~136)
  ], 40, { spread: 2.0 });
  weeklyTest[39].volume = 350;
  const wTestRes = detectStandardTrendlines(weeklyTest, { tf: "W" });
  assert.ok(wTestRes.uptrend);
  assert.equal(wTestRes.uptrend.status, "testing");
  assert.equal(wTestRes.uptrend.statusLabel, "貼近測試");
});

test("detectStandardTrendlines rejects far-drifted linear lines and tags >15% daily lines as far reference", () => {
  // Multi-year parabolic run on Monthly: lows 100 -> 110 -> projected ~125 while close rockets to 260 (+108% above line)
  const parabolicMonthly = buildLinearWaveBars([
    [0, 112],
    [4, 102],
    [10, 135],
    [15, 112],
    [20, 170],
    [25, 220],
    [29, 260],
  ], 30, { spread: 2.0 });
  const mFar = detectStandardTrendlines(parabolicMonthly, { tf: "M" });
  assert.equal(mFar.uptrend, null, "line >45% below current close on monthly must be filtered out");

  // Valid daily uptrend ~18% below current close (within 25% cap, above 15% farThresholdPct) -> 遠距參考
  const farDaily = buildLinearWaveBars([
    [0, 114],
    [10, 102],
    [22, 122],
    [35, 114.5],
    [48, 136],
    [60, 127],
    [74, 156], // projected support ~132 -> +18.2% away
  ], 75, { spread: 2.0 });
  const dFar = detectStandardTrendlines(farDaily, { tf: "D" });
  assert.ok(dFar.uptrend);
  assert.equal(dFar.uptrend.actionability, "far");
  assert.equal(dFar.uptrend.proximityTag, "遠距參考");
});

test("detectStandardTrendlines detects MA20/MA60 and horizontal S/R confluences near projected trendline value", () => {
  const bars = buildLinearWaveBars([
    [0, 114],
    [10, 102],
    [22, 122],
    [35, 114.5],
    [48, 136],
    [60, 127],
    [68, 146],
    [74, 134.2], // projected uptrend support ~132.0
  ], 75, { spread: 2.0 });

  const withConfluence = detectStandardTrendlines(bars, {
    tf: "D",
    srLevels: {
      supports: [132.3, 95.0], // 132.3 is within 0.23% of 132.0; 95.0 is far away
      resistances: [160.0],
    },
  });
  assert.ok(withConfluence.uptrend);
  assert.ok(
    withConfluence.uptrend.confluences.some((c) => c.key === "sr_support" && c.label === "水平支撐"),
    "expected horizontal support confluence near projected support line",
  );
  assert.ok(
    !withConfluence.uptrend.confluences.some((c) => c.key === "sr_resistance"),
    "distant resistance level must not appear as confluence",
  );
  assert.ok(withConfluence.uptrend.confluenceSummary.includes("水平支撐"));
  assert.ok(withConfluence.uptrend.confluences.length <= 2);
});

test("isScreenerStale detects K-line manifest ahead of screener as_of and fails safe on missing dates", () => {
  const stale = isScreenerStale("2026-12-24", {
    as_of: "2026-12-24",
    incremental_updates: { kline: { as_of: "2026-12-28" } },
  });
  assert.equal(stale.isStale, true);
  assert.equal(stale.manifestKlineDate, "2026-12-28");
  assert.match(stale.label, /2026-12-28/);

  assert.equal(isScreenerStale("2026-12-28", { as_of: "2026-12-28" }).isStale, false);
  assert.equal(isScreenerStale("2026-12-28", null).isStale, false);
  assert.equal(isScreenerStale("bad-date", { as_of: "2026-12-28" }).isStale, false);
});

test("describeWatchlistBlock distinguishes every block reason and isWatchlistPlanExecutable blocks exit_alert", () => {
  const ctx = { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-28" };
  const baseRow = {
    stock_id: "2330",
    as_of: "2026-12-28",
    suggest_buy_range: [1000, 1020],
    setup_score: 80,
    valuation_tier: "合理",
    strategy_validation: {
      as_of: "2026-12-28",
      signal_date: "2026-12-28",
      is_active_signal: true,
      decision: "wait_pullback",
      evidence_gate: { actionable: true },
    },
  };
  assert.equal(isWatchlistPlanExecutable(baseRow, ctx), true);

  // Triggered exit_alert vetoes execution even if range & actionable are present
  const exitRow = {
    ...baseRow,
    strategy_validation: { ...baseRow.strategy_validation, exit_alert: { triggered: true } },
  };
  assert.equal(isWatchlistPlanExecutable(exitRow, ctx), false);
  const exitBlock = describeWatchlistBlock(exitRow, ctx);
  assert.equal(exitBlock.code, "exit_alert");
  assert.equal(exitBlock.badgeTone, "neg");
  assert.equal(exitBlock.shortReason, "主力投信同賣");

  // wait_chip_confirmation
  const chipBlock = describeWatchlistBlock({
    ...baseRow,
    strategy_validation: {
      ...baseRow.strategy_validation,
      decision: "wait_chip_confirmation",
      chip_confirmation: { pass_count: 1, required_count: 3 },
    },
  }, ctx);
  assert.equal(chipBlock.code, "wait_chip_confirmation");
  assert.equal(chipBlock.shortReason, "待籌碼確認（1/3）");

  // wait_entry_open
  const openBlock = describeWatchlistBlock({
    ...baseRow,
    strategy_validation: { ...baseRow.strategy_validation, decision: "wait_entry_open" },
  }, ctx);
  assert.equal(openBlock.code, "wait_entry_open");
  assert.equal(openBlock.shortReason, "待隔日開盤");

  // wait_integrated_confirmation (valuation expensive vs low score)
  const valBlock = describeWatchlistBlock({
    ...baseRow,
    valuation_tier: "昂貴",
    action: "等待綜合條件確認",
    strategy_validation: { ...baseRow.strategy_validation, final_decision: "wait_integrated_confirmation" },
  }, ctx);
  assert.equal(valBlock.code, "wait_integrated_confirmation");
  assert.equal(valBlock.shortReason, "估值偏貴");

  const scoreBlock = describeWatchlistBlock({
    ...baseRow,
    setup_score: 55,
    action: "等待綜合條件確認",
    strategy_validation: { ...baseRow.strategy_validation, final_decision: "wait_integrated_confirmation" },
  }, ctx);
  assert.equal(scoreBlock.code, "wait_integrated_confirmation");
  assert.equal(scoreBlock.shortReason, "建倉分偏低");

  // avoid_or_reduce
  const avoidBlock = describeWatchlistBlock({
    ...baseRow,
    strategy_validation: { ...baseRow.strategy_validation, decision: "avoid_or_reduce" },
  }, ctx);
  assert.equal(avoidBlock.code, "avoid_or_reduce");
  assert.equal(avoidBlock.badgeTone, "neg");
  assert.equal(avoidBlock.shortReason, "出貨警示");

  // inactive wait_for_signal
  const inactiveBlock = describeWatchlistBlock({
    ...baseRow,
    strategy_validation: { ...baseRow.strategy_validation, is_active_signal: false, decision: "wait_for_signal" },
  }, ctx);
  assert.equal(inactiveBlock.code, "wait_for_signal");
  assert.equal(inactiveBlock.shortReason, "今日未觸發");

  // isStrategyDecisionExecutable also blocks exit_alert.triggered === true in 3-way lockstep
  const executableDecision = {
    as_of: "2026-12-28",
    signal_date: "2026-12-28",
    is_active_signal: true,
    decision: "buy_on_confirmation",
    evidence_gate: { actionable: true },
    entry: { range: [100, 105] },
  };
  assert.equal(isStrategyDecisionExecutable(executableDecision, "2026-12-28"), true);
  assert.equal(
    isStrategyDecisionExecutable({ ...executableDecision, exit_alert: { triggered: true } }, "2026-12-28"),
    false,
  );
  assert.equal(
    isStrategyDecisionExecutable({ ...executableDecision, exit_alert: { triggered: false } }, "2026-12-28"),
    true,
  );
});



