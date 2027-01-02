import assert from "node:assert/strict";
import test from "node:test";
import {
  STOCK_TREND_WINDOWS,
  alignSimilarityPair,
  buildPerformanceSeries,
  buildStockEtfExitRows,
  buildStockEtfFlowRows,
  buildStockEtfIntersection,
  buildStockTrendSeries,
  calculateHoldingSimilarity,
  calculateRetirementProjection,
  calculateRetirementSensitivity,
  canAutoFillRetirementReturn,
  classifyDividendStatus,
  computeCalmarRatio,
  computeReturnVolRatio,
  daysUntilExDate,
  defaultPerformanceSelectionIds,
  diagnoseSimilarityPair,
  divergingBarLayout,
  dividendCountdownStatus,
  filterAndSortDividends,
  formatDistributionFrequency,
  formatExactSharesTooltip,
  formatLots,
  formatMetricPercent,
  formatMoney,
  getStockTrendWindowSummary,
  isSameEtfPair,
  isToolkitPairReady,
  isToolkitPairSameDate,
  performanceValue,
  resolveNormalizedHoldingWeight,
  resolvePerformancePreset,
  resolveStockTrendWindow,
  retirementBarSegments,
  similarityPairRank,
  summarizeStockTrendBadge,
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

test("stock reverse lookup exposes latest holdings and ETF entry/exit records", () => {
  const rows = buildStockEtfFlowRows({
    stock_id: "8358",
    items: [
      { etf_id: "00410A", etf_name: "主動永豐科技趨勢", shares: 100_000, change_shares: 0, weight_pct: 2.94, as_of: "2026-08-28" },
      { etf_id: "00403A", etf_name: "主動統一升級50", shares: 600_000, change_shares: -200_000, weight_pct: 0.19, as_of: "2026-08-28" },
      { etf_id: "00987A", etf_name: "主動台新優勢成長", shares: 134_000, change_shares: 20_000, weight_pct: 2.76, as_of: "2026-08-28" },
    ],
  });

  assert.deepEqual(rows.map((row) => row.etf_id), ["00403A", "00987A", "00410A"]);
  assert.equal(rows[0].shares, 600_000);
  assert.equal(rows[0].change_shares, -200_000);
  assert.equal(rows[1].change_shares, 20_000);
});

test("multi-stock ETF intersection preserves shares and latest changes", () => {
  const rows = buildStockEtfIntersection([{
    stock_id: "8358",
    items: [{ etf_id: "00403A", shares: 600_000, change_shares: -200_000, weight_pct: 0.19, as_of: "2026-08-28" }],
  }]);

  assert.equal(rows[0].holdings[0].shares, 600_000);
  assert.equal(rows[0].holdings[0].change_shares, -200_000);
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

test("missing holdings, low weight coverage, and mismatched dates remain unavailable", () => {
  assert.equal(calculateHoldingSimilarity({ items: [] }, { items: [] }).available, false);
  const lowCoverage = { as_of: "2026-08-28", items: [{ stock_id: "2330", cur_weight_pct: 35 }] };
  const fullCoverage = { as_of: "2026-08-28", items: [{ stock_id: "2330", cur_weight_pct: 80 }] };
  const otherDate = { as_of: "2026-08-27", items: [{ stock_id: "2330", cur_weight_pct: 80 }] };
  assert.equal(calculateHoldingSimilarity(lowCoverage, fullCoverage).available, false);
  assert.equal(calculateHoldingSimilarity(fullCoverage, otherDate).available, false);
});

test("resolveNormalizedHoldingWeight never double-normalizes left_weight_pct", () => {
  assert.equal(resolveNormalizedHoldingWeight({ normalized: 42.5, weight: 40, raw: 34, coverage: 80 }), 42.5);
  assert.equal(resolveNormalizedHoldingWeight({ weight: 40, raw: 32, coverage: 80 }), 40);
  assert.equal(resolveNormalizedHoldingWeight({ raw: 32, coverage: 80 }), 40);
});

test("dividend filtering uses Taipei date and sorts recent/all newest-first while upcoming is soonest-first", () => {
  const events = [
    { etf_id: "0050", ex_date: "2025-01-17" },
    { etf_id: "0056", ex_date: "2026-07-15" },
    { etf_id: "00878", ex_date: "2026-08-18" },
    { etf_id: "00919", ex_date: "2026-09-15" },
    { etf_id: "00713", ex_date: "2026-09-20" },
  ];
  const upcoming = filterAndSortDividends(events, { range: "upcoming", today: "2026-09-01" });
  assert.deepEqual(upcoming.map((row) => row.ex_date), ["2026-09-15", "2026-09-20"]);
  const recent = filterAndSortDividends(events, { range: "recent", today: "2026-09-01" });
  assert.deepEqual(recent.map((row) => row.ex_date), ["2026-08-18", "2026-07-15"]);
  const all = filterAndSortDividends(events, { range: "all", today: "2026-09-01" });
  assert.deepEqual(all.map((row) => row.ex_date), ["2026-09-20", "2026-09-15", "2026-08-18", "2026-07-15", "2025-01-17"]);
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

// --- M4 Unit Tests ---

test("alignSimilarityPair immutably aligns canonical and reversed A/B pairs without double-normalizing", () => {
  const source = {
    left_etf_id: "0050",
    right_etf_id: "0056",
    left_holding_date: "2026-08-28",
    right_holding_date: "2026-08-27",
    left_as_of: "2026-08-28",
    right_as_of: "2026-08-27",
    left_weight_coverage_pct: 99.2,
    right_weight_coverage_pct: 96.4,
    weighted_overlap_pct: 14.5,
    cosine_similarity_pct: 22.1,
    common_holding_count: 4,
    top_common_holdings: [
      {
        stock_id: "2330",
        stock_name: "台積電",
        left_weight_pct: 55.2,
        right_weight_pct: 0,
        left_normalized_weight_pct: 55.2,
        right_normalized_weight_pct: 0,
        raw_left_weight_pct: 54.8,
        raw_right_weight_pct: null,
        overlap_weight_pct: 0,
      },
    ],
  };

  const same = alignSimilarityPair(source, "0050", "0056");
  assert.equal(same.left_etf_id, "0050");
  assert.equal(same.right_etf_id, "0056");
  assert.equal(same.top_common_holdings[0].left_weight_pct, 55.2);
  same.top_common_holdings[0].left_weight_pct = 99;
  assert.equal(source.top_common_holdings[0].left_weight_pct, 55.2);

  const swapped = alignSimilarityPair(source, "0056", "0050");
  assert.equal(swapped.left_etf_id, "0056");
  assert.equal(swapped.right_etf_id, "0050");
  assert.equal(swapped.left_holding_date, "2026-08-27");
  assert.equal(swapped.right_holding_date, "2026-08-28");
  assert.equal(swapped.left_as_of, "2026-08-27");
  assert.equal(swapped.right_as_of, "2026-08-28");
  assert.equal(swapped.left_weight_coverage_pct, 96.4);
  assert.equal(swapped.right_weight_coverage_pct, 99.2);
  assert.equal(swapped.weighted_overlap_pct, 14.5);
  assert.equal(swapped.top_common_holdings[0].left_weight_pct, 0);
  assert.equal(swapped.top_common_holdings[0].right_weight_pct, 55.2);
  assert.equal(swapped.top_common_holdings[0].left_normalized_weight_pct, 0);
  assert.equal(swapped.top_common_holdings[0].right_normalized_weight_pct, 55.2);
  assert.equal(swapped.top_common_holdings[0].raw_left_weight_pct, null);
  assert.equal(swapped.top_common_holdings[0].raw_right_weight_pct, 54.8);
  assert.equal(source.left_etf_id, "0050");

  assert.equal(alignSimilarityPair(null, "0050", "0056"), null);
  assert.equal(alignSimilarityPair(source, "0050", "0050"), null);
  assert.equal(alignSimilarityPair(source, "0050", "00878"), null);
});

test("formatLots and formatExactSharesTooltip prevent dangling units and preserve odd-lot precision", () => {
  assert.equal(formatLots(null), "—");
  assert.equal(formatLots(undefined), "—");
  assert.equal(formatLots(""), "—");
  assert.equal(formatLots(true), "—");
  assert.equal(formatLots(Number.NaN), "—");
  assert.equal(formatLots(null, { emptyText: "歷史待補" }), "歷史待補");
  assert.equal(formatLots(50_000_000), "50,000 張");
  assert.equal(formatLots(150_000, { signed: true }), "+150 張");
  assert.equal(formatLots(-190_000, { signed: true }), "-190 張");
  assert.equal(formatLots(500), "0.5 張");
  assert.equal(formatLots(50), "0.05 張");
  assert.equal(formatLots(-0), "0 張");

  assert.equal(formatExactSharesTooltip(null), "");
  assert.equal(formatExactSharesTooltip(false), "");
  assert.equal(formatExactSharesTooltip(150_000, { signed: true }), "+150,000 股");
  assert.equal(formatExactSharesTooltip(-200_000, { signed: true }), "-200,000 股");
});

test("buildStockEtfExitRows normalizes and sorts recent_exits", () => {
  const exits = buildStockEtfExitRows({
    recent_exits: [
      { etf_id: "00981A", etf_name: "主動A", is_active: true, prev_date: "2026-06-29", cur_date: "2026-06-30", prev_weight_pct: 1.5, prev_shares: 100_000, change_shares: -100_000, change_weight_pct: -1.5 },
      { etf_id: "00982A", etf_name: "主動B", is_active: true, prev_date: "2026-06-29", cur_date: "2026-06-30", prev_weight_pct: 4.0, prev_shares: 200_000, change_shares: -200_000, change_weight_pct: -4.0 },
    ],
  });
  assert.deepEqual(exits.map((row) => row.etf_id), ["00982A", "00981A"]);
  assert.equal(exits[0].change_shares, -200_000);
});

test("daysUntilExDate and dividendCountdownStatus compute live Taipei dates across UTC midnight", () => {
  // 2026-09-14T16:30:00Z == 2026-09-15T00:30:00+08:00 (Asia/Taipei)
  const taipeiMidnightNow = new Date("2026-09-14T16:30:00Z");
  assert.equal(daysUntilExDate("2026-09-15", taipeiMidnightNow), 0);
  assert.equal(dividendCountdownStatus("2026-09-15", { now: taipeiMidnightNow }).label, "今日除息");
  assert.equal(dividendCountdownStatus("2026-09-18", { now: taipeiMidnightNow }).label, "3 天後");
  assert.equal(dividendCountdownStatus("2026-09-13", { now: taipeiMidnightNow }).label, "已除息");
  assert.equal(daysUntilExDate("2026-02-30", taipeiMidnightNow), null);
  assert.equal(dividendCountdownStatus("2026-02-30", { now: taipeiMidnightNow }).label, "日期待確認");
});

test("filterAndSortDividends supports year/all ranges and active/passive + frequency filters", () => {
  const events = [
    { etf_id: "0050", ex_date: "2024-07-18", is_active: false },
    { etf_id: "0056", ex_date: "2025-11-18", is_active: false },
    { etf_id: "00878", ex_date: "2026-08-18", is_active: false },
    { etf_id: "00981A", ex_date: "2026-09-15", is_active: true },
  ];
  const freqMap = new Map([["0050", "semiannual"], ["0056", "quarterly"], ["00878", "quarterly"], ["00981A", "monthly"]]);

  const yearOnly = filterAndSortDividends(events, { range: "year", today: "2026-09-01" });
  assert.deepEqual(yearOnly.map((r) => r.etf_id), ["00878", "0056"]);

  const allHistory = filterAndSortDividends(events, { range: "all", today: "2026-09-01" });
  assert.deepEqual(allHistory.map((r) => r.etf_id), ["00981A", "00878", "0056", "0050"]);

  const activeOnly = filterAndSortDividends(events, { range: "all", type: "active", today: "2026-09-01" });
  assert.deepEqual(activeOnly.map((r) => r.etf_id), ["00981A"]);

  const quarterly = filterAndSortDividends(events, { range: "all", frequency: "quarterly", frequencyByEtf: freqMap, today: "2026-09-01" });
  assert.deepEqual(quarterly.map((r) => r.etf_id), ["00878", "0056"]);
});

test("classifyDividendStatus and formatDistributionFrequency distinguish verified 0-dividend from missing coverage", () => {
  const zeroDiv = {
    dividend_data_status: "ready",
    has_trailing_distribution: false,
    distribution_events_365d: 0,
    trailing_cash_distribution_twd: 0,
    trailing_cash_distribution_yield_pct: 0,
    distribution_frequency: null,
  };
  assert.equal(classifyDividendStatus(zeroDiv).state, "zero");
  assert.equal(classifyDividendStatus(zeroDiv).label, "近 12 月無現金配息");
  assert.equal(formatDistributionFrequency(zeroDiv.distribution_frequency, zeroDiv), "無配息");

  const missing = { dividend_data_status: "資料待補", trailing_cash_distribution_yield_pct: null };
  assert.equal(classifyDividendStatus(missing).state, "missing");
  assert.equal(classifyDividendStatus(missing).label, "配息資料待補");
  assert.equal(formatDistributionFrequency(null, missing), "—");

  const paying = {
    dividend_data_status: "ready",
    has_trailing_distribution: true,
    distribution_events_365d: 4,
    trailing_cash_distribution_twd: 2.1,
    trailing_cash_distribution_yield_pct: 6.45,
    distribution_frequency: "quarterly",
  };
  assert.equal(classifyDividendStatus(paying).state, "paying");
  assert.equal(classifyDividendStatus(paying).label, "6.45%");
  assert.equal(formatDistributionFrequency(paying.distribution_frequency, paying), "季配");
});

test("buildPerformanceSeries rebases to common overlapping start date and never substitutes price for missing total_index", () => {
  const items = [
    {
      etf_id: "0050",
      name: "元大台灣50",
      weekly_series: [
        ["2025-12-26", 50, 100],
        ["2026-01-09", 55, 110],
        ["2026-02-06", 60, 120],
        ["2026-03-06", 66, 132],
      ],
    },
    {
      etf_id: "0056",
      name: "元大高股息",
      weekly_series: [
        ["2026-01-09", 40, 100],
        ["2026-02-06", 42, 105],
        ["2026-03-06", 44, 110],
      ],
    },
    {
      etf_id: "00999",
      name: "缺總報酬ETF",
      weekly_series: [
        ["2026-01-09", 20, null],
        ["2026-02-06", 22, null],
      ],
    },
  ];

  const totalResult = buildPerformanceSeries(items, { horizon: "available_history", basis: "total_return" });
  assert.equal(totalResult.commonStartDate, "2026-01-09");
  assert.equal(totalResult.trimmedByOverlap, true);
  assert.deepEqual(totalResult.limitingEtfIds, ["0056"]);
  assert.deepEqual(totalResult.series.map((s) => s.etf_id), ["0050", "0056"]);
  assert.equal(totalResult.series[0].points[0].returnPct, 0);
  assert.equal(Math.round(totalResult.series[0].latestReturnPct), 20);
  assert.equal(totalResult.excluded[0].etf_id, "00999");
  assert.equal(totalResult.excluded[0].reason, "missing_total_return");

  const priceResult = buildPerformanceSeries(items, { horizon: "ytd", basis: "price" });
  assert.equal(priceResult.series.length, 3);
  assert.equal(priceResult.series[0].points[0].returnPct, 0);
});

test("divergingBarLayout, risk ratios, and resolvePerformancePreset compute exact values", () => {
  const pos = divergingBarLayout(10, [20, -10]);
  assert.equal(pos.direction, "positive");
  assert.equal(pos.leftPct, 50);
  assert.equal(pos.widthPct, 25);

  const neg = divergingBarLayout(-20, [10, -20]);
  assert.equal(neg.direction, "negative");
  assert.equal(neg.leftPct, 0);
  assert.equal(neg.widthPct, 50);

  assert.equal(divergingBarLayout(null, [10]).widthPct, 0);
  assert.equal(computeReturnVolRatio(15, 10), 1.5);
  assert.equal(computeReturnVolRatio(15, 0), null);
  assert.equal(computeCalmarRatio(12, -24), 0.5);
  assert.equal(computeCalmarRatio(12, 0), null);
  assert.equal(computeCalmarRatio(12, 5), null);

  const perfItems = [
    { etf_id: "0050", status: "ready", is_active: false, estimated_units_market_value_twd: 500e9 },
    { etf_id: "0056", status: "ready", is_active: false, estimated_units_market_value_twd: 300e9 },
    { etf_id: "00878", status: "ready", is_active: false, estimated_units_market_value_twd: 350e9 },
    { etf_id: "00981A", status: "ready", is_active: true, estimated_units_market_value_twd: 50e9 },
    { etf_id: "00982A", status: "ready", is_active: true, estimated_units_market_value_twd: 40e9 },
  ];
  const recs = [
    { etf_id: "0050", score: 82, theme: "市值" },
    { etf_id: "0056", score: 70, theme: "高股息" },
    { etf_id: "00878", score: 74, theme: "高股息" },
    { etf_id: "00981A", score: 88, theme: "主動選股", is_active: true },
    { etf_id: "00982A", score: 76, theme: "主動選股", is_active: true },
  ];
  assert.deepEqual(resolvePerformancePreset("top_score", perfItems, recs), ["00981A", "0050", "00982A"]);
  assert.deepEqual(resolvePerformancePreset("high_dividend", perfItems, recs), ["0056", "00878"]);
  assert.deepEqual(resolvePerformancePreset("active_top", perfItems, recs), ["00981A", "00982A"]);
});

test("calculateHoldingSimilarity opt-in cross-date preview, unique holdings, and diagnoseSimilarityPair", () => {
  const left = {
    as_of: "2026-08-28",
    items: [
      { stock_id: "2330", stock_name: "台積電", cur_weight_pct: 60 },
      { stock_id: "2454", stock_name: "聯發科", cur_weight_pct: 40 },
    ],
  };
  const right = {
    as_of: "2026-08-26",
    items: [
      { stock_id: "2330", stock_name: "台積電", cur_weight_pct: 30 },
      { stock_id: "2317", stock_name: "鴻海", cur_weight_pct: 70 },
    ],
  };
  const lowCov = {
    as_of: "2026-08-26",
    items: [{ stock_id: "2330", cur_weight_pct: 40 }],
  };

  const strict = calculateHoldingSimilarity(left, right);
  assert.equal(strict.available, false);
  assert.equal(strict.unavailableReason, "date_mismatch");

  const preview = calculateHoldingSimilarity(left, right, { allowDateMismatch: true });
  assert.equal(preview.available, true);
  assert.equal(preview.crossDateWarning, true);
  assert.deepEqual(preview.leftOnlyHoldings.map((r) => r.stock_id), ["2454"]);
  assert.deepEqual(preview.rightOnlyHoldings.map((r) => r.stock_id), ["2317"]);

  assert.equal(calculateHoldingSimilarity(left, lowCov, { allowDateMismatch: true }).unavailableReason, "low_coverage");

  const diagMismatch = diagnoseSimilarityPair(null, strict, { allowDateMismatch: false });
  assert.equal(diagMismatch.status, "date_mismatch");
  assert.equal(diagMismatch.dateLagDays, 2);
  assert.equal(diagMismatch.canPreviewCrossDate, true);

  const diagPreview = diagnoseSimilarityPair(null, preview, { allowDateMismatch: true });
  assert.equal(diagPreview.status, "cross_date_preview");

  const diagLow = diagnoseSimilarityPair({ left_weight_coverage_pct: 50, right_weight_coverage_pct: 95, quality: "low_weight_coverage" }, null);
  assert.equal(diagLow.status, "low_coverage");
  assert.equal(diagLow.canPreviewCrossDate, false);
});

test("retirement projection supports frequencies, realMonthlyWithdrawal, sensitivity, and stacked bars", () => {
  const monthly = calculateRetirementProjection({
    initialCapital: 0,
    contributionFrequency: "monthly",
    periodicContribution: 10_000,
    years: 20,
    annualReturnPct: 6,
    annualFeePct: 0,
    inflationPct: 2,
    withdrawalRatePct: 4,
  });
  const quarterly = calculateRetirementProjection({
    initialCapital: 0,
    contributionFrequency: "quarterly",
    periodicContribution: 30_000,
    years: 20,
    annualReturnPct: 6,
    annualFeePct: 0,
    inflationPct: 2,
    withdrawalRatePct: 4,
  });
  const annual = calculateRetirementProjection({
    initialCapital: 0,
    contributionFrequency: "annual",
    periodicContribution: 120_000,
    years: 20,
    annualReturnPct: 6,
    annualFeePct: 0,
    inflationPct: 2,
    withdrawalRatePct: 4,
  });

  assert.equal(monthly.totalContribution, 2_400_000);
  assert.equal(quarterly.totalContribution, 2_400_000);
  assert.equal(annual.totalContribution, 2_400_000);
  assert.ok(monthly.projectedValue > quarterly.projectedValue);
  assert.ok(quarterly.projectedValue > annual.projectedValue);
  assert.ok(monthly.realMonthlyWithdrawal < monthly.monthlyWithdrawal);
  assert.ok(Math.abs(monthly.realMonthlyWithdrawal - (monthly.realValue * 0.04 / 12)) < 1e-6);

  const zeroInfl = calculateRetirementProjection({
    initialCapital: 100_000,
    periodicContribution: 0,
    years: 10,
    annualReturnPct: 5,
    annualFeePct: 0,
    inflationPct: 0,
    withdrawalRatePct: 4,
  });
  assert.equal(zeroInfl.realMonthlyWithdrawal, zeroInfl.monthlyWithdrawal);

  const sensitivity = calculateRetirementSensitivity({ initialCapital: 300_000, periodicContribution: 10_000, years: 20, annualReturnPct: 6 }, 2);
  assert.equal(sensitivity.length, 3);
  assert.ok(sensitivity[0].projectedValue < sensitivity[1].projectedValue);
  assert.ok(sensitivity[1].projectedValue < sensitivity[2].projectedValue);

  const seg = retirementBarSegments({ balance: 1_000_000, contributed: 600_000, gain: 400_000 }, 2_000_000);
  assert.equal(seg.totalPct, 50);
  assert.equal(seg.principalPct, 30);
  assert.equal(seg.gainPct, 20);
  assert.equal(seg.isLoss, false);

  const lossSeg = retirementBarSegments({ balance: 400_000, contributed: 600_000, gain: -200_000 }, 1_000_000);
  assert.equal(lossSeg.isLoss, true);
  assert.equal(lossSeg.gainPct, 0);
});

test("formatLots preserves 3-digit odd-lot precision, eliminates signed zeros, and rejects whitespace/arrays", () => {
  assert.equal(formatLots(1), "0.001 張");
  assert.equal(formatLots(1, { signed: true }), "+0.001 張");
  assert.equal(formatLots(-1), "-0.001 張");
  assert.equal(formatLots(-1, { signed: true }), "-0.001 張");
  assert.equal(formatLots(-4), "-0.004 張");
  assert.equal(formatLots(-0.01), "0 張");
  assert.equal(formatLots(-0.01, { signed: true }), "0 張");
  assert.equal(formatLots(0.01, { signed: true }), "0 張");
  assert.equal(formatLots("   "), "—");
  assert.equal(formatLots([]), "—");
  assert.equal(formatLots({}), "—");
  assert.equal(formatExactSharesTooltip("   "), "");
  assert.equal(formatExactSharesTooltip([]), "");
  assert.equal(formatExactSharesTooltip(-0.1, { signed: true }), "0 股");

  assert.equal(formatMoney("   "), "—");
  assert.equal(formatMoney([]), "—");
  assert.equal(formatMoney(-0.4), "0");
  assert.equal(formatMetricPercent("   "), "—");
  assert.equal(formatMetricPercent(-0.01, 1), "0.0%");
  assert.equal(formatMetricPercent(0.01, 1), "0.0%");
});

test("buildPerformanceSeries bounds YTD anchor, flags missing YTD anchor overlap, deduplicates ETFs, and counts unique price dates", () => {
  // Stale 2024 bar must not anchor 2026 YTD
  const stale = buildPerformanceSeries([{
    etf_id: "STALE",
    weekly_series: [["2024-12-27", 50, 50], ["2026-01-09", 100, 100], ["2026-03-06", 110, 110]],
  }], { horizon: "ytd", basis: "total_return" });
  assert.equal(stale.commonStartDate, "2026-01-09");
  assert.equal(Math.round(stale.series[0].latestReturnPct), 10);
  assert.equal(stale.trimmedByOverlap, true);
  assert.deepEqual(stale.limitingEtfIds, ["STALE"]);

  // Valid prior-year close within 14d IS accepted as YTD anchor and not flagged as trimmed
  const anchored = buildPerformanceSeries([{
    etf_id: "0050",
    weekly_series: [["2025-12-26", 50, 100], ["2026-01-09", 55, 110], ["2026-03-06", 60, 120]],
  }], { horizon: "ytd", basis: "total_return" });
  assert.equal(anchored.commonStartDate, "2025-12-26");
  assert.equal(Math.round(anchored.series[0].latestReturnPct), 20);
  assert.equal(anchored.trimmedByOverlap, false);
  assert.deepEqual(anchored.limitingEtfIds, []);

  // Early-Jan start with no prior-year bar flags trimmedByOverlap
  const newJan = buildPerformanceSeries([{
    etf_id: "NEW_JAN",
    weekly_series: [["2026-01-09", 100, 100], ["2026-02-06", 110, 110]],
  }], { horizon: "ytd", basis: "total_return" });
  assert.equal(newJan.trimmedByOverlap, true);
  assert.deepEqual(newJan.limitingEtfIds, ["NEW_JAN"]);

  // Duplicate single date with null total_index reports insufficient_points, not missing_total_return
  const dupDate = buildPerformanceSeries([{
    etf_id: "DUP",
    weekly_series: [["2026-01-09", 50, null], ["2026-01-09", 50, null]],
  }], { horizon: "available_history", basis: "total_return" });
  assert.equal(dupDate.excluded[0].reason, "insufficient_points");

  // Duplicate etf_id in items is deduplicated
  const etf50 = { etf_id: "0050", weekly_series: [["2026-01-09", 50, 50], ["2026-02-06", 55, 55]] };
  const deduped = buildPerformanceSeries([etf50, { ...etf50, etf_id: " 0050 " }], { horizon: "available_history", basis: "total_return" });
  assert.equal(deduped.series.length, 1);
});

test("defensive edge cases: whitespace rejection, null elements, dividend ready-null, invalid Date, missing lag, overflow, dedup, and null args", () => {
  // Whitespace/array rejection in helpers
  assert.equal(resolveNormalizedHoldingWeight({ normalized: "   ", weight: 40 }), 40);
  assert.equal(divergingBarLayout("   ", [10]).direction, "none");
  assert.equal(computeReturnVolRatio("   ", 10), null);
  assert.equal(calculateRetirementProjection({ inflationPct: "   " }).inflationPct, 2);

  // alignSimilarityPair null entry guard & isSameEtfPair whitespace trimming
  const alignedSwapped = alignSimilarityPair(
    { left_etf_id: "0050", right_etf_id: "0056", top_common_holdings: [null, { stock_id: "2330", left_weight_pct: 50, right_weight_pct: 10 }] },
    "0056",
    "0050",
  );
  assert.equal(alignedSwapped.top_common_holdings.length, 1);
  assert.equal(alignedSwapped.top_common_holdings[0].left_weight_pct, 10);
  assert.equal(isSameEtfPair({ left_etf_id: " 0050 ", right_etf_id: "0056 " }, " 0056", "0050 "), true);

  // classifyDividendStatus ready with all-null fields returns missing
  const readyAllNull = classifyDividendStatus({
    dividend_data_status: "ready",
    distribution_events_365d: null,
    has_trailing_distribution: null,
    trailing_cash_distribution_twd: null,
    trailing_cash_distribution_yield_pct: null,
  });
  assert.equal(readyAllNull.state, "missing");
  assert.equal(classifyDividendStatus({ dividend_data_status: "ready", has_trailing_distribution: true }).state, "paying");

  // daysUntilExDate invalid Date returns null without throwing
  assert.equal(daysUntilExDate("2026-06-30", new Date("invalid")), null);
  assert.deepEqual(filterAndSortDividends([{ etf_id: "0050", ex_date: "2026-06-30" }], { range: "upcoming", now: new Date("invalid") }), []);

  // filterAndSortDividends sorts on normalized ISO date (ignores leading whitespace)
  const sortedDivs = filterAndSortDividends(
    [{ etf_id: "A", ex_date: " 2026-07-10" }, { etf_id: "B", ex_date: "2026-07-05" }],
    { range: "upcoming", today: "2026-07-01" },
  );
  assert.deepEqual(sortedDivs.map((row) => row.etf_id), ["B", "A"]);

  // diagnoseSimilarityPair missing date returns dateLagDays: null
  const missingDateDiag = diagnoseSimilarityPair(
    { left_holding_date: "2026-08-28", right_holding_date: null, left_weight_coverage_pct: 95, right_weight_coverage_pct: 95, quality: "ready" },
    null,
  );
  assert.equal(missingDateDiag.status, "ready");
  assert.equal(missingDateDiag.dateLagDays, null);

  // Overflow ratios return null instead of Infinity
  assert.equal(computeReturnVolRatio(1e308, 1e-10), null);
  assert.equal(computeCalmarRatio(1e308, -1e-10), null);

  // resolvePerformancePreset deduplicates duplicate performanceItems
  const dupPerf = [
    { etf_id: "0050", status: "ready", is_active: true, estimated_units_market_value_twd: 100 },
    { etf_id: "0050", status: "ready", is_active: true, estimated_units_market_value_twd: 100 },
    { etf_id: "0056", status: "ready", is_active: true, estimated_units_market_value_twd: 90 },
  ];
  assert.deepEqual(resolvePerformancePreset("top_score", dupPerf, []), ["0050", "0056"]);
  assert.deepEqual(resolvePerformancePreset("active_top", dupPerf, []), ["0050", "0056"]);

  // buildStockEtfIntersection deduplicates duplicate stock_id lookups
  const lookup2330 = { stock_id: "2330", items: [{ etf_id: "0050", weight_pct: 50, as_of: "2026-08-18" }] };
  const intersected = buildStockEtfIntersection([lookup2330, lookup2330]);
  assert.equal(intersected[0].combined_weight_pct, 50);

  // Null-argument safety & sensitivity -0 normalization
  assert.equal(calculateRetirementProjection(null).years, 20);
  assert.equal(canAutoFillRetirementReturn(null), false);
  assert.equal(divergingBarLayout(10, null).direction, "positive");
  const zeroSens = calculateRetirementSensitivity(null, 0);
  assert.equal(Object.is(zeroSens[0].deltaPct, 0), true);
});

test("resolveTaipeiToday rejects null/boolean/empty/non-Date values instead of coercing to 1970-01-01", () => {
  for (const badNow of [null, false, true, "", "2026-06-01", [], {}, Number.NaN, Number.POSITIVE_INFINITY, 1e20, Symbol("now")]) {
    assert.equal(daysUntilExDate("2026-06-30", badNow), null);
    assert.equal(dividendCountdownStatus("2026-06-30", { now: badNow }).days, null);
    assert.equal(dividendCountdownStatus("2026-06-30", { now: badNow }).label, "日期待確認");
    assert.deepEqual(
      filterAndSortDividends([{ etf_id: "0050", ex_date: "2020-01-15" }], { range: "upcoming", now: badNow }),
      [],
    );
  }
  // Finite numeric epoch ms is still accepted cleanly (2026-06-25T00:00:00Z -> 2026-06-25 Taipei)
  assert.equal(daysUntilExDate("2026-06-30", Date.UTC(2026, 5, 25, 0, 0, 0)), 5);
  // Explicit valid today ISO still overrides now
  assert.equal(daysUntilExDate("2026-06-30", null, "2026-06-25"), 5);
});

test("buildPerformanceSeries computes earliestPlottedStart after no_overlap exclusion and excludes numeric overflow series", () => {
  const overlapRes = buildPerformanceSeries([
    { etf_id: "OLD", weekly_series: [["2024-01-05", 100, 100], ["2024-06-07", 110, 110]] },
    { etf_id: "B", weekly_series: [["2025-01-03", 100, 100], ["2026-03-06", 120, 120]] },
    { etf_id: "C", weekly_series: [["2025-01-03", 100, 100], ["2026-03-06", 130, 130]] },
  ], { horizon: "available_history", basis: "total_return" });
  assert.deepEqual(overlapRes.excluded.map((e) => [e.etf_id, e.reason]), [["OLD", "no_overlap"]]);
  assert.deepEqual(overlapRes.series.map((s) => s.etf_id), ["B", "C"]);
  assert.equal(overlapRes.trimmedByOverlap, false);
  assert.deepEqual(overlapRes.limitingEtfIds, []);

  // Extreme ratio overflow (1e-300 -> 1e300) is excluded rather than poisoning minPct/maxPct with Infinity
  const overflowRes = buildPerformanceSeries([
    { etf_id: "HUGE", weekly_series: [["2026-01-09", 1e-300, 1e-300], ["2026-03-06", 1e300, 1e300]] },
    { etf_id: "OK", weekly_series: [["2026-01-09", 100, 100], ["2026-03-06", 103.5, 103.5]] },
  ], { horizon: "available_history", basis: "total_return" });
  assert.deepEqual(overflowRes.excluded.map((e) => [e.etf_id, e.reason]), [["HUGE", "numeric_overflow"]]);
  assert.deepEqual(overflowRes.series.map((s) => s.etf_id), ["OK"]);
  assert.equal(Number.isFinite(overflowRes.minPct), true);
  assert.equal(Number.isFinite(overflowRes.maxPct), true);
  assert.equal(formatMetricPercent(overflowRes.minPct, 0), "0%");
});

test("prototype keys, array rows, and explicit null options never leak or throw across etfToolModel exports", () => {
  assert.equal(formatDistributionFrequency("toString"), "—");
  assert.equal(formatDistributionFrequency("constructor"), "—");
  assert.equal(formatDistributionFrequency("__proto__"), "—");
  assert.equal(performanceValue({ returns: {} }, "toString"), null);

  const aligned = alignSimilarityPair(
    {
      left_etf_id: "0050",
      right_etf_id: "0056",
      top_common_holdings: [[], ["nested"], { stock_id: "2330", left_weight_pct: 50, right_weight_pct: 10 }],
    },
    "0056",
    "0050",
  );
  assert.equal(aligned.top_common_holdings.length, 1);
  assert.equal(aligned.top_common_holdings[0].stock_id, "2330");
  assert.equal(alignSimilarityPair([], "0050", "0056"), null);

  assert.equal(resolveNormalizedHoldingWeight(null), null);
  assert.equal(formatLots(1000, null), "1 張");
  assert.equal(formatExactSharesTooltip(1000, null), "1,000 股");
  assert.equal(formatMoney(1000, null), "1,000");
  assert.equal(typeof dividendCountdownStatus("2026-06-30", null).label, "string");
  assert.deepEqual(buildPerformanceSeries([], null).series, []);
  assert.equal(calculateHoldingSimilarity(null, null, null).available, false);
  assert.equal(diagnoseSimilarityPair(null, null, null).status, "missing_holdings");
});

test("T5 ETF-BUG-8/9 & Taipei midnight: market_cap preset matches 台灣大型權值, overflow peer does not truncate healthy peers, and UTC 15:59:59Z->16:00:00Z flips Taipei day", () => {
  // ETF-BUG-8: Backend _ETF_THEME_RULES emits "台灣大型權值" for market-cap ETFs outside hardcoded IDs
  const largeCapPerf = [
    { etf_id: "00692", status: "ready", is_active: false, estimated_units_market_value_twd: 180e9 },
    { etf_id: "00850", status: "ready", is_active: false, estimated_units_market_value_twd: 95e9 },
    { etf_id: "00922", status: "ready", is_active: false, estimated_units_market_value_twd: 120e9 },
    { etf_id: "0056", status: "ready", is_active: false, estimated_units_market_value_twd: 300e9 },
  ];
  const largeCapRecs = [
    { etf_id: "00692", score: 74, theme: "台灣大型權值" },
    { etf_id: "00850", score: 70, theme: "台灣大型權值" },
    { etf_id: "00922", score: 72, theme: "台灣大型權值" },
    { etf_id: "0056", score: 76, theme: "高股息" },
  ];
  assert.deepEqual(
    resolvePerformancePreset("market_cap", largeCapPerf, largeCapRecs),
    ["00692", "00922", "00850"],
  );

  // ETF-BUG-9: Newer overflowing ETF must be excluded BEFORE locking commonStartDate for healthy multi-year peers
  const healthyPts = [
    ["2025-01-03", 100, 100],
    ["2025-06-06", 108, 110],
    ["2025-12-26", 115, 120],
    ["2026-06-19", 122, 128],
    ["2026-06-26", 125, 132],
  ];
  const res = buildPerformanceSeries([
    { etf_id: "0050", name: "元大台灣50", weekly_series: healthyPts },
    { etf_id: "0056", name: "元大高股息", weekly_series: healthyPts.map(([d, p, t]) => [d, p * 0.5, t * 0.52]) },
    {
      etf_id: "00999A",
      name: "溢位測試",
      weekly_series: [
        ["2026-06-19", 1e-200, 1e-200],
        ["2026-06-26", 1e200, 1e200],
      ],
    },
  ], { horizon: "available_history", basis: "total_return" });
  assert.equal(res.commonStartDate, "2025-01-03");
  assert.equal(res.trimmedByOverlap, false);
  assert.deepEqual(res.limitingEtfIds, []);
  assert.deepEqual(res.excluded.map((e) => [e.etf_id, e.reason]), [["00999A", "numeric_overflow"]]);
  assert.deepEqual(res.series.map((s) => [s.etf_id, s.points.length]), [["0050", 5], ["0056", 5]]);

  // Disjoint older peer is NOT falsely excluded when only the newest overflowing peer lacked overlap with it
  const resDisjointRecovered = buildPerformanceSeries([
    {
      etf_id: "A_OLD",
      weekly_series: [
        ["2025-01-03", 100, 100],
        ["2025-03-07", 105, 105],
        ["2025-06-06", 110, 110],
      ],
    },
    {
      etf_id: "B_MID",
      weekly_series: [
        ["2025-03-07", 100, 100],
        ["2025-06-06", 104, 104],
        ["2026-06-26", 120, 120],
      ],
    },
    {
      etf_id: "C_OVERFLOW",
      weekly_series: [
        ["2026-06-19", 1e-200, 1e-200],
        ["2026-06-26", 1e200, 1e200],
      ],
    },
  ], { horizon: "available_history", basis: "total_return" });
  assert.equal(resDisjointRecovered.commonStartDate, "2025-03-07");
  assert.deepEqual(resDisjointRecovered.series.map((s) => s.etf_id), ["A_OLD", "B_MID"]);
  assert.deepEqual(resDisjointRecovered.excluded.map((e) => [e.etf_id, e.reason]), [["C_OVERFLOW", "numeric_overflow"]]);

  // Taipei midnight transition: 2026-07-15T15:59:59Z == 2026-07-15 23:59:59+08:00; 16:00:00Z == 2026-07-16 00:00:00+08:00
  const beforeTaipeiMidnight = Date.UTC(2026, 6, 15, 15, 59, 59);
  const atTaipeiMidnight = Date.UTC(2026, 6, 15, 16, 0, 0);
  const divs = [{ etf_id: "0056", ex_date: "2026-07-16", cash_distribution: 1.0 }];
  assert.equal(daysUntilExDate("2026-07-16", beforeTaipeiMidnight), 1);
  assert.equal(daysUntilExDate("2026-07-16", atTaipeiMidnight), 0);
  assert.equal(dividendCountdownStatus("2026-07-16", { now: beforeTaipeiMidnight }).label, "1 天後");
  assert.equal(dividendCountdownStatus("2026-07-16", { now: atTaipeiMidnight }).label, "今日除息");
  assert.equal(daysUntilExDate("2026-07-15", beforeTaipeiMidnight), 0);
  assert.equal(daysUntilExDate("2026-07-15", atTaipeiMidnight), -1);
  assert.equal(dividendCountdownStatus("2026-07-15", { now: beforeTaipeiMidnight }).label, "今日除息");
  assert.equal(dividendCountdownStatus("2026-07-15", { now: atTaipeiMidnight }).label, "已除息");
  assert.equal(filterAndSortDividends([{ etf_id: "0056", ex_date: "2026-07-15" }], { range: "upcoming", now: beforeTaipeiMidnight }).length, 1);
  assert.equal(filterAndSortDividends([{ etf_id: "0056", ex_date: "2026-07-15" }], { range: "upcoming", now: atTaipeiMidnight }).length, 0);
  assert.equal(filterAndSortDividends(divs, { range: "upcoming", now: atTaipeiMidnight }).length, 1);
});

test("T5 ETF-BUG-4 R2: isToolkitPairReady, isToolkitPairSameDate, and similarityPairRank cover all 4 ranks and date/coverage edge cases", () => {
  // Rank 0: missing / non-object pair
  assert.equal(isToolkitPairReady(null), false);
  assert.equal(isToolkitPairReady(undefined), false);
  assert.equal(isToolkitPairReady("0050-0056"), false);
  assert.equal(isToolkitPairSameDate(null), false);
  assert.equal(isToolkitPairSameDate(undefined), false);
  assert.equal(similarityPairRank(null), 0);
  assert.equal(similarityPairRank(undefined), 0);
  assert.equal(similarityPairRank("bad"), 0);

  // Rank 1: non-ready quality or <60% weight coverage on either side
  const lowQualityPair = {
    quality: "low_weight_coverage",
    left_holding_date: "2026-06-30",
    right_holding_date: "2026-06-30",
    left_weight_coverage_pct: 95,
    right_weight_coverage_pct: 95,
  };
  assert.equal(isToolkitPairReady(lowQualityPair), false);
  assert.equal(isToolkitPairSameDate(lowQualityPair), true);
  assert.equal(similarityPairRank(lowQualityPair), 1);

  const lowRightCovPair = {
    quality: "ready",
    left_holding_date: "2026-06-30",
    right_holding_date: "2026-06-30",
    left_weight_coverage_pct: 98.5,
    right_weight_coverage_pct: 59.9,
  };
  assert.equal(isToolkitPairReady(lowRightCovPair), false);
  assert.equal(similarityPairRank(lowRightCovPair), 1);

  const lowLeftCovPair = {
    left_holding_date: "2026-06-30",
    right_holding_date: "2026-06-30",
    left_weight_coverage_pct: 0,
    right_weight_coverage_pct: 92,
  };
  assert.equal(isToolkitPairReady(lowLeftCovPair), false);
  assert.equal(similarityPairRank(lowLeftCovPair), 1);

  // Custom coverage threshold respected
  assert.equal(isToolkitPairReady(lowRightCovPair, 50), true);
  assert.equal(similarityPairRank(lowRightCovPair, 50), 3);

  // Rank 2: ready cross-date or missing disclosure date(s)
  const crossDateReady = {
    quality: "ready",
    left_holding_date: "2026-06-30",
    right_holding_date: "2026-06-29",
    left_weight_coverage_pct: 98,
    right_weight_coverage_pct: 95,
  };
  assert.equal(isToolkitPairReady(crossDateReady), true);
  assert.equal(isToolkitPairSameDate(crossDateReady), false);
  assert.equal(similarityPairRank(crossDateReady), 2);

  const missingRightDateReady = {
    quality: "ready",
    left_holding_date: "2026-06-30",
    right_holding_date: "",
    left_weight_coverage_pct: 80,
    right_weight_coverage_pct: 80,
  };
  assert.equal(isToolkitPairReady(missingRightDateReady), true);
  assert.equal(isToolkitPairSameDate(missingRightDateReady), false);
  assert.equal(similarityPairRank(missingRightDateReady), 2);

  // Rank 3: ready same-date (exact 60% boundary + holding_date and left_as_of/right_as_of fallback)
  const exactBoundarySameDate = {
    quality: "ready",
    left_holding_date: "2026-06-30",
    right_holding_date: "2026-06-30",
    left_weight_coverage_pct: 60,
    right_weight_coverage_pct: 60,
  };
  assert.equal(isToolkitPairReady(exactBoundarySameDate), true);
  assert.equal(isToolkitPairSameDate(exactBoundarySameDate), true);
  assert.equal(similarityPairRank(exactBoundarySameDate), 3);

  const asOfFallbackSameDate = {
    left_as_of: " 2026-06-29 ",
    right_as_of: "2026-06-29",
  };
  assert.equal(isToolkitPairReady(asOfFallbackSameDate), true);
  assert.equal(isToolkitPairSameDate(asOfFallbackSameDate), true);
  assert.equal(similarityPairRank(asOfFallbackSameDate), 3);

  const mixedHoldingAndAsOf = {
    quality: "ready",
    left_holding_date: "2026-06-30",
    right_as_of: "2026-06-30",
    left_weight_coverage_pct: 90,
    right_weight_coverage_pct: 88,
  };
  assert.equal(similarityPairRank(mixedHoldingAndAsOf), 3);
});

test("T5 ETF-R2 Polish: buildPerformanceSeries returns commonStartDate: null when every selected series overflows", () => {
  const allOverflow = buildPerformanceSeries([
    {
      etf_id: "00998A",
      name: "溢位A",
      weekly_series: [
        ["2025-01-03", 1e-200, 1e-200],
        ["2026-06-26", 1e200, 1e200],
      ],
    },
    {
      etf_id: "00999A",
      name: "溢位B",
      weekly_series: [
        ["2026-06-19", 1e-200, 1e-200],
        ["2026-06-26", 1e200, 1e200],
      ],
    },
  ], { horizon: "available_history", basis: "total_return" });
  assert.deepEqual(allOverflow.series, []);
  assert.equal(allOverflow.commonStartDate, null);
  assert.equal(allOverflow.trimmedByOverlap, false);
  assert.deepEqual(allOverflow.limitingEtfIds, []);
  assert.deepEqual(
    allOverflow.excluded.map((e) => [e.etf_id, e.reason]),
    [
      ["00999A", "numeric_overflow"],
      ["00998A", "numeric_overflow"],
    ],
  );
});

test("stock lookup multi-period trend resolves default window, sorts by selected window, and preserves backward compat", () => {
  assert.deepEqual(STOCK_TREND_WINDOWS, ["1d", "5d", "10d", "20d"]);

  // Legacy payload without `.trend` falls back to 1d cleanly
  const legacy = {
    stock_id: "8358",
    holder_count: 1,
    net_change_shares: 0,
    buying_etf_count: 0,
    selling_etf_count: 0,
    signal: "mixed",
    items: [
      { etf_id: "00981A", etf_name: "主動統一", is_active: true, shares: 100_000, change_shares: 0, weight_pct: 2.0, as_of: "2026-12-31" },
    ],
    recent_exits: [],
  };
  assert.equal(resolveStockTrendWindow(legacy), "1d");
  assert.equal(getStockTrendWindowSummary(legacy, "1d").net_change_shares, 0);
  assert.equal(getStockTrendWindowSummary(legacy, "5d").signal, "insufficient_history");
  assert.equal(getStockTrendWindowSummary(legacy, "5d").net_change_shares, null);

  // Full multi-period payload
  const payload = {
    stock_id: "8358",
    holder_count: 3,
    net_change_shares: 0,
    buying_etf_count: 0,
    selling_etf_count: 0,
    exited_etf_count: 0,
    signal: "mixed",
    items: [
      { etf_id: "00981A", etf_name: "主動統一", is_active: true, shares: 140_000, change_shares: 0, weight_pct: 3.0, as_of: "2026-12-31" },
      { etf_id: "00982A", etf_name: "主動群益", is_active: true, shares: 30_000, change_shares: 0, weight_pct: 1.5, as_of: "2026-12-31" },
      { etf_id: "0050", etf_name: "元大台灣50", is_active: false, shares: 200_000, change_shares: 0, weight_pct: 0.5, as_of: "2026-12-31" },
    ],
    recent_exits: [],
    trend: {
      available_sessions: 3,
      first_date: "2026-12-26",
      last_date: "2026-12-31",
      default_window: "5d",
      direction: "accumulating",
      history: [
        {
          date: "2026-12-26",
          total_shares: 340_000,
          active_shares: 140_000,
          passive_shares: 200_000,
          holder_count: 3,
          active_holder_count: 2,
          passive_holder_count: 1,
          total_weight_pct: 4.0,
          active_weight_pct: 3.5,
          passive_weight_pct: 0.5,
          net_change_shares: null,
          active_net_change_shares: null,
          passive_net_change_shares: null,
        },
        {
          date: "2026-12-30",
          total_shares: 370_000,
          active_shares: 170_000,
          passive_shares: 200_000,
          holder_count: 3,
          active_holder_count: 2,
          passive_holder_count: 1,
          total_weight_pct: 5.0,
          active_weight_pct: 4.5,
          passive_weight_pct: 0.5,
          net_change_shares: 30_000,
          active_net_change_shares: 30_000,
          passive_net_change_shares: 0,
        },
        {
          date: "2026-12-31",
          total_shares: 370_000,
          active_shares: 170_000,
          passive_shares: 200_000,
          holder_count: 3,
          active_holder_count: 2,
          passive_holder_count: 1,
          total_weight_pct: 5.0,
          active_weight_pct: 4.5,
          passive_weight_pct: 0.5,
          net_change_shares: 0,
          active_net_change_shares: 0,
          passive_net_change_shares: 0,
        },
      ],
      windows: {
        "1d": { days: 1, start_date: "2026-12-30", end_date: "2026-12-31", comparable_etf_count: 3, net_change_shares: 0, buying_etf_count: 0, selling_etf_count: 0, new_entry_count: 0, exited_etf_count: 0, signal: "mixed", exits: [] },
        "5d": {
          days: 5,
          start_date: "2026-12-23",
          end_date: "2026-12-31",
          comparable_etf_count: 4,
          net_change_shares: 30_000,
          buying_etf_count: 2,
          selling_etf_count: 1,
          new_entry_count: 1,
          exited_etf_count: 1,
          signal: "net_inflow",
          exits: [
            { etf_id: "00983A", etf_name: "主動退場", is_active: true, prev_date: "2026-12-23", cur_date: "2026-12-29", last_held_date: "2026-12-26", prev_weight_pct: 1.2, prev_shares: 40_000, change_shares: -40_000, change_weight_pct: -1.2 },
          ],
        },
        "10d": { days: 10, start_date: null, end_date: null, comparable_etf_count: 0, net_change_shares: null, buying_etf_count: 0, selling_etf_count: 0, new_entry_count: 0, exited_etf_count: 0, signal: "insufficient_history", exits: [] },
        "20d": { days: 20, start_date: null, end_date: null, comparable_etf_count: 0, net_change_shares: null, buying_etf_count: 0, selling_etf_count: 0, new_entry_count: 0, exited_etf_count: 0, signal: "insufficient_history", exits: [] },
      },
      by_etf: {
        "00981A": { change_1d: 0, change_5d: 40_000, change_10d: null, change_20d: null, weight_change_5d: 1.0, status_1d: "unchanged", status_5d: "added", streak_days: 0, buy_days_20d: 4, sell_days_20d: 0, comparable_days_20d: 5 },
        "00982A": { change_1d: 0, change_5d: 30_000, change_10d: null, change_20d: null, weight_change_5d: 1.5, status_1d: "unchanged", status_5d: "new_entry", streak_days: 3, buy_days_20d: 3, sell_days_20d: 0, comparable_days_20d: 5 },
        "0050": { change_1d: 0, change_5d: 0, change_10d: null, change_20d: null, weight_change_5d: 0, status_1d: "unchanged", status_5d: "unchanged", streak_days: 0, buy_days_20d: 0, sell_days_20d: 0, comparable_days_20d: 5 },
      },
    },
  };

  assert.equal(resolveStockTrendWindow(payload), "5d");
  assert.equal(resolveStockTrendWindow(payload, "1d"), "1d");

  const rows5d = buildStockEtfFlowRows(payload, { window: "5d" });
  assert.deepEqual(rows5d.map((r) => r.etf_id), ["00981A", "00982A", "0050"]);
  assert.equal(rows5d[0].window_change_shares, 40_000);
  assert.equal(rows5d[0].window_weight_change_pct, 1.0);
  assert.equal(rows5d[1].window_status, "new_entry");
  assert.equal(rows5d[1].streak_days, 3);

  // Exits adapt to window (0 on 1d, 1 on 5d with last_held_date)
  assert.equal(buildStockEtfExitRows(payload, { window: "1d" }).length, 0);
  const exits5d = buildStockEtfExitRows(payload, { window: "5d" });
  assert.equal(exits5d.length, 1);
  assert.equal(exits5d[0].etf_id, "00983A");
  assert.equal(exits5d[0].last_held_date, "2026-12-26");

  // Type-filtered summaries (active vs passive)
  const active5d = getStockTrendWindowSummary(payload, "5d", { typeFilter: "active" });
  assert.equal(active5d.net_change_shares, 30_000);
  assert.equal(active5d.buying_etf_count, 2);
  assert.equal(active5d.selling_etf_count, 1);
  assert.equal(active5d.new_entry_count, 1);
  assert.equal(active5d.signal, "net_inflow");
  const passive5d = getStockTrendWindowSummary(payload, "5d", { typeFilter: "passive" });
  assert.equal(passive5d.net_change_shares, 0);
  assert.equal(passive5d.signal, "mixed");

  // Trend badge wording
  assert.equal(summarizeStockTrendBadge(payload, { window: "5d" }).label, "近 5 期偏多加碼");
  assert.equal(summarizeStockTrendBadge(payload, { window: "1d" }).label, "最新 1 期持股持平");
  assert.equal(summarizeStockTrendBadge(payload, { window: "20d" }).label, "近 20 期歷史不足");

  // Trend chart series projection
  const seriesAll = buildStockTrendSeries(payload, { typeFilter: "all" });
  assert.equal(seriesAll.hasEnoughPoints, true);
  assert.equal(seriesAll.periodNetChange, 30_000);
  assert.equal(seriesAll.buySessions, 1);
  assert.equal(seriesAll.flatSessions, 1);
  const seriesPassive = buildStockTrendSeries(payload, { typeFilter: "passive" });
  assert.equal(seriesPassive.periodNetChange, 0);
  assert.equal(seriesPassive.points[0].shares, 200_000);

  // Intersection carries selected-window delta
  const inter = buildStockEtfIntersection([payload], { window: "5d" });
  const h982 = inter.find((r) => r.etf_id === "00982A").holdings[0];
  assert.equal(h982.window_change_shares, 30_000);
  assert.equal(h982.window_status, "new_entry");
});


