import test from "node:test";
import assert from "node:assert/strict";
import {
  computeIntradayRangePosition,
  estimateIntradayVolume,
  evaluateStrategyPriceStatus,
  formatBillionTwd,
  formatLots,
  formatPrice,
  formatRankNumber,
  formatSignedNumber,
  formatSignedPct,
  formatTaipeiClock,
  formatTaipeiTime,
  normalizeIntradayStockId,
  shiftIsoDate,
  snapshotState,
  stockMarket,
  stockSymbolKey,
  taipeiDate,
  taipeiMarketPhase,
  twToneClass,
} from "./intradayBoard.js";

test("stock market is resolved from the official site index, never guessed from a code", () => {
  const items = [{ stock_id: "2330", market: "twse" }, { stock_id: "8358", market: "tpex" }];
  assert.equal(stockMarket(items, "2330"), "twse");
  assert.equal(stockMarket(items, "8358"), "tpex");
  assert.equal(stockMarket(items, "9999"), "");
  assert.equal(stockMarket(items, "8358<script>"), "");
});

test("stockSymbolKey supports indices, TWSE/TPEx stocks, suffix ETFs, and explicit fallbacks", () => {
  const items = [
    { stock_id: "2330", market: "twse" },
    { stock_id: "8358", market: "tpex" },
    { stock_id: "00981A", market: "twse" },
  ];
  assert.equal(stockSymbolKey(items, "t00"), "tse_t00");
  assert.equal(stockSymbolKey(items, "o00"), "otc_o00");
  assert.equal(stockSymbolKey(items, "2330"), "tse_2330");
  assert.equal(stockSymbolKey(items, "8358"), "otc_8358");
  assert.equal(stockSymbolKey(items, "00981a"), "tse_00981A");
  assert.equal(stockSymbolKey(items, "0050"), "");
  assert.equal(stockSymbolKey(items, "0050", "twse"), "tse_0050");
  assert.equal(normalizeIntradayStockId("00981a"), "00981A");
  assert.equal(normalizeIntradayStockId("bad;drop"), "");
});

test("snapshot dates and market phases use Taipei time accurately", () => {
  const inSession = new Date("2026-09-23T02:15:00Z"); // Wed 10:15 TPE
  assert.equal(taipeiDate(inSession), "2026-09-23");
  assert.equal(formatTaipeiClock(inSession), "10:15:00");
  assert.equal(snapshotState("2026-09-23", inSession), "session");
  assert.equal(snapshotState("2026-09-22", inSession), "historical");
  assert.equal(snapshotState("2026-09-23", new Date("2026-09-23T07:00:00Z")), "today");
  assert.equal(snapshotState("bad", inSession), "unavailable");

  assert.equal(taipeiMarketPhase(new Date("2026-09-23T00:45:00Z")).code, "preopen"); // 08:45
  assert.equal(taipeiMarketPhase(inSession).code, "open");
  assert.equal(taipeiMarketPhase(inSession).shouldAutoPoll, true);
  assert.equal(taipeiMarketPhase(new Date("2026-09-23T05:27:00Z")).code, "closing_auction"); // 13:27
  assert.equal(taipeiMarketPhase(new Date("2026-09-23T06:00:00Z")).code, "after_hours"); // 14:00
  assert.equal(taipeiMarketPhase(new Date("2026-09-23T07:00:00Z")).code, "closed"); // 15:00
  assert.equal(taipeiMarketPhase(new Date("2026-09-26T02:15:00Z")).code, "weekend"); // Sat 10:15
  assert.equal(taipeiMarketPhase(new Date("2026-09-26T02:15:00Z")).shouldAutoPoll, false);
});

test("estimateIntradayVolume applies U-curve only during active today session", () => {
  const open1000 = new Date("2026-09-23T02:00:00Z"); // 10:00 TPE = 60 min -> 35%
  const est = estimateIntradayVolume(3500, open1000, "2026-09-23");
  assert.equal(est.isEstimated, true);
  assert.equal(est.progressPct, 35);
  assert.equal(est.estimatedLots, 10000);

  // Old trade date must not extrapolate
  const stale = estimateIntradayVolume(3500, open1000, "2026-09-22");
  assert.equal(stale.isEstimated, false);
  assert.equal(stale.estimatedLots, 3500);

  // After market close
  const closed = estimateIntradayVolume(12000, new Date("2026-09-23T07:00:00Z"), "2026-09-23");
  assert.equal(closed.isEstimated, false);
  assert.equal(closed.estimatedLots, 12000);
});

