import assert from "node:assert/strict";
import test from "node:test";
import {
  buildStockEtfIntersection,
  canAutoFillRetirementReturn,
  calculateHoldingSimilarity,
  calculateRetirementProjection,
  defaultPerformanceSelectionIds,
  isSameEtfPair,
  performanceValue,
} from "./etfToolModel.js";

test("retirement return auto-fill requires at least three years of evidence", () => {
  assert.equal(canAutoFillRetirementReturn({ available_history_days: 900 }), false);
  assert.equal(canAutoFillRetirementReturn({ available_history_days: 1095 }), true);
  assert.equal(canAutoFillRetirementReturn({ history_years: 3 }), true);
  assert.equal(canAutoFillRetirementReturn({ auto_fill_return: false, history_years: null }), false);
  assert.equal(canAutoFillRetirementReturn({ auto_fill_return: false, history_years: 5 }), false);
  assert.equal(canAutoFillRetirementReturn({ suggestion_auto_fill: false, history_days: 2000 }), false);
  assert.equal(canAutoFillRetirementReturn({ suggestion_auto_fill: true }), true);
});

test("stock reverse lookup returns only ETFs holding every selected stock", () => {
  const rows = buildStockEtfIntersection([
    {
      stock_id: "2330",
      items: [
        { etf_id: "0050", etf_name: "元大台灣50", weight_pct: 57.2, as_of: "2026-08-18" },
        { etf_id: "0052", etf_name: "富邦科技", weight_pct: 64.1, as_of: "2026-08-17" },
      ],
    },
    {
      stock_id: "2454",
      items: [
        { etf_id: "0050", etf_name: "元大台灣50", weight_pct: 4.3, as_of: "2026-08-17" },
        { etf_id: "00881", etf_name: "國泰台灣科技龍頭", weight_pct: 7.8, as_of: "2026-08-18" },
      ],
    },
  ]);

  assert.deepEqual(rows.map((row) => row.etf_id), ["0050"]);
  assert.equal(rows[0].latest_as_of, "2026-08-18");
  assert.equal(rows[0].holdings[0].stock_id, "2330");
  assert.equal(rows[0].holdings[1].stock_id, "2454");
  assert.equal(rows[0].combined_weight_pct, 61.5);
});

test("stock reverse lookup keeps the single-stock holder list", () => {
  const rows = buildStockEtfIntersection([{
    stock_id: "2330",
    items: [
      { etf_id: "0052", weight_pct: 64, as_of: "2026-08-18" },
      { etf_id: "0050", weight_pct: 57, as_of: "2026-08-18" },
    ],
  }]);

  assert.deepEqual(rows.map((row) => row.etf_id), ["0052", "0050"]);
});

test("similarity pair matching rejects duplicate selectors and accepts reversed order", () => {
  const pair = { left_etf_id: "0056", right_etf_id: "00878" };
  assert.equal(isSameEtfPair(pair, "0056", "0056"), false);
  assert.equal(isSameEtfPair(pair, "0056", "00878"), true);
  assert.equal(isSameEtfPair(pair, "00878", "0056"), true);
  assert.equal(isSameEtfPair(pair, "0056", "00919"), false);
});

test("retirement projection preserves principal when return and contribution are zero", () => {
  const result = calculateRetirementProjection({ initialCapital: 100_000, years: 10, annualReturnPct: 0, annualFeePct: 0 });
  assert.equal(Math.round(result.projectedValue), 100_000);
  assert.equal(result.totalContribution, 100_000);
  assert.equal(result.yearly.length, 11);
});

test("retirement projection compounds monthly contributions", () => {
  const result = calculateRetirementProjection({ monthlyContribution: 10_000, years: 20, annualReturnPct: 6, annualFeePct: 0 });
  assert.equal(result.totalContribution, 2_400_000);
  assert.ok(result.projectedValue > result.totalContribution);
  assert.ok(result.monthlyWithdrawal > 0);
});

test("holding similarity normalizes disclosed weights and measures overlap", () => {
  const left = { items: [
    { stock_id: "2330", stock_name: "台積電", cur_weight_pct: 60 },
    { stock_id: "2454", stock_name: "聯發科", cur_weight_pct: 40 },
  ] };
  const right = { items: [
    { stock_id: "2330", stock_name: "台積電", cur_weight_pct: 30 },
    { stock_id: "2317", stock_name: "鴻海", cur_weight_pct: 70 },
  ] };
  const result = calculateHoldingSimilarity(left, right);
  assert.equal(result.available, true);
  assert.equal(result.commonHoldingCount, 1);
  assert.equal(Math.round(result.weightedOverlapPct), 30);
  assert.equal(Math.round(result.holdingJaccardPct), 33);
  assert.equal(result.topCommonHoldings[0].stock_id, "2330");
});

test("missing holdings remain unavailable instead of becoming zero similarity", () => {
  assert.equal(calculateHoldingSimilarity({ items: [] }, { items: [] }).available, false);
});

test("performance basis never substitutes price return for missing total return", () => {
  const item = { returns: { "1y": { price_pct: 12.3, total_return_pct: null } } };
  assert.equal(performanceValue(item, "1y", "price"), 12.3);
  assert.equal(performanceValue(item, "1y", "total_return"), null);
});

test("performance defaults prioritize ready comparable ETFs over new or unavailable funds", () => {
  const items = [
    { etf_id: "00981A", status: "limited", latest_close: 10, weekly_series: [["2026-07-17", 10, null]], returns: {} },
    { etf_id: "00982A", status: "unavailable", latest_close: null, weekly_series: [], returns: {} },
    { etf_id: "0050", status: "ready", latest_close: 70, weekly_series: [], returns: { "1y": { price_pct: 24, total_return_pct: null } } },
    { etf_id: "0056", status: "ready", latest_close: 50, weekly_series: [["2026-07-11", 49], ["2026-07-17", 50]], returns: {} },
    { etf_id: "00878", status: "ready", latest_close: 32, weekly_series: [], returns: { "1m": { price_pct: 0, total_return_pct: 1.2 } } },
  ];

  assert.deepEqual(defaultPerformanceSelectionIds(items), ["0050", "0056", "00878"]);
});

test("performance defaults use available limited-history ETFs only as fallbacks", () => {
  const items = [
    { etf_id: "00981A", status: "limited", latest_close: 10, weekly_series: [["2026-07-17", 10]], returns: {} },
    { etf_id: "0050", status: "ready", latest_close: 70, weekly_series: [], returns: { "1m": { price_pct: 3, total_return_pct: null } } },
    { etf_id: "00982A", status: "stale", latest_close: 9, weekly_series: [["2026-07-17", 9]], returns: {} },
    { etf_id: "00983A", status: "unavailable", latest_close: null, weekly_series: [], returns: {} },
  ];

  assert.deepEqual(defaultPerformanceSelectionIds(items), ["0050", "00981A"]);
});
