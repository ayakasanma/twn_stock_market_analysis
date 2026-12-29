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