test("computeIntradayRangePosition bounds percentage cleanly", () => {
  assert.equal(computeIntradayRangePosition(105, 100, 110), 50);
  assert.equal(computeIntradayRangePosition(110, 100, 110), 100);
  assert.equal(computeIntradayRangePosition(100, 100, 110), 0);
  assert.equal(computeIntradayRangePosition(100, 100, 100), 50);
  assert.equal(computeIntradayRangePosition(null, 100, 110), null);
});

test("evaluateStrategyPriceStatus strictly enforces evidence_gate.actionable === true", () => {
  const nonExecutable = {
    entry_plan: { buy_range: [100, 105], risk_stop: 94 },
    strategy_validation: {
      is_active_signal: true,
      final_decision: "buy_on_confirmation",
      evidence_gate: { actionable: false },
    },
  };
  const blocked = evaluateStrategyPriceStatus(102, nonExecutable);
  assert.equal(blocked.state, "not_executable");
  assert.equal(blocked.buyRange, null);

  const actionable = {
    entry_plan: { buy_range: [100, 105], risk_stop: 94 },
    exit_plan: { targets: [115, 125] },
    strategy_validation: {
      is_active_signal: true,
      final_decision: "buy_on_confirmation",
      evidence_gate: { actionable: true },
    },
  };
  assert.equal(evaluateStrategyPriceStatus(102, actionable).state, "in_buy_zone");
  assert.equal(evaluateStrategyPriceStatus(93, actionable).state, "below_stop");
  assert.equal(evaluateStrategyPriceStatus(112, actionable).state, "chasing");
  assert.equal(evaluateStrategyPriceStatus(106.5, actionable).state, "near_buy_zone");
  assert.equal(evaluateStrategyPriceStatus(97, actionable).state, "below_buy_zone");

  const exitTriggered = {
    strategy_validation: {
      exit_alert: { triggered: true, reason: "跌破關鍵支撐" },
    },
  };
  assert.equal(evaluateStrategyPriceStatus(90, exitTriggered).state, "exit_alert");
});

test("evaluateStrategyPriceStatus suppresses stale buy-zone overlays and marks historical signals when K-line is newer", () => {
  const datedSignal = {
    as_of: "2026-12-24",
    entry_plan: { buy_range: [100, 105], risk_stop: 94 },
    exit_plan: { targets: [115, 125] },
    strategy_validation: {
      as_of: "2026-12-24",
      signal_date: "2026-12-24",
      is_active_signal: true,
      final_decision: "buy_on_confirmation",
      evidence_gate: { actionable: true },
    },
  };

  // Fresh T-1 post-close strategy matches latest closed K-line date -> executable during today's session
  const fresh = evaluateStrategyPriceStatus(102, datedSignal, {
    latestKlineDate: "2026-12-24",
    payloadAsOf: "2026-12-24",
  });
  assert.equal(fresh.state, "in_buy_zone");
  assert.equal(fresh.isHistorical, false);
  assert.equal(fresh.strategyDate, "2026-12-24");
  assert.deepEqual(fresh.buyRange, [100, 105]);

  // After market-close K-line patch (12/28 > 12/24), buyRange/riskStop/targets MUST be suppressed
  const stale = evaluateStrategyPriceStatus(102, datedSignal, {
    latestKlineDate: "2026-12-28",
    payloadAsOf: "2026-12-24",
  });
  assert.equal(stale.state, "historical");
  assert.equal(stale.label, "歷史訊號");
  assert.equal(stale.tone, "warn");
  assert.equal(stale.isHistorical, true);
  assert.equal(stale.strategyDate, "2026-12-24");
  assert.equal(stale.latestKlineDate, "2026-12-28");
  assert.match(stale.detail, /歷史訊號（策略日 2026-12-24，K 線已更新至 2026-12-28）/);
  assert.equal(stale.buyRange, null);
  assert.equal(stale.riskStop, null);
  assert.deepEqual(stale.targets, []);

  // Stale exit alert is labeled historical without exposing stale stop level
  const staleExit = evaluateStrategyPriceStatus(90, {
    ...datedSignal,
    strategy_validation: {
      ...datedSignal.strategy_validation,
      exit_alert: { triggered: true, reason: "跌破關鍵支撐" },
    },
  }, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" });
  assert.equal(staleExit.state, "historical");
  assert.match(staleExit.label, /歷史訊號/);
  assert.equal(staleExit.buyRange, null);
  assert.equal(staleExit.riskStop, null);

  // Inactive strategy on an older date says pending update rather than claiming an active historical signal
  const staleInactive = evaluateStrategyPriceStatus(102, {
    ...datedSignal,
    strategy_validation: {
      ...datedSignal.strategy_validation,
      is_active_signal: false,
      final_decision: "wait_for_signal",
    },
  }, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-24" });
  assert.equal(staleInactive.state, "not_executable");
  assert.equal(staleInactive.label, "策略待更新");
  assert.equal(staleInactive.isHistorical, true);
  assert.equal(staleInactive.buyRange, null);

  // Live API mismatch where row.as_of is newer than strategy_validation.as_of
  const liveStale = evaluateStrategyPriceStatus(102, { ...datedSignal, as_of: "2026-12-28" });
  assert.equal(liveStale.state, "historical");
  assert.equal(liveStale.buyRange, null);

  // Missing strategy date when latestKlineDate is known fails closed
  const undated = evaluateStrategyPriceStatus(102, {
    entry_plan: { buy_range: [100, 105], risk_stop: 94 },
    strategy_validation: {
      is_active_signal: true,
      final_decision: "buy_on_confirmation",
      evidence_gate: { actionable: true },
    },
  }, { latestKlineDate: "2026-12-28" });
  assert.equal(undated.state, "not_executable");
  assert.equal(undated.buyRange, null);

  // Signal with no strategy_validation stays plain not_executable
  const noValidation = evaluateStrategyPriceStatus(102, { stock_id: "2330", as_of: "2026-12-24" }, { latestKlineDate: "2026-12-28" });
  assert.equal(noValidation.state, "not_executable");
  assert.equal(noValidation.isHistorical, false);
  assert.equal(noValidation.buyRange, null);

  // Fresh wait_chip_confirmation with signal_age_bars=2 and valid_bars=0 on matching as_of stays not_executable (not historical)
  const freshBlockedMultiBar = evaluateStrategyPriceStatus(102, {
    as_of: "2026-12-28",
    entry_plan: { buy_range: [], risk_stop: null },
    strategy_validation: {
      as_of: "2026-12-28",
      signal_date: "2026-12-24",
      signal_age_bars: 2,
      is_active_signal: true,
      decision: "wait_chip_confirmation",
      final_decision: "wait_chip_confirmation",
      evidence_gate: { actionable: true },
      entry: { range: [], valid_bars: 0 },
    },
  }, { latestKlineDate: "2026-12-28", payloadAsOf: "2026-12-28" });
  assert.equal(freshBlockedMultiBar.state, "not_executable");
  assert.equal(freshBlockedMultiBar.isHistorical, false);
  assert.equal(freshBlockedMultiBar.buyRange, null);
});

test("formatters reject missing and invalid values", () => {
  assert.equal(formatRankNumber(null), "—");
  assert.equal(formatRankNumber("not-a-number"), "—");
  assert.match(formatRankNumber(1234.5), /1,234/);
  assert.equal(formatTaipeiTime("bad"), "—");
  assert.equal(formatTaipeiTime(null), "—");
  assert.match(formatTaipeiTime("2026-09-23T06:02:15Z"), /14:02/);
  assert.equal(formatPrice(1020), "1,020.00");
  assert.equal(formatSignedNumber(12.5), "+12.50");
  assert.equal(formatSignedNumber(-3.2), "-3.20");
  assert.equal(formatSignedPct(2.5), "+2.50%");
  assert.equal(formatLots(12345), "12,345 張");
  assert.equal(formatBillionTwd(5867.1), "5,867.1 億");
  assert.equal(twToneClass(1), "tw-up");
  assert.equal(twToneClass(-1), "tw-down");
  assert.equal(twToneClass(0), "tw-flat");
});

test("shiftIsoDate rejects non-finite deltaDays and impossible calendar dates without throwing", () => {
  assert.equal(shiftIsoDate("2026-04-15", NaN), "");
  assert.equal(shiftIsoDate("2026-04-15", Infinity), "");
  assert.equal(shiftIsoDate("2026-04-15", -Infinity), "");
  assert.equal(shiftIsoDate("2026-04-15", 1e20), "");
  assert.equal(shiftIsoDate("2026-04-15", true), "");
  assert.equal(shiftIsoDate("2026-02-30", 1), "");
  assert.equal(shiftIsoDate("2025-02-29", 1), "");
  assert.equal(shiftIsoDate("2026-04-31", 0), "");
  // Positive controls
  assert.equal(shiftIsoDate("2026-04-15", 1), "2026-04-16");
  assert.equal(shiftIsoDate("2026-04-15", -5), "2026-04-10");
  assert.equal(shiftIsoDate("2024-02-29", 1), "2024-03-01");
});

