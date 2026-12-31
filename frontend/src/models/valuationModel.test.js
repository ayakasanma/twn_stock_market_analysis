import assert from "node:assert/strict";
import test from "node:test";
import {
  EM_DASH,
  WATCHLIST_STORAGE_KEY,
  bandSourceLabel,
  buildDetailFromRow,
  buildFallbackScenarios,
  buildPeRiverChartModel,
  buildRevenueSparklineModel,
  buildValuationCompareItems,
  buildValuationCsv,
  buildValuationFreshness,
  buildValuationRouteQuery,
  compareValuationRows,
  computeFairPrice,
  computeMarkerPosition,
  computePriceMarkerLeft,
  computeRowPe,
  computeRowPs,
  computeTtmBounds,
  computeTtmVsForwardDeltaPct,
  computeUpsidePct,
  defaultSortDirection,
  describeQualityFlags,
  epsSourceLabel,
  extractValidPriceBounds,
  filterValuationRows,
  findNearestPointIndex,
  forecastConfidenceLabel,
  forecastMethodLabel,
  formatDynamicPrice,
  formatFixed,
  formatMarketCapBillion,
  formatMetricAnchorsList,
  formatMetricRange,
  formatPb,
  formatPe,
  formatPercent,
  formatPriceRange,
  formatPs,
  formatRawTwdBillion,
  formatRowFairRange,
  formatRowMultiple,
  formatSignedFixed,
  formatSignedPercent,
  formatTierRange,
  hasMeaningfulConsensus,
  isPbValuation,
  isPsValuation,
  isSafeHttpUrl,
  matchesValuationPreset,
  mergeValuationDetail,
  normalizeReviewQueuePayload,
  normalizeWatchlistStockId,
  parseMetricAnchors,
  parseNumberList,
  parseValuationRouteQuery,
  parseWatchlistStorage,
  priceDecimals,
  serializeWatchlistStorage,
  sortValuationRows,
  toggleCompareStock,
  valuationFinite,
  valuationMethodLabel,
  valuationStatusLabel,
} from "./valuationModel.js";

// ---------------------------------------------------------------------------
// Preserved Existing 5 Tests (100% backward-compatibility guard)
// ---------------------------------------------------------------------------

test("valuationFinite rejects null, empty, booleans, and non-finite values without zero coercion", () => {
  for (const value of [null, undefined, "", "  ", false, true, NaN, Infinity, {}, []]) {
    assert.equal(valuationFinite(value), null);
  }
  assert.equal(valuationFinite(0), 0);
  assert.equal(valuationFinite("12.5"), 12.5);
});

test("computeTtmBounds never turns null pe_quantiles into zero price bounds", () => {
  assert.deepEqual(computeTtmBounds(5.0, [null, null, null, null, null]), []);
  assert.deepEqual(computeTtmBounds(5.0, [10, null, 15, 20, 25]), []);
  assert.deepEqual(computeTtmBounds(null, [10, 12, 15, 18, 22]), []);
  assert.deepEqual(computeTtmBounds(4.0, [10, 12, 15, 18, 22]), [40, 48, 60, 72, 88]);
});

test("parseMetricAnchors rejects null boundaries instead of turning them into zero", () => {
  assert.deepEqual(parseMetricAnchors([null, 10, 12, 14, 16, 18], null), []);
  assert.deepEqual(parseMetricAnchors(null, [8, 10, 12, 14, 16, 18]), [8, 10, 12, 14, 16, 18]);
});

test("P/S rows are never given a PE ratio and keep fallback scenarios without forecast_eps", () => {
  const psRow = {
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    current_close: 45,
    forecast_eps: null,
    annual_eps_est: 2,
    price_b1: 20,
    price_b2: 30,
    price_b3: 40,
    price_b4: 50,
    price_b5: 60,
    tier: "偏高",
    anchor_values_json: "[1.0, 1.5, 2.0, 2.5, 3.0, 3.5]",
  };
  assert.equal(isPsValuation(psRow), true);
  assert.equal(computeRowPe(psRow), null);
  const scenarios = buildFallbackScenarios({ snapshot: psRow });
  assert.equal(scenarios.length, 1);
  assert.equal(scenarios[0].band_metric, "ps");
  assert.deepEqual(scenarios[0].price_bounds, [20, 30, 40, 50, 60]);
  assert.deepEqual(scenarios[0].metric_anchors, [1.0, 1.5, 2.0, 2.5, 3.0, 3.5]);
});

test("computeRowPe and computeTtmBounds reject Infinity overflow while preserving finite values", () => {
  assert.equal(computeRowPe({ current_close: 1e308, annual_eps_est: 1e-10 }), null);
  assert.deepEqual(computeTtmBounds(1e308, [10, 12, 14, 16, 18]), []);
  assert.deepEqual(computeTtmBounds(10, [10, 12, 14, 16, 1e308]), []);
  // Positive controls
  assert.equal(computeRowPe({ current_close: 1000, annual_eps_est: 50 }), 20);
  assert.deepEqual(computeTtmBounds(5, [10, 12, 14, 16, 18]), [50, 60, 70, 80, 90]);
});

// ---------------------------------------------------------------------------
// M5 Pure Unit Tests — V-UX-05: Dynamic Precision, Signed-Zero, Nulls & Marker
// ---------------------------------------------------------------------------

test("valuationFinite normalizes -0 to +0 and isPsValuation checks method='peer_ps'", () => {
  assert.equal(Object.is(valuationFinite(-0), 0), true);
  assert.equal(Object.is(valuationFinite("-0"), 0), true);
  assert.equal(isPsValuation({ method: "peer_ps" }), true);
  assert.equal(isPsValuation({ method: "own_pe" }), false);
  assert.deepEqual(parseNumberList("[1.2, null, 3.4]"), [1.2, 3.4]);
  assert.deepEqual(extractValidPriceBounds([10, null, "20", NaN]), [10, 20]);
});

test("Object.hasOwn-safe label lookups reject prototype keys and map all M2 enums", () => {
  for (const protoKey of ["toString", "constructor", "__proto__", "valueOf"]) {
    assert.equal(forecastMethodLabel(protoKey), EM_DASH);
    assert.equal(forecastConfidenceLabel(protoKey), EM_DASH);
    assert.equal(valuationStatusLabel(protoKey), "未知");
    assert.equal(valuationMethodLabel(protoKey), "估值資料狀態");
    assert.equal(bandSourceLabel(protoKey), EM_DASH);
  }
  assert.equal(forecastMethodLabel("downward_revenue_run_rate"), "營收轉弱下修");
  assert.equal(forecastMethodLabel("deteriorating_run_rate"), "獲利轉弱下修");
  assert.equal(forecastMethodLabel("analyst_consensus"), "法人共識");
  assert.equal(forecastConfidenceLabel(null), EM_DASH);
  assert.equal(epsSourceLabel("mops"), "MOPS 公開資訊觀測站");
  assert.equal(epsSourceLabel(null), EM_DASH);

  const flags = describeQualityFlags([
    "forward_consensus_vs_ttm_multiple",
    "earnings_deceleration",
    "earnings_deceleration",
    "future_custom_flag",
  ]);
  assert.equal(flags.length, 3);
  assert.equal(flags[0].tone, "info");
  assert.equal(flags[1].tone, "neg");
  assert.equal(flags[2].key, "future_custom_flag");
  assert.equal(flags[2].label, "future_custom_flag");
});

test("V-UX-05 dynamic rounding, collision guard, zero-signed-zero and em-dash null consistency", () => {
  assert.equal(priceDecimals(8.12), 2);
  assert.equal(priceDecimals(9.99), 2);
  assert.equal(priceDecimals(10.0), 1);
  assert.equal(priceDecimals(99.94), 1);
  assert.equal(priceDecimals(100.0), 0);
  assert.equal(priceDecimals(null), null);

  assert.equal(formatDynamicPrice(8.12), "8.12");
  assert.equal(formatDynamicPrice(9.99), "9.99");
  assert.equal(formatDynamicPrice(10.31), "10.3");
  assert.equal(formatDynamicPrice(100.4), "100");
  assert.equal(formatDynamicPrice(-0.001), "0.00");
  assert.equal(formatDynamicPrice(null), EM_DASH);

  // Low-price stock 7501 bounds: [8.12, 8.85, 9.58, 10.31, 11.04]
  const lowBounds = [8.12, 8.85, 9.58, 10.31, 11.04];
  assert.equal(formatTierRange(0, lowBounds), "≤ 8.12");
  assert.equal(formatTierRange(1, lowBounds), "8.12–8.85");
  assert.equal(formatTierRange(2, lowBounds), "8.85–9.58");
  assert.equal(formatTierRange(3, lowBounds), "9.58–10.3");
  assert.equal(formatTierRange(4, lowBounds), "10.3–11.0");
  assert.equal(formatTierRange(5, lowBounds), "> 11.0");

  // Precision collision escalation: 100.1–100.4 must NEVER collapse to "100–100"
  assert.equal(formatPriceRange(100.1, 100.4), "100.1–100.4");
  assert.equal(formatPriceRange(10.01, 10.04), "10.01–10.04");
  assert.equal(formatRowFairRange({ price_b2: 8.85, price_b3: 9.58 }), "8.85–9.58");
  assert.equal(formatRowFairRange({ price_b2: null, price_b3: 9.58 }), EM_DASH);

  // Metric range & null consistency (always em-dash, never ASCII "-")
  assert.equal(formatTierRange(2, [10, null, 20, 30, 40]), EM_DASH);
  assert.equal(formatMetricRange(0, [8, 10, 12, 15, 18, 22]), "≤ 10.0x");
  assert.equal(formatMetricRange(2, [8, 10, 12, 15, 18, 22]), "12.0–15.0x");
  assert.equal(formatMetricRange(5, [8, 10, 12, 15, 18, 22]), "> 22.0x");
  assert.equal(formatMetricRange(1, [8, 10]), EM_DASH);

  // Formatters: zero signed-zero, preserve genuine 0.00%, strict P/S never labeled PE
  assert.equal(formatFixed(-0.0001, 2), "0.00");
  assert.equal(formatPercent(0, 2), "0.00%");
  assert.equal(formatSignedPercent(-0.01, 1), "0.0%");
  assert.equal(formatSignedPercent(0, 1), "0.0%");
  assert.equal(formatSignedPercent(21.11, 1), "+21.1%");
  assert.equal(formatSignedPercent(-2.49, 1), "-2.5%");
  assert.equal(formatPe(18.47), "18.5x");
  assert.equal(formatPs(2.4), "2.4x P/S");
  assert.equal(formatPb(1.12), "1.12x");
  assert.equal(formatMarketCapBillion(1250.45, 1), "1250.5 億");
  assert.equal(formatRawTwdBillion(1_250_000_000, 1), "12.5 億");

  const psRow = { status: "ok_peer_ps", band_metric: "ps", current_ps: 2.4, current_pe: 18 };
  assert.equal(formatRowMultiple(psRow), "2.4x P/S");
  assert.equal(formatRowMultiple({ status: "ok_peer_ps", band_metric: "ps", current_ps: null }), "同業 P/S");
  assert.equal(computeRowPs(psRow), 2.4);
  assert.equal(computeFairPrice({ price_b2: 183, price_b3: 207 }), 195);
  assert.equal(Math.round(computeUpsidePct({ current_close: 150, price_b2: 183, price_b3: 207 }) * 100) / 100, 30);
  assert.equal(Math.round(computeTtmVsForwardDeltaPct({ ttm_eps: 10, forecast_eps: 12.5 }) * 10) / 10, 25);
});

test("V-UX-05 computeMarkerPosition handles sub-NT$1 spans with 1e-6 floor, segment-0 anchor, clamping & summaryText", () => {
  // Stock 7501: sub-NT$1 spans (0.73) — old Math.max(..., 1) distorted ratio!
  const bounds7501 = [8.12, 8.85, 9.58, 10.31, 11.04];
  const pos = computeMarkerPosition(9.45, bounds7501, { upsideToFairPct: -2.49 });
  assert.equal(pos.valid, true);
  assert.equal(pos.segmentIndex, 2);
  assert.equal(pos.tier, "合理");
  // Exact ratio in segment 2: (9.45 - 8.85) / (9.58 - 8.85) = 0.60 / 0.73 = 0.8219 -> 82%
  assert.equal(pos.segmentPct, 82);
  const expectedPct = Number((((2 + (9.45 - 8.85) / (9.58 - 8.85)) / 6) * 100).toFixed(2));
  assert.equal(pos.percent, expectedPct);
  assert.equal(computePriceMarkerLeft(9.45, bounds7501), expectedPct);
  assert.match(pos.summaryText, /目前 9\.45/);
  assert.match(pos.summaryText, /位於合理段 \(82%\)/);
  assert.match(pos.summaryText, /-2\.5%/);
  assert.ok(pos.summaryText.length <= 120);

  // Segment 0 with explicit priceAnchors[0]
  const seg0 = computeMarkerPosition(7.75, bounds7501, {
    priceAnchors: [7.39, 8.12, 8.85, 9.58, 10.31, 11.04],
  });
  assert.equal(seg0.valid, true);
  assert.equal(seg0.segmentIndex, 0);
  assert.equal(seg0.tier, "特價");
  assert.ok(seg0.segmentPct >= 48 && seg0.segmentPct <= 50);

  // Clamping at extreme low & extreme high
  const lowClamp = computeMarkerPosition(1.0, bounds7501);
  assert.equal(lowClamp.percent, 1.5);
  const highClamp = computeMarkerPosition(500.0, bounds7501);
  assert.equal(highClamp.percent, 98.5);
  assert.equal(highClamp.tier, "瘋狂");

  // Non-ascending or incomplete bounds rejected cleanly
  assert.equal(computeMarkerPosition(10, [10, 9, 12, 14, 16]).valid, false);
  assert.equal(computeMarkerPosition(null, bounds7501).valid, false);
});

// ---------------------------------------------------------------------------
// M5 Pure Unit Tests — V-UX-01: P/E River Chart & 12M Revenue Sparkline
// ---------------------------------------------------------------------------

test("V-UX-01 buildPeRiverChartModel sorts DESC history ascending, scales 6 bands by ttm_eps, and filters invalid EPS", () => {
  const detail = {
    snapshot: { status: "ok_own_pe", band_metric: "pe", anchor_values_json: "[10, 12, 15, 18, 22, 26]" },
    primary_valuation: { method: "own_pe", band_metric: "pe", metric_anchors: [10, 12, 15, 18, 22, 26] },
    // Arrives DESC from backend, with one negative ttm_eps and one null row mixed in
    pe_history: [
      { ym: "2026-06", close_avg: 220, ttm_eps: 11, pe: 20 },
      { ym: "2026-05", close_avg: 180, ttm_eps: -2, pe: null },
      { ym: "2026-04", close_avg: 165, ttm_eps: 10, pe: 16.5 },
      { ym: "2026-03", close_avg: 140, ttm_eps: 9, pe: 15.56 },
      { ym: "2026-02", close_avg: 110, ttm_eps: null, pe: null },
    ],
  };

  const river = buildPeRiverChartModel(detail, { mode: "river" });
  assert.equal(river.status, "ready");
  assert.equal(river.isPs, false);
  assert.equal(river.skippedCount, 2);
  assert.equal(river.points.length, 3);
  // Strictly ascending chronological order
  assert.deepEqual(river.points.map((p) => p.ym), ["2026-03", "2026-04", "2026-06"]);
  assert.equal(river.bands.length, 6);
  for (const band of river.bands) {
    assert.ok(band.fillPath.startsWith("M"));
    assert.ok(band.fillPath.endsWith("Z"));
    assert.ok(!band.fillPath.includes("NaN"));
  }
  assert.ok(river.pricePath.startsWith("M"));
  assert.ok(!river.pricePath.includes("NaN"));

  // Time-varying band boundaries scale with ttm_eps(t): b1 = 12 * ttm_eps
  assert.equal(river.points[0].bandBoundaries[0], 12 * 9);
  assert.equal(river.points[2].bandBoundaries[0], 12 * 11);

  // Nearest-point hit-testing
  assert.equal(findNearestPointIndex(river.points, river.points[1].x + 1), 1);
  assert.equal(findNearestPointIndex([], 100), -1);

  // PE trend mode
  const trend = buildPeRiverChartModel(detail, { mode: "pe_trend" });
  assert.equal(trend.status, "ready");
  assert.equal(trend.anchorLines.length, 5);
  assert.ok(trend.pePath.startsWith("M"));
  assert.ok(!trend.pePath.includes("NaN"));
});

test("V-UX-01 buildPeRiverChartModel enforces P/S exclusion, sparse-history guard, and missing-anchors guard", () => {
  const psModel = buildPeRiverChartModel({
    snapshot: { status: "ok_peer_ps", band_metric: "ps", valuation_method: "peer_ps" },
    pe_history: [
      { ym: "2026-05", close_avg: 50, ttm_eps: 2, pe: 25 },
      { ym: "2026-06", close_avg: 55, ttm_eps: 2, pe: 27.5 },
    ],
  });
  assert.equal(psModel.status, "ps_mode");
  assert.equal(psModel.isPs, true);
  assert.equal(psModel.bands.length, 0);

  const sparse = buildPeRiverChartModel({
    snapshot: { status: "ok_own_pe", band_metric: "pe", anchor_values_json: "[10, 12, 15, 18, 22, 26]" },
    pe_history: [{ ym: "2026-06", close_avg: 150, ttm_eps: 10, pe: 15 }],
  });
  assert.equal(sparse.status, "insufficient_history");
  assert.equal(sparse.validPointCount, 1);

  const noAnchors = buildPeRiverChartModel({
    snapshot: { status: "no_eps", band_metric: "pe", pe_q1: null, pe_q2: null },
    pe_history: [
      { ym: "2026-05", close_avg: 50, ttm_eps: 2, pe: 25 },
      { ym: "2026-06", close_avg: 55, ttm_eps: 2, pe: 27.5 },
    ],
  });
  assert.equal(noAnchors.status, "no_anchors");
});

test("V-UX-01 buildRevenueSparklineModel sorts DESC date rows ascending, handles null YoY, single bar, and empty state", () => {
  const descHistory = [
    { date: "2026-06-01", revenue: 210000, yoy_pct: 18.5 },
    { date: "2026-05-01", revenue: 195000, yoy_pct: -6.2 },
    { date: "2026-04-01", revenue: 180000, yoy_pct: null },
  ];
  const model = buildRevenueSparklineModel(descHistory);
  assert.equal(model.status, "ready");
  assert.deepEqual(model.bars.map((b) => b.ym), ["2026-04", "2026-05", "2026-06"]);
  assert.equal(model.bars[0].hasYoy, false);
  assert.equal(model.bars[1].tone, "negative");
  assert.equal(model.bars[2].tone, "positive");
  assert.ok(Number.isFinite(model.zeroY));
  assert.equal(model.latest.ym, "2026-06");

  // Single valid point renders without NaN/divide-by-zero
  const single = buildRevenueSparklineModel([{ date: "2026-06-01", revenue: 1000, yoy_pct: 12 }]);
  assert.equal(single.status, "ready");
  assert.equal(single.bars.length, 1);
  assert.ok(Number.isFinite(single.bars[0].x) && single.bars[0].width > 0);

  // All null YoY returns calm empty state
  const empty = buildRevenueSparklineModel([{ date: "2026-06-01", revenue: 1000, yoy_pct: null }]);
  assert.equal(empty.status, "empty");
  assert.equal(empty.bars.length, 0);
});

// ---------------------------------------------------------------------------
// M5 Pure Unit Tests — V-UX-06: Presets, Multi-Criteria Filter, Safe Sort, Watchlist & URL Sync
// ---------------------------------------------------------------------------

test("V-UX-06 screening presets, multi-criteria filtering, and P/S exclusion from PE bounds", () => {
  const rows = [
    {
      stock_id: "2330", name: "台積電", industry: "半導體業", precise_group: "晶圓代工",
      status: "ok_own_pe", band_metric: "pe", tier: "特價", tier_rank: 0, eps_grade: "S",
      current_close: 2415, current_pe: 18.47, upside_to_fair_pct: 21.11,
      revenue_avg_yoy: 18.0, dividend_yield: 1.85, has_consensus: true,
      forecast_method: "analyst_consensus", forecast_confidence: "medium",
    },
    {
      stock_id: "8358", name: "金居", industry: "電子零組件業", precise_group: "PCB上游-銅箔",
      status: "ok_own_pe", band_metric: "pe", tier: "特價", tier_rank: 0, eps_grade: "AA",
      current_close: 150, current_pe: 15.0, upside_to_fair_pct: 30.0,
      revenue_avg_yoy: 14.5, dividend_yield: 4.2, has_consensus: false,
      forecast_method: "ttm", forecast_confidence: "medium",
    },
    {
      stock_id: "3363", name: "上詮", industry: "通信網路業", precise_group: "光通訊-CPO",
      status: "ok_peer_ps", band_metric: "ps", valuation_method: "peer_ps", tier: "合理", tier_rank: 2, eps_grade: "無",
      current_close: 80, current_pe: null, current_ps: 2.4, upside_to_fair_pct: 5.0,
      revenue_avg_yoy: 30.0, dividend_yield: 0.0, has_consensus: false,
      forecast_method: "peer_ps", forecast_confidence: "low_medium",
    },
    {
      stock_id: "2881", name: "富邦金", industry: "金融保險", precise_group: "金控",
      status: "ok_own_pe", band_metric: "pe", tier: "便宜", tier_rank: 1, eps_grade: "A",
      current_close: 88, current_pe: 9.5, upside_to_fair_pct: 12.0,
      revenue_avg_yoy: 22.0, dividend_yield: 5.1, has_consensus: false,
      forecast_method: "ytd_annualized", forecast_confidence: "medium",
    },
  ];

  assert.equal(matchesValuationPreset(rows[0], "high_eps_cheap"), true);
  assert.equal(matchesValuationPreset(rows[0], "deep_discount"), true);
  assert.equal(matchesValuationPreset(rows[0], "growth_cheap"), true);
  assert.equal(matchesValuationPreset(rows[1], "growth_cheap"), false);
  assert.equal(matchesValuationPreset(rows[1], "high_yield_value"), true);
  assert.equal(matchesValuationPreset(rows[3], "high_yield_value"), true);
  assert.equal(matchesValuationPreset(rows[0], "consensus_covered"), true);
  assert.equal(matchesValuationPreset(rows[1], "my_watchlist", { watchlistIds: ["8358"] }), true);
  assert.equal(matchesValuationPreset(rows[0], "my_watchlist", { watchlistIds: ["8358"] }), false);

  // PE numeric filter excludes P/S row 3363 cleanly
  const peFiltered = filterValuationRows(rows, { peMin: "1", peMax: "20" });
  assert.deepEqual(peFiltered.map((r) => r.stock_id), ["2330", "8358", "2881"]);

  // Multi-criteria intersection
  const multi = filterValuationRows(rows, {
    industry: "半導體業",
    forecastMethod: "analyst_consensus",
    confidence: "medium",
    upsideMin: "20",
  });
  assert.deepEqual(multi.map((r) => r.stock_id), ["2330"]);
});

test("V-UX-06 Object.hasOwn safe sort rejects prototype keys and enforces NULLS LAST in both asc & desc", () => {
  const rows = [
    { stock_id: "3363", status: "ok_peer_ps", band_metric: "ps", current_pe: null, tier: "未知", tier_rank: 99, upside_to_fair_pct: null },
    { stock_id: "2330", status: "ok_own_pe", band_metric: "pe", current_pe: 18.5, tier: "特價", tier_rank: 0, upside_to_fair_pct: 21.1 },
    { stock_id: "8358", status: "ok_own_pe", band_metric: "pe", current_pe: 15.0, tier: "便宜", tier_rank: 1, upside_to_fair_pct: 30.0 },
  ];

  // Prototype keys never throw or invoke Object.prototype methods
  for (const dangerousKey of ["constructor", "toString", "__proto__"]) {
    const sorted = sortValuationRows(rows, dangerousKey, "asc");
    assert.deepEqual(sorted.map((r) => r.stock_id), ["2330", "8358", "3363"]);
  }

  // NULLS LAST in BOTH asc and desc for current_pe, upside_to_fair_pct, and tier_rank ("未知")
  assert.deepEqual(sortValuationRows(rows, "current_pe", "asc").map((r) => r.stock_id), ["8358", "2330", "3363"]);
  assert.deepEqual(sortValuationRows(rows, "current_pe", "desc").map((r) => r.stock_id), ["2330", "8358", "3363"]);
  assert.deepEqual(sortValuationRows(rows, "tier_rank", "asc").map((r) => r.stock_id), ["2330", "8358", "3363"]);
  assert.deepEqual(sortValuationRows(rows, "tier_rank", "desc").map((r) => r.stock_id), ["8358", "2330", "3363"]);
  assert.deepEqual(sortValuationRows(rows, "upside_to_fair_pct", "desc").map((r) => r.stock_id), ["8358", "2330", "3363"]);
  assert.deepEqual(sortValuationRows(rows, "upside_to_fair_pct", "asc").map((r) => r.stock_id), ["2330", "8358", "3363"]);
  assert.equal(defaultSortDirection("upside_to_fair_pct"), "desc");
  assert.equal(defaultSortDirection("current_pe"), "asc");
  assert.equal(typeof compareValuationRows(rows[0], rows[1], "stock_id", "asc"), "number");
});

test("V-UX-06 URL query sync round-trip preserves foreign params, omits defaults, and caps compare to 5", () => {
  const built = buildValuationRouteQuery(
    {
      stockId: "8358",
      preset: "high_eps_cheap",
      tier: "特價",
      industry: "半導體業",
      preciseGroup: "晶圓代工",
      grade: "S",
      status: "ok_own_pe",
      forecastMethod: "analyst_consensus",
      confidence: "medium",
      peMin: "8",
      peMax: "25",
      upsideMin: "10",
      sort: "upside_to_fair_pct",
      dir: "desc",
      cols: "full",
      compare: ["2330", "8358", "2330", "2881", "2882", "7501", "7101"],
    },
    { oci_browser_smoke: "1", stock_id: "2330" },
  );
  assert.equal(built.query.oci_browser_smoke, "1");
  assert.equal(built.query.stock_id, "8358");
  assert.equal(built.query.preset, "high_eps_cheap");
  assert.equal(built.query.compare, "2330,8358,2881,2882,7501");

  const parsed = parseValuationRouteQuery(built.query);
  assert.equal(parsed.stockId, "8358");
  assert.equal(parsed.preset, "high_eps_cheap");
  assert.equal(parsed.cols, "full");
  assert.deepEqual(parsed.compare, ["2330", "8358", "2881", "2882", "7501"]);

  // Re-building from parsed state produces identical signature (loop-free)
  const rebuilt = buildValuationRouteQuery(parsed, built.query);
  assert.equal(rebuilt.signature, built.signature);

  // Defaults are omitted cleanly
  const clean = buildValuationRouteQuery({ sort: "tier_rank", dir: "asc", preset: "ALL", tier: "ALL", cols: "compact" }, {});
  assert.deepEqual(clean.query, {});
});

test("V-UX-06 watchlist storage parity with Watchlist.vue chip_strategy_watchlist_v1 format", () => {
  assert.equal(WATCHLIST_STORAGE_KEY, "chip_strategy_watchlist_v1");
  assert.deepEqual(parseWatchlistStorage('[{"stock_id":"8358"},{"stock_id":"2330"},"8358"]'), ["8358", "2330"]);
  assert.deepEqual(parseWatchlistStorage("not-json"), []);
  assert.equal(serializeWatchlistStorage(["8358", "2330", "8358"]), '[{"stock_id":"8358"},{"stock_id":"2330"}]');
});

test("V-UX-03 & V-UX-04 buildValuationFreshness, buildDetailFromRow & mergeValuationDetail protect against empty fallback", () => {
  const freshness = buildValuationFreshness("2026-06-30", {
    as_of: "2026-06-30",
    incremental_updates: { kline: { as_of: "2026-07-03" } },
  });
  assert.equal(freshness.hasKlineLag, true);
  assert.equal(freshness.manifestKlineDate, "2026-07-03");
  assert.match(freshness.lagNotice, /2026-07-03/);
  assert.match(freshness.lagNotice, /2026-06-30/);

  const row = {
    stock_id: "2330",
    name: "台積電",
    as_of: "2026-06-30",
    current_close: 2415,
    tier: "特價",
    status: "ok_own_pe",
    band_metric: "pe",
    valuation_method: "own_pe",
    forecast_eps: 130.72,
    ttm_eps: 75.08,
    price_b1: 2542.5,
    price_b2: 2797.41,
    price_b3: 3052.31,
    price_b4: 3307.22,
    price_b5: 3562.12,
    fair_price: 2924.86,
    upside_to_fair_pct: 21.11,
    pb_ratio: 6.8,
    dividend_yield: 1.85,
    latest_eps_quarter: "2026Q1",
    eps_quarters_count: 20,
    eps_source: "mops",
    quality_flags: ["forward_consensus_vs_ttm_multiple"],
  };
  const seeded = buildDetailFromRow(row, { recent_quarters: [{ date: "2026-03-31", year: 2026, quarter: 1, eps: 20.5 }] });
  assert.equal(seeded.fair_price, 2924.86);
  assert.equal(seeded.upside_to_fair_pct, 21.11);
  assert.equal(seeded.estimates.latest_quarter_eps, 20.5);
  assert.deepEqual(seeded.quality_flags, ["forward_consensus_vs_ttm_multiple"]);

  // Empty static fallback payload MUST NOT wipe hydrated snapshot metrics!
  const fallbackPayload = { stock_id: "2330", snapshot: {}, estimates: {}, pe_history: [], revenue_history: [] };
  const merged = mergeValuationDetail(seeded, fallbackPayload);
  assert.equal(merged.snapshot.current_close, 2415);
  assert.equal(merged.fair_price, 2924.86);
  assert.deepEqual(merged.quality_flags, ["forward_consensus_vs_ttm_multiple"]);
});

// ---------------------------------------------------------------------------
// M5 Pure Unit Tests — V-UX-07: Compare Tray, UTF-8 BOM CSV & Review Queue
// ---------------------------------------------------------------------------

test("V-UX-07 toggleCompareStock enforces dedup and max-5 cap, and buildValuationCompareItems excludes PE on P/S", () => {
  let state = toggleCompareStock([], "2330");
  assert.deepEqual(state.ids, ["2330"]);
  assert.equal(state.added, true);
  state = toggleCompareStock(state.ids, "2330");
  assert.deepEqual(state.ids, []);
  assert.equal(state.removed, true);

  const full = toggleCompareStock(["2330", "8358", "3363", "2881", "2882"], "7501");
  assert.equal(full.limitReached, true);
  assert.equal(full.ids.length, 5);

  const { items, highlights } = buildValuationCompareItems(
    [
      { stock_id: "8358", name: "金居", status: "ok_own_pe", band_metric: "pe", current_close: 150, current_pe: 15, upside_to_fair_pct: 30, dividend_yield: 4.2, revenue_avg_yoy: 14.5 },
      { stock_id: "3363", name: "上詮", status: "ok_peer_ps", band_metric: "ps", current_close: 80, current_pe: 99, current_ps: 2.4, pe_percentile: 50, upside_to_fair_pct: 5, dividend_yield: 0, revenue_avg_yoy: 30 },
    ],
    ["8358", "3363"],
  );
  assert.equal(items.length, 2);
  assert.equal(items[1].isPs, true);
  assert.equal(items[1].current_pe, null);
  assert.equal(items[1].pe_percentile, null);
  assert.equal(items[1].multiple_label, "2.4x P/S");
  assert.equal(highlights.bestUpsideId, "8358");
  assert.equal(highlights.lowestPeId, "8358");
  assert.equal(highlights.highestRevYoyId, "3363");
});

test("V-UX-07 buildValuationCsv emits UTF-8 BOM, RFC-4180 quoting/newlines, clean nulls, and P/S vs PE exclusion", () => {
  const csv = buildValuationCsv([
    {
      stock_id: "2330",
      name: '台積電, "旗艦"\n代工',
      industry: "半導體業",
      precise_group: "晶圓代工",
      current_close: 2415,
      tier: "特價",
      price_b2: 2797.41,
      price_b3: 3052.31,
      fair_price: 2924.86,
      upside_to_fair_pct: 21.11,
      current_pe: 18.47,
      current_ps: null,
      pb_ratio: 6.8,
      dividend_yield: 1.85,
      annual_eps_est: 130.72,
      ttm_eps: 75.08,
      eps_grade: "S",
      revenue_avg_yoy: -0.0,
      pe_percentile: 45.2,
      market_cap_billion: 62600.5,
      status: "ok_own_pe",
      forecast_method: "analyst_consensus",
      forecast_confidence: "medium",
      latest_eps_quarter: "2026Q1",
      quality_flags: ["forward_consensus_vs_ttm_multiple"],
      as_of: "2026-06-30",
    },
    {
      stock_id: "3363",
      name: "上詮",
      industry: "通信網路業",
      precise_group: "光通訊-CPO",
      current_close: 80,
      tier: "合理",
      status: "ok_peer_ps",
      band_metric: "ps",
      current_pe: 99,
      current_ps: 2.4,
      pe_percentile: 88,
      pb_ratio: NaN,
      dividend_yield: null,
      annual_eps_est: -0.88,
      as_of: "2026-06-30",
    },
  ]);

  assert.equal(csv.startsWith("\uFEFF"), true);
  assert.ok(csv.includes("\r\n"));
  assert.ok(csv.includes('"台積電, ""旗艦""\n代工"'));
  assert.ok(!csv.includes("NaN"));
  assert.ok(!csv.includes("Infinity"));
  assert.ok(!csv.includes("null"));
  assert.ok(!csv.includes("-0.00"));

  // Verify P/S row leaves PE column empty and fills P/S column
  const lines = csv.slice(1).trimEnd().split("\r\n");
  const psLine = lines[lines.length - 1];
  const cols = psLine.split(",");
  // Header indices: 0=代碼, 9=本益比(PE), 10=股價營收比(P/S), 17=PE百分位(%)
  assert.equal(cols[0], "3363");
  assert.equal(cols[9], "");
  assert.equal(cols[10], "2.40");
  assert.equal(cols[17], "");
});

test("V-UX-07 isSafeHttpUrl blocks dangerous schemes and normalizeReviewQueuePayload is fail-soft", () => {
  assert.equal(isSafeHttpUrl("https://example.com/report/1"), true);
  assert.equal(isSafeHttpUrl("http://news.example.org/a?b=1"), true);
  for (const bad of ["javascript:alert(1)", "data:text/html,hi", "vbscript:x", "file:///etc/passwd", "//evil.com", "/relative", "", null]) {
    assert.equal(isSafeHttpUrl(bad), false);
  }

  assert.deepEqual(normalizeReviewQueuePayload(null), { generatedAt: "", count: 0, items: [] });
  const normalized = normalizeReviewQueuePayload({
    generated_at: "2026-06-30T10:00:00+08:00",
    count: 2,
    items: [
      {
        estimate_id: 101,
        stock_id: "8358",
        target_year: 2026,
        eps: 11.2,
        institution: "示範研究機構",
        source_url: "https://example.com/8358",
        source_title: "金居法說更新",
        published_at: "2026-06-28",
      },
      {
        estimate_id: 102,
        stock_id: "2330",
        target_year: 2027,
        eps: 135,
        institution: "惡意連結測試",
        source_url: "javascript:alert(1)",
        source_title: "unsafe",
      },
    ],
  });
  assert.equal(normalized.count, 2);
  assert.equal(normalized.items[0].sourceUrl, "https://example.com/8358");
  assert.equal(normalized.items[1].sourceUrl, null);
});

// ---------------------------------------------------------------------------
// Iteration 2 Regression Tests (Challenger 1 & Reviewer 1/2 Hardening)
// ---------------------------------------------------------------------------

test("R2-A1 cross-threshold rounding, numeric range collision escalation, integer index guard, and formatSignedFixed", () => {
  // Post-rounding decimal alignment across 10 and 100 boundaries
  assert.equal(priceDecimals(9.996), 1);
  assert.equal(priceDecimals(99.96), 0);
  assert.equal(formatDynamicPrice(9.996), "10.0");
  assert.equal(formatDynamicPrice(99.96), "100");
  assert.equal(formatDynamicPrice(9.99), "9.99");
  assert.equal(formatDynamicPrice(8.12), "8.12");
  assert.equal(formatDynamicPrice(10.31), "10.3");
  assert.equal(formatDynamicPrice(99.94), "99.9");
  assert.equal(formatDynamicPrice(100.0), "100");
  assert.equal(formatDynamicPrice(1050.4), "1050");

  // Numeric equality collision escalation across boundaries & ultra-tight ranges
  for (const [lo, hi] of [
    [9.996, 10.0],
    [9.996, 10.04],
    [99.96, 100.0],
    [99.96, 100.4],
    [99.99, 100.01],
    [0.0001, 0.0002],
    [100.0001, 100.0002],
  ]) {
    const out = formatPriceRange(lo, hi);
    const [leftStr, rightStr] = out.split("–");
    assert.notEqual(Number(leftStr), Number(rightStr), `Range ${lo}..${hi} must not collide: ${out}`);
  }
  assert.equal(formatPriceRange(9.996, 10.0), "9.996–10.000");
  assert.equal(formatPriceRange(9.996, 10.04), "10.00–10.04");
  assert.equal(formatPriceRange(99.96, 100.0), "99.96–100.00");
  assert.equal(formatPriceRange(99.96, 100.4), "100.0–100.4");
  assert.equal(formatPriceRange(99.99, 100.01), "99.99–100.01");
  assert.equal(formatPriceRange(0.0001, 0.0002), "0.0001–0.0002");
  assert.equal(formatPriceRange(100.0001, 100.0002), "100.0001–100.0002");

  // formatTierRange and CSV inherit non-colliding ranges
  const crossBounds = [9.996, 10.04, 99.96, 100.4, 200];
  assert.equal(formatTierRange(1, crossBounds), "10.00–10.04");
  assert.equal(formatTierRange(3, crossBounds), "100.0–100.4");
  const csvLine = buildValuationCsv([{ stock_id: "2330", price_b2: 99.96, price_b3: 100.0 }]).split("\r\n")[1];
  assert.equal(csvLine.split(",")[8], "99.96–100.00");

  // formatMetricRange escalates tight P/S anchors instead of collapsing to 0.9–0.9x
  const tightAnchors = [0.82, 0.84, 0.86, 0.88, 0.90, 0.92];
  assert.equal(formatMetricRange(2, tightAnchors), "0.86–0.88x");
  assert.equal(formatMetricRange(3, tightAnchors), "0.88–0.90x");
  assert.equal(formatMetricRange(4, tightAnchors), "0.90–0.92x");

  // Non-integer / invalid indices never throw in formatTierRange or formatMetricRange
  for (const badIndex of [true, false, 1.5, "2", null, undefined, -1, 6, NaN]) {
    assert.equal(formatTierRange(badIndex, [10, 20, 30, 40, 50]), EM_DASH);
    assert.equal(formatMetricRange(badIndex, [8, 10, 12, 15, 18, 22]), EM_DASH);
  }

  // formatSignedFixed: null safety, zero-rounding without sign, positive/negative signs
  assert.equal(formatSignedFixed(null, 2), EM_DASH);
  assert.equal(formatSignedFixed(undefined, 2), EM_DASH);
  assert.equal(formatSignedFixed(NaN, 2), EM_DASH);
  assert.equal(formatSignedFixed(0, 2), "0.00");
  assert.equal(formatSignedFixed(-0, 2), "0.00");
  assert.equal(formatSignedFixed(-0.001, 2), "0.00");
  assert.equal(formatSignedFixed(1.25, 2), "+1.25");
  assert.equal(formatSignedFixed(-0.25, 2), "-0.25");
});

test("R2-A2 null options/filters/context/state never throw and findNearestPointIndex skips null/NaN points", () => {
  const bounds = [8.12, 8.85, 9.58, 10.31, 11.04];
  assert.equal(computeMarkerPosition(9.45, bounds, null).valid, true);
  assert.equal(computeMarkerPosition(7.0, bounds, null).valid, true);
  assert.equal(buildPeRiverChartModel({ snapshot: {} }, null).status, "no_anchors");
  assert.equal(buildRevenueSparklineModel([], null).status, "empty");
  assert.deepEqual(filterValuationRows([{ stock_id: "2330" }], null, null).length, 1);
  assert.equal(matchesValuationPreset({ stock_id: "2330" }, "my_watchlist", null), false);
  assert.deepEqual(filterValuationRows([{ stock_id: "2330" }], { preset: "my_watchlist" }, null), []);
  assert.deepEqual(buildValuationRouteQuery(null, null), { query: {}, signature: "" });
  assert.equal(parseValuationRouteQuery(null).sort, "tier_rank");

  // Alternate-scenario priceAnchors affect segment-0 floor accurately
  const seg0Alt = computeMarkerPosition(150, [180, 200, 220, 240, 260], {
    priceAnchors: [160, 180, 200, 220, 240, 260],
  });
  assert.equal(seg0Alt.valid, true);
  assert.equal(seg0Alt.segmentIndex, 0);
  assert.equal(seg0Alt.segmentPct, 0);
  assert.equal(seg0Alt.percent, 1.5);

  // findNearestPointIndex skips null/non-object/NaN x entries
  assert.equal(findNearestPointIndex([null, { x: 100 }], 95), 1);
  assert.equal(findNearestPointIndex([{ x: NaN }, { x: 100 }], 95), 1);
  assert.equal(findNearestPointIndex([null, { x: NaN }], 95), -1);
  assert.equal(findNearestPointIndex([{ x: 100 }], NaN), -1);
});

test("R2-A3 Vue Router array compare flattening, prototype-safe route query, and defaultSortDirection when dir omitted", () => {
  assert.deepEqual(parseValuationRouteQuery({ compare: ["2330", "8358"] }).compare, ["2330", "8358"]);
  assert.deepEqual(
    parseValuationRouteQuery({ compare: ["2330,2881", "8358", "2882", "7501", "7101"] }).compare,
    ["2330", "2881", "8358", "2882", "7501"],
  );

  // Prototype pollution blocked when copying foreign keys from JSON-parsed query
  const maliciousQuery = JSON.parse('{"__proto__":{"polluted":"yes"},"constructor":"bad","prototype":"bad","ok":"1"}');
  const built = buildValuationRouteQuery({}, maliciousQuery);
  assert.equal(built.query.polluted, undefined);
  assert.equal(Object.hasOwn(built.query, "__proto__"), false);
  assert.equal(Object.hasOwn(built.query, "constructor"), false);
  assert.equal(Object.hasOwn(built.query, "prototype"), false);
  assert.equal(built.query.ok, "1");

  // Default sort direction used when dir omitted or invalid
  const upsideDefault = buildValuationRouteQuery({ sort: "upside_to_fair_pct" }, {});
  assert.deepEqual(upsideDefault.query, { sort: "upside_to_fair_pct", dir: "desc" });
  const peDefault = buildValuationRouteQuery({ sort: "current_pe", dir: "bogus" }, {});
  assert.deepEqual(peDefault.query, { sort: "current_pe", dir: "asc" });
});

test("R2-A4 River Chart & Revenue Sparkline geometry, calendar validation, overflow guards, and >=12px Y-tick spacing", () => {
  // Positive tiny sparkline bar must extend strictly UPWARD from zeroY (y + height === zeroY)
  const tinyPos = buildRevenueSparklineModel([
    { ym: "2026-05", revenue: 100, yoy_pct: 0.01 },
    { ym: "2026-06", revenue: 200, yoy_pct: 500 },
  ]);
  assert.equal(tinyPos.status, "ready");
  assert.equal(tinyPos.bars[0].tone, "positive");
  assert.equal(Number((tinyPos.bars[0].y + tinyPos.bars[0].height).toFixed(2)), tinyPos.zeroY);
  assert.ok(tinyPos.bars[0].y < tinyPos.zeroY);

  // Y-axis tick spacing >= 12px and zero duplicate labels across all-positive, all-negative, all-zero, mixed
  for (const series of [
    [{ ym: "2026-04", yoy_pct: 20 }, { ym: "2026-05", yoy_pct: 25 }, { ym: "2026-06", yoy_pct: 30 }],
    [{ ym: "2026-04", yoy_pct: -20 }, { ym: "2026-05", yoy_pct: -30 }],
    [{ ym: "2026-04", yoy_pct: 0 }, { ym: "2026-05", yoy_pct: -0 }, { ym: "2026-06", yoy_pct: 0 }],
    [{ ym: "2026-04", yoy_pct: 30 }, { ym: "2026-05", yoy_pct: -20 }],
  ]) {
    const model = buildRevenueSparklineModel(series);
    assert.equal(model.status, "ready");
    const labels = model.yTicks.map((t) => t.label);
    assert.equal(new Set(labels).size, labels.length, `Duplicate sparkline yTicks: ${labels.join(",")}`);
    assert.ok(labels.includes("0%"));
    for (let i = 1; i < model.yTicks.length; i += 1) {
      assert.ok(
        Math.abs(model.yTicks[i].y - model.yTicks[i - 1].y) >= 12,
        `Sparkline yTicks too close: ${JSON.stringify(model.yTicks)}`,
      );
    }
  }

  // Extreme YoY overflow (1.6e308) and invalid pad produce strictly finite coordinates
  const extremeSpark = buildRevenueSparklineModel(
    [
      { ym: "2026-05", revenue: 100, yoy_pct: 1.6e308 },
      { ym: "2026-06", revenue: 200, yoy_pct: 1.6e308 },
    ],
    { pad: { left: "x", top: NaN } },
  );
  assert.equal(extremeSpark.status, "ready");
  assert.ok(Number.isFinite(extremeSpark.zeroY));
  assert.ok(Number.isFinite(extremeSpark.avgYoy));
  for (const bar of extremeSpark.bars) {
    assert.ok(Number.isFinite(bar.x) && Number.isFinite(bar.y) && Number.isFinite(bar.height));
  }

  // Impossible calendar months rejected in both sparkline and river chart
  const badMonthsSpark = buildRevenueSparklineModel([
    { ym: "2026-00", revenue: 100, yoy_pct: 10 },
    { ym: "2026-13", revenue: 100, yoy_pct: 12 },
    { ym: "2026-99", revenue: 100, yoy_pct: 15 },
  ]);
  assert.equal(badMonthsSpark.status, "empty");

  // Explicit pe >= 200 must be skipped (never silently replaced with close_avg/ttm_eps)
  const outlierRiver = buildPeRiverChartModel({
    snapshot: { status: "ok_own_pe", band_metric: "pe", anchor_values_json: "[10, 12, 15, 18, 22, 26]" },
    pe_history: [
      { ym: "2026-00", close_avg: 150, ttm_eps: 10, pe: 15 },
      { ym: "2026-13", close_avg: 150, ttm_eps: 10, pe: 15 },
      { ym: "2026-04", close_avg: 150, ttm_eps: 10, pe: 15 },
      { ym: "2026-05", close_avg: 150, ttm_eps: 10, pe: 250 },
      { ym: "2026-06", close_avg: 160, ttm_eps: 10, pe: 16 },
    ],
  }, { pad: { left: NaN, top: Infinity } });
  assert.equal(outlierRiver.status, "ready");
  assert.equal(outlierRiver.validPointCount, 2);
  assert.equal(outlierRiver.skippedCount, 3);
  assert.deepEqual(outlierRiver.points.map((p) => p.ym), ["2026-04", "2026-06"]);
  assert.ok(!outlierRiver.pricePath.includes("NaN") && !outlierRiver.pricePath.includes("Infinity"));

  // River chart overflow safety (ttm_eps 1e307 & anchor a6 overflow) and flat P/S detection
  const overflowRiver = buildPeRiverChartModel({
    snapshot: { status: "ok_own_pe", band_metric: "pe", anchor_values_json: "[10, 12, 15, 18, 22, 26]" },
    pe_history: [
      { ym: "2026-05", close_avg: 150, ttm_eps: 1e307, pe: 15 },
      { ym: "2026-06", close_avg: 160, ttm_eps: 1e307, pe: 16 },
    ],
  }, { mode: "river" });
  assert.equal(overflowRiver.status, "insufficient_history");
  assert.equal(overflowRiver.pricePath, "");

  const overflowAnchors = buildPeRiverChartModel({
    snapshot: { status: "ok_own_pe", band_metric: "pe" },
    primary_valuation: { metric_anchors: [1e307, 2e307, 3e307, 4e307, 5e307, 1.5e308] },
    pe_history: [
      { ym: "2026-05", close_avg: 150, ttm_eps: 10, pe: 15 },
      { ym: "2026-06", close_avg: 160, ttm_eps: 10, pe: 16 },
    ],
  }, { mode: "pe_trend" });
  assert.equal(overflowAnchors.status, "no_anchors");

  const flatPsRiver = buildPeRiverChartModel({
    status: "ok_peer_ps",
    band_metric: "ps",
    pe_quantiles: [10, 12, 15, 18, 22],
    pe_history: [
      { ym: "2026-05", close_avg: 50, ttm_eps: 2, pe: 25 },
      { ym: "2026-06", close_avg: 55, ttm_eps: 2, pe: 27.5 },
    ],
  });
  assert.equal(flatPsRiver.status, "ps_mode");
  assert.equal(flatPsRiver.isPs, true);
});

test("R2-A5 mergeValuationDetail fresh recompute, has_consensus/catalyst preservation, current_pe sanitize, P/S hygiene & EPS fallbacks", () => {
  // computeRowPe & computeTtmVsForwardDeltaPct fall through empty string / NaN cleanly
  assert.equal(computeRowPe({ current_close: 100, annual_eps_est: "", forecast_eps: 5 }), 20);
  assert.equal(computeRowPe({ current_close: 100, annual_eps_est: NaN, forecast_eps: 5 }), 20);
  assert.equal(computeTtmVsForwardDeltaPct({ ttm_eps: "", ttm: 10, forecast_eps: 12 }), 20);
  assert.equal(computeFairPrice({ price_b2: 200, price_b3: 100 }), null);

  // buildFallbackScenarios respects primary_valuation P/S and annual_eps_est fallback
  const psFallback = buildFallbackScenarios({
    primary_valuation: { band_metric: "ps", method: "peer_ps" },
    snapshot: { current_close: 80, forecast_eps: 5, price_b1: 50, price_b2: 65, price_b3: 85, price_b4: 105, price_b5: 130 },
  });
  assert.equal(psFallback[0].band_metric, "ps");
  assert.equal(psFallback[0].current_pe, null);

  const annualEstFallback = buildFallbackScenarios({
    snapshot: { current_close: 100, annual_eps_est: 5, price_b1: 50, price_b2: 65, price_b3: 85, price_b4: 105, price_b5: 130 },
  });
  assert.equal(annualEstFallback.length, 1);
  assert.equal(annualEstFallback[0].eps, 5);
  assert.equal(annualEstFallback[0].current_pe, 20);

  // Fresh fair_price / upside_to_fair_pct recompute & has_consensus/catalyst preservation & NaN/0 current_pe sanitize
  const seeded = buildDetailFromRow({
    stock_id: "2330",
    current_close: 100,
    price_b2: 120,
    price_b3: 140,
    fair_price: 130,
    upside_to_fair_pct: 30,
    has_consensus: true,
    has_catalyst: true,
    status: "ok_own_pe",
    band_metric: "pe",
  });
  const merged = mergeValuationDetail(seeded, {
    stock_id: "2330",
    snapshot: {
      current_close: 200,
      price_b2: 200,
      price_b3: 240,
      annual_eps_est: 10,
      current_pe: NaN,
      status: "ok_own_pe",
      band_metric: "pe",
    },
  });
  assert.equal(merged.fair_price, 220);
  assert.equal(Math.round(merged.upside_to_fair_pct * 100) / 100, 10);
  assert.equal(merged.snapshot.current_pe, 20);
  assert.equal(merged.has_consensus, true);
  assert.equal(merged.has_catalyst, true);

  const mergedZeroPe = mergeValuationDetail(seeded, {
    stock_id: "2330",
    snapshot: { current_close: 200, annual_eps_est: 10, current_pe: 0, status: "ok_own_pe", band_metric: "pe" },
  });
  assert.equal(mergedZeroPe.snapshot.current_pe, 20);

  // P/S scrubbing in buildDetailFromRow and mergeValuationDetail + P/S -> PE transition
  const poisonedPs = {
    stock_id: "3363",
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    current_close: 80,
    current_pe: 42,
    pe_percentile: 40,
    peer_pe_percentile: 55,
    pe_q1: 10,
    pe_q2: 12,
    pe_q3: 15,
    pe_q4: 18,
    pe_q5: 22,
  };
  const psSeeded = buildDetailFromRow(poisonedPs);
  assert.equal(psSeeded.snapshot.current_pe, null);
  assert.equal(psSeeded.snapshot.pe_percentile, null);
  assert.equal(psSeeded.snapshot.pe_q1, null);
  assert.equal(psSeeded.peer_pe_percentile, null);
  assert.deepEqual(psSeeded.pe_quantiles, []);

  const psMergedNullSeed = mergeValuationDetail(null, {
    stock_id: "3363",
    peer_pe_percentile: 55,
    pe_quantiles: [10, 12, 15, 18, 22],
    snapshot: poisonedPs,
  });
  assert.equal(psMergedNullSeed.snapshot.pe_percentile, null);
  assert.equal(psMergedNullSeed.peer_pe_percentile, null);
  assert.deepEqual(psMergedNullSeed.pe_quantiles, []);

  // P/S -> PE transition clears stale band_metric: "ps"
  const transitionedToPe = mergeValuationDetail(psSeeded, {
    stock_id: "3363",
    snapshot: { status: "ok_own_pe", valuation_method: "own_pe", current_close: 100, annual_eps_est: 5 },
  });
  assert.equal(isPsValuation(transitionedToPe.snapshot), false);
  assert.equal(transitionedToPe.snapshot.current_pe, 20);
  assert.equal(transitionedToPe.primary_valuation.band_metric, "pe");
});

test("R2-A6 strict normalizeWatchlistStockId, stock_id NULLS LAST, compare cap, isSafeHttpUrl, and Object.create(null) safety", () => {
  assert.equal(normalizeWatchlistStockId("  2330 "), "2330");
  assert.equal(normalizeWatchlistStockId("00981a"), "00981A");
  assert.equal(normalizeWatchlistStockId(2330), "2330");
  for (const hostile of [{}, true, false, [], "<script>alert(1)</script>", Object.create(null), NaN, -5, 1.5, "__proto__"]) {
    assert.equal(normalizeWatchlistStockId(hostile), "");
  }
  assert.deepEqual(
    parseWatchlistStorage('[{"stock_id":{}}, {"stock_id":true}, {"stock_id":false}, {"stock_id":"  2330  "}, "2330", "8358"]'),
    ["2330", "8358"],
  );

  // sortValuationRows("stock_id") puts null/undefined/empty rows LAST in both asc & desc
  const messyRows = [null, { stock_id: "8358" }, undefined, { stock_id: "" }, { stock_id: "2330" }];
  assert.deepEqual(
    sortValuationRows(messyRows, "stock_id", "asc").slice(0, 2).map((r) => r?.stock_id),
    ["2330", "8358"],
  );
  assert.deepEqual(
    sortValuationRows(messyRows, "stock_id", "desc").slice(0, 2).map((r) => r?.stock_id),
    ["8358", "2330"],
  );

  // buildValuationCompareItems enforces MAX_COMPARE_STOCKS (5)
  const sixRows = ["2330", "8358", "2881", "2882", "7501", "7101"].map((id) => ({
    stock_id: id,
    name: `Stock ${id}`,
    current_close: 100,
  }));
  const compared = buildValuationCompareItems(sixRows, ["2330", "8358", "2881", "2882", "7501", "7101"]);
  assert.equal(compared.items.length, 5);
  assert.deepEqual(compared.items.map((i) => i.stock_id), ["2330", "8358", "2881", "2882", "7501"]);

  // isSafeHttpUrl rejects schemeless http:evil.com and https:evil.com
  assert.equal(isSafeHttpUrl("http:evil.com"), false);
  assert.equal(isSafeHttpUrl("https:evil.com"), false);
  assert.equal(isSafeHttpUrl("https://safe.example.com/a"), true);

  // Object.create(null) never throws in describeQualityFlags or buildValuationCsv
  const nullProto = Object.create(null);
  assert.deepEqual(describeQualityFlags([nullProto, "earnings_deceleration"]).map((f) => f.key), ["earnings_deceleration"]);
  const csvWithNullProto = buildValuationCsv([{ stock_id: "2330", name: nullProto, quality_flags: [nullProto] }]);
  assert.equal(csvWithNullProto.startsWith("\uFEFF"), true);
});

// ---------------------------------------------------------------------------
// Iteration 3 Regression Tests (Challenger 1 R2 Blocking & Secondary Hardening)
// ---------------------------------------------------------------------------

test("R3-F1 mergeValuationDetail rebuilds primary_valuation & peer_basis across P/S <-> PE transitions and anchor updates", () => {
  // Counterexample 1: P/S -> PE transition must rebuild anchors, price_anchors, price_boundaries & peer_basis
  const psSeeded = buildDetailFromRow({
    stock_id: "3363",
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    band_source: "industry",
    peer_count: 12,
    current_close: 80,
    current_ps: 2.4,
    anchor_values_json: "[1.0, 1.5, 2.0, 2.5, 3.0, 3.5]",
    price_anchors_json: "[15, 20, 30, 40, 50, 60]",
    price_b1: 20,
    price_b2: 30,
    price_b3: 40,
    price_b4: 50,
    price_b5: 60,
  });
  const psToPe = mergeValuationDetail(psSeeded, {
    stock_id: "3363",
    snapshot: {
      status: "ok_own_pe",
      valuation_method: "own_pe",
      band_metric: "pe",
      band_source: "own_history",
      current_close: 100,
      annual_eps_est: 5,
      anchor_values_json: "[10, 12, 15, 18, 22, 26]",
      price_anchors_json: "[50, 60, 75, 90, 110, 130]",
      price_b1: 60,
      price_b2: 75,
      price_b3: 90,
      price_b4: 110,
      price_b5: 130,
    },
    pe_history: [
      { ym: "2026-05", close_avg: 95, ttm_eps: 5, pe: 19 },
      { ym: "2026-06", close_avg: 100, ttm_eps: 5, pe: 20 },
    ],
  });
  assert.equal(psToPe.primary_valuation.status, "ok_own_pe");
  assert.equal(psToPe.primary_valuation.method, "own_pe");
  assert.equal(psToPe.primary_valuation.band_metric, "pe");
  assert.deepEqual(psToPe.primary_valuation.metric_anchors, [10, 12, 15, 18, 22, 26]);
  assert.deepEqual(psToPe.primary_valuation.price_anchors, [50, 60, 75, 90, 110, 130]);
  assert.deepEqual(psToPe.primary_valuation.price_boundaries, [60, 75, 90, 110, 130]);
  assert.equal(psToPe.peer_basis.metric, "pe");
  assert.equal(psToPe.peer_basis.source, "own_history");
  assert.deepEqual(buildPeRiverChartModel(psToPe).anchors, [10, 12, 15, 18, 22, 26]);

  // P/S -> PE transition WITHOUT new anchors must scrub stale P/S anchors cleanly
  const psToPeNoAnchors = mergeValuationDetail(psSeeded, {
    stock_id: "3363",
    snapshot: { status: "ok_own_pe", valuation_method: "own_pe", band_metric: "pe", current_close: 100, annual_eps_est: 5 },
    pe_history: [
      { ym: "2026-05", close_avg: 95, ttm_eps: 5, pe: 19 },
      { ym: "2026-06", close_avg: 100, ttm_eps: 5, pe: 20 },
    ],
  });
  assert.deepEqual(psToPeNoAnchors.primary_valuation.metric_anchors, []);
  assert.deepEqual(psToPeNoAnchors.primary_valuation.price_anchors, []);
  assert.equal(buildPeRiverChartModel(psToPeNoAnchors).status, "no_anchors");

  // Counterexample 2: PE -> P/S transition must rebuild primary_valuation & peer_basis as P/S
  const peSeeded = buildDetailFromRow({
    stock_id: "3363",
    status: "ok_own_pe",
    band_metric: "pe",
    valuation_method: "own_pe",
    current_close: 100,
    annual_eps_est: 5,
    current_pe: 20,
    anchor_values_json: "[8, 10, 12, 15, 18, 22]",
    price_anchors_json: "[40, 50, 60, 75, 90, 110]",
    pe_q1: 10,
    pe_q2: 12,
    pe_q3: 15,
    pe_q4: 18,
    pe_q5: 22,
  });
  const peToPs = mergeValuationDetail(peSeeded, {
    stock_id: "3363",
    snapshot: {
      status: "ok_peer_ps",
      band_metric: "ps",
      valuation_method: "peer_ps",
      band_source: "precise_group",
      peer_count: 8,
      current_close: 80,
      current_ps: 2.4,
      anchor_values_json: "[1.0, 1.5, 2.0, 2.5, 3.0, 3.5]",
      price_anchors_json: "[15, 20, 30, 40, 50, 60]",
    },
  });
  assert.equal(peToPs.primary_valuation.band_metric, "ps");
  assert.equal(peToPs.primary_valuation.method, "peer_ps");
  assert.equal(peToPs.primary_valuation.status, "ok_peer_ps");
  assert.deepEqual(peToPs.primary_valuation.metric_anchors, [1.0, 1.5, 2.0, 2.5, 3.0, 3.5]);
  assert.deepEqual(peToPs.primary_valuation.price_anchors, [15, 20, 30, 40, 50, 60]);
  assert.equal(valuationMethodLabel(peToPs.primary_valuation || peToPs.snapshot), "同業 P/S 替代估值");
  assert.equal(peToPs.peer_basis.metric, "ps");
  assert.equal(peToPs.peer_basis.sample_count, 8);
  assert.deepEqual(peToPs.pe_quantiles, []);
  assert.equal(peToPs.snapshot.current_pe, null);

  // Same-mode PE -> PE anchor update without payload.primary_valuation also rebuilds primary_valuation
  const peUpdatedAnchors = mergeValuationDetail(peSeeded, {
    stock_id: "3363",
    snapshot: {
      anchor_values_json: "[10, 12, 15, 18, 22, 26]",
      price_anchors_json: "[50, 60, 75, 90, 110, 130]",
      tier: "便宜",
    },
  });
  assert.deepEqual(peUpdatedAnchors.primary_valuation.metric_anchors, [10, 12, 15, 18, 22, 26]);
  assert.deepEqual(peUpdatedAnchors.primary_valuation.price_anchors, [50, 60, 75, 90, 110, 130]);
  assert.equal(peUpdatedAnchors.primary_valuation.tier, "便宜");

  // Null rowDetail synthesizes primary_valuation & peer_basis when snapshot is non-empty
  const nullSeeded = mergeValuationDetail(null, {
    stock_id: "2330",
    snapshot: {
      status: "ok_own_pe",
      band_metric: "pe",
      valuation_method: "own_pe",
      band_source: "own_history",
      anchor_values_json: "[10, 12, 15, 18, 22, 26]",
      price_b1: 60,
      price_b2: 75,
      price_b3: 90,
      price_b4: 110,
      price_b5: 130,
      current_close: 100,
    },
  });
  assert.equal(nullSeeded.primary_valuation.band_metric, "pe");
  assert.equal(nullSeeded.primary_valuation.method, "own_pe");
  assert.deepEqual(nullSeeded.primary_valuation.metric_anchors, [10, 12, 15, 18, 22, 26]);
  assert.equal(nullSeeded.peer_basis.metric, "pe");
});

test("R3-F2 empty or undefined pe_quantiles never shadows valid snapshot.pe_q1..pe_q5", () => {
  const peHistory = [
    { ym: "2026-05", close_avg: 150, ttm_eps: 10, pe: 15 },
    { ym: "2026-06", close_avg: 160, ttm_eps: 10, pe: 16 },
  ];

  // Counterexample 1: mergeValuationDetail(null, payload) extracts pe_quantiles from snapshot.pe_q1..pe_q5
  const fromNullSeed = mergeValuationDetail(null, {
    stock_id: "2330",
    snapshot: {
      status: "ok_own_pe",
      band_metric: "pe",
      pe_q1: 10,
      pe_q2: 12,
      pe_q3: 15,
      pe_q4: 18,
      pe_q5: 22,
      current_close: 150,
      annual_eps_est: 10,
    },
    pe_history: peHistory,
  });
  assert.deepEqual(fromNullSeed.pe_quantiles, [10, 12, 15, 18, 22]);
  assert.equal(buildPeRiverChartModel(fromNullSeed).status, "ready");
  assert.deepEqual(computeTtmBounds(10, fromNullSeed.pe_quantiles), [100, 120, 150, 180, 220]);

  // Counterexample 2: buildDetailFromRow lacking pe_q1..pe_q5 emits [] (never [undefined x5]) and merges snapshot pe_q1..pe_q5
  const seededNoQ = buildDetailFromRow({
    stock_id: "2330",
    status: "ok_own_pe",
    band_metric: "pe",
    current_close: 150,
  });
  assert.deepEqual(seededNoQ.pe_quantiles, []);
  const mergedWithQ = mergeValuationDetail(seededNoQ, {
    stock_id: "2330",
    snapshot: {
      status: "ok_own_pe",
      band_metric: "pe",
      pe_q1: 10,
      pe_q2: 12,
      pe_q3: 15,
      pe_q4: 18,
      pe_q5: 22,
    },
    pe_history: peHistory,
  });
  assert.deepEqual(mergedWithQ.pe_quantiles, [10, 12, 15, 18, 22]);
  assert.deepEqual(computeTtmBounds(10, mergedWithQ.pe_quantiles), [100, 120, 150, 180, 220]);
  assert.equal(buildPeRiverChartModel(mergedWithQ).status, "ready");

  // Counterexample 3: empty pe_quantiles: [] on direct detail falls back to snapshot.pe_q1..pe_q5
  const directModel = buildPeRiverChartModel({
    snapshot: { status: "ok_own_pe", pe_q1: 10, pe_q2: 12, pe_q3: 15, pe_q4: 18, pe_q5: 22 },
    pe_quantiles: [],
    pe_history: peHistory,
  });
  assert.equal(directModel.status, "ready");
  assert.deepEqual(directModel.anchors, [8, 10, 12, 15, 18, 22]);
});

test("R3-F3 boolean stock_id/query coercion blocked, nested compare arrays flattened, array currentQuery rejected, and boolean stock_id sorted NULLS LAST", () => {
  // Query parser never turns boolean into "TRUE" / "FALSE"
  assert.equal(parseValuationRouteQuery({ stock_id: true }).stockId, "");
  assert.equal(parseValuationRouteQuery({ stock_id: false }).stockId, "");
  assert.deepEqual(parseValuationRouteQuery({ compare: [true, false, "2330"] }).compare, ["2330"]);

  // Nested compare arrays recursively flattened, comma-split, deduplicated, and capped at 5
  assert.deepEqual(
    parseValuationRouteQuery({ compare: [["2330", "8358"], ["2881,2882"]] }).compare,
    ["2330", "8358", "2881", "2882"],
  );
  assert.deepEqual(
    parseValuationRouteQuery({ compare: [[["2330", true, {}]], ["8358,2881", "2882", "7501", "7101"]] }).compare,
    ["2330", "8358", "2881", "2882", "7501"],
  );

  // Boolean stock_id rows sort NULLS LAST in BOTH asc and desc
  const rowsWithBoolIds = [
    { stock_id: true },
    { stock_id: false },
    { stock_id: "2330" },
    { stock_id: "8358" },
  ];
  assert.deepEqual(
    sortValuationRows(rowsWithBoolIds, "stock_id", "desc").slice(0, 2).map((r) => r.stock_id),
    ["8358", "2330"],
  );
  assert.deepEqual(
    sortValuationRows(rowsWithBoolIds, "stock_id", "asc").slice(0, 2).map((r) => r.stock_id),
    ["2330", "8358"],
  );

  // Array currentQuery never leaks {"0": "a", "1": "b"} into built route query
  assert.deepEqual(buildValuationRouteQuery({ stockId: "2330" }, ["a", "b"]).query, { stock_id: "2330" });
  assert.equal(parseValuationRouteQuery(["2330"]).stockId, "");
});

test("R3-F4 mergeValuationDetail consensus emptiness guard, positive-only top-level overrides, fair_price-only upside recompute, and primitive rowDetail guard", () => {
  // Counterexample 1: empty consensus object must produce has_consensus: false
  const noConsSeed = buildDetailFromRow({ stock_id: "2330", has_consensus: false, status: "ok_own_pe", band_metric: "pe" });
  const mergedEmptyCons = mergeValuationDetail(noConsSeed, {
    stock_id: "2330",
    snapshot: { current_close: 100 },
    consensus: { source_count: 0, median_eps: null },
  });
  assert.equal(mergedEmptyCons.has_consensus, false);

  // Secondary #6: rowDetail === null derives has_consensus & has_catalyst cleanly
  const nullDerived = mergeValuationDetail(null, {
    stock_id: "2330",
    snapshot: { current_close: 100, status: "ok_own_pe", band_metric: "pe" },
    consensus: { source_count: 3, median_eps: 50 },
    catalyst_scenarios: [{ scenario_id: "c1" }],
  });
  assert.equal(nullDerived.has_consensus, true);
  assert.equal(nullDerived.has_catalyst, true);
  const nullEmptyDerived = mergeValuationDetail(null, {
    stock_id: "2330",
    snapshot: { current_close: 100 },
    consensus: { source_count: 0, median_eps: null },
    catalyst_scenarios: [],
  });
  assert.equal(nullEmptyDerived.has_consensus, false);
  assert.equal(nullEmptyDerived.has_catalyst, false);

  // Counterexample 2: non-positive top-level fair_price / current_ps never overwrite valid positive snapshot metrics
  const seeded = buildDetailFromRow({
    stock_id: "2330",
    current_close: 100,
    price_b2: 120,
    price_b3: 140,
    fair_price: 130,
    upside_to_fair_pct: 30,
    status: "ok_own_pe",
    band_metric: "pe",
  });
  const mergedNonPos = mergeValuationDetail(seeded, {
    stock_id: "2330",
    fair_price: 0,
    current_ps: -3,
    snapshot: {
      current_close: 200,
      price_b2: 200,
      price_b3: 240,
      current_ps: 2.5,
      status: "ok_own_pe",
      band_metric: "pe",
    },
  });
  assert.equal(mergedNonPos.fair_price, 220);
  assert.equal(mergedNonPos.current_ps, 2.5);

  const nullNonPos = mergeValuationDetail(null, {
    stock_id: "2330",
    fair_price: -50,
    current_ps: 0,
    snapshot: {
      current_close: 200,
      price_b2: 200,
      price_b3: 240,
      current_ps: 2.5,
      status: "ok_own_pe",
      band_metric: "pe",
    },
  });
  assert.equal(nullNonPos.fair_price, 220);
  assert.equal(nullNonPos.current_ps, 2.5);

  // Counterexample 3: primitive / array rowDetail never spreads string indices or leaves pe_history undefined
  const fromStrSeed = mergeValuationDetail("str", {
    stock_id: "2330",
    snapshot: { current_close: 100, price_b2: 120, price_b3: 140, status: "ok_own_pe", band_metric: "pe" },
  });
  assert.equal(Object.hasOwn(fromStrSeed, "0"), false);
  assert.equal(fromStrSeed.fair_price, 130);
  assert.deepEqual(fromStrSeed.pe_history, []);

  const fromNumSeed = mergeValuationDetail(42, { stock_id: "2330", snapshot: {} });
  assert.deepEqual(fromNumSeed.pe_history, []);

  // Counterexample 4: updating snapshot.fair_price alone recomputes upside_to_fair_pct cleanly
  const fairOnlyUpdated = mergeValuationDetail(seeded, {
    stock_id: "2330",
    snapshot: { fair_price: 150 },
  });
  assert.equal(fairOnlyUpdated.fair_price, 150);
  assert.equal(Math.round(fairOnlyUpdated.upside_to_fair_pct * 100) / 100, 50);
});

test("R3-F5 toggleCompareStock sanitizes hostile maxItems without throwing or bypassing/wiping cap", () => {
  const nullProto = Object.create(null);
  assert.deepEqual(toggleCompareStock(["2330"], "8358", nullProto), {
    ids: ["2330", "8358"],
    added: true,
    removed: false,
    limitReached: false,
  });
  assert.deepEqual(toggleCompareStock(["2330"], "8358", null), {
    ids: ["2330", "8358"],
    added: true,
    removed: false,
    limitReached: false,
  });
  assert.deepEqual(toggleCompareStock(["2330", "8358", "2881", "2882", "7501"], "7101", NaN), {
    ids: ["2330", "8358", "2881", "2882", "7501"],
    added: false,
    removed: false,
    limitReached: true,
  });
  assert.deepEqual(toggleCompareStock(["2330", "8358"], "2881", -2), {
    ids: ["2330", "8358", "2881"],
    added: true,
    removed: false,
    limitReached: false,
  });
  assert.deepEqual(toggleCompareStock(["2330", "8358"], "2881", Infinity), {
    ids: ["2330", "8358", "2881"],
    added: true,
    removed: false,
    limitReached: false,
  });
  assert.deepEqual(toggleCompareStock(["2330", "8358"], "2881", 2), {
    ids: ["2330", "8358"],
    added: false,
    removed: false,
    limitReached: true,
  });
});

test("R3-S1..S5 secondary hardening: non-ascending activeScenario fallback, ultra-low P/S metric range, trimmed/normalized filters, compare IDs, and sparkline ym fallback", () => {
  // Secondary #1: non-ascending activeScenario.metric_anchors falls back to valid detail.primary_valuation.metric_anchors
  const riverWithBadScenario = buildPeRiverChartModel(
    {
      snapshot: { status: "ok_own_pe", band_metric: "pe" },
      primary_valuation: { metric_anchors: [10, 12, 15, 18, 22, 26] },
      pe_history: [
        { ym: "2026-05", close_avg: 150, ttm_eps: 10, pe: 15 },
        { ym: "2026-06", close_avg: 160, ttm_eps: 10, pe: 16 },
      ],
    },
    { activeScenario: { metric_anchors: [10, 12, 12, 18, 22, 26] } },
  );
  assert.equal(riverWithBadScenario.status, "ready");
  assert.deepEqual(riverWithBadScenario.anchors, [10, 12, 15, 18, 22, 26]);

  // Secondary #2: ultra-low P/S anchors escalate precision consistently across all 6 columns
  const ultraLowPs = [0.01, 0.02, 0.03, 0.04, 0.05, 0.06];
  assert.equal(formatMetricRange(0, ultraLowPs), "≤ 0.02x");
  assert.equal(formatMetricRange(1, ultraLowPs), "0.02–0.03x");
  assert.equal(formatMetricRange(2, ultraLowPs), "0.03–0.04x");
  assert.equal(formatMetricRange(3, ultraLowPs), "0.04–0.05x");
  assert.equal(formatMetricRange(4, ultraLowPs), "0.05–0.06x");
  assert.equal(formatMetricRange(5, ultraLowPs), "> 0.06x");

  // Secondary #3: filterValuationRows trims industry/preciseGroup and normalizes watchlist IDs case-insensitively
  const alphaRows = [{ stock_id: "00981A", industry: "半導體業", precise_group: "晶圓代工" }];
  assert.equal(
    filterValuationRows(alphaRows, { industry: " 半導體業 ", preciseGroup: " 晶圓代工 " }).length,
    1,
  );
  assert.equal(
    filterValuationRows(alphaRows, { preset: "my_watchlist" }, { watchlistIds: ["00981a"] }).length,
    1,
  );
  assert.equal(
    filterValuationRows(alphaRows, { preset: "my_watchlist" }, { watchlistSet: new Set([" 00981a "]) }).length,
    1,
  );

  // Secondary #4: buildValuationCompareItems emits normalized stock_id on items and highlights
  const comp = buildValuationCompareItems(
    [
      { stock_id: " 00981a ", name: "示範股A", status: "ok_own_pe", band_metric: "pe", current_close: 100, current_pe: 12, upside_to_fair_pct: 25, dividend_yield: 5, revenue_avg_yoy: 20 },
      { stock_id: "2330", name: "台積電", status: "ok_own_pe", band_metric: "pe", current_close: 200, current_pe: 18, upside_to_fair_pct: 10, dividend_yield: 2, revenue_avg_yoy: 15 },
    ],
    ["00981A", "2330"],
  );
  assert.equal(comp.items[0].stock_id, "00981A");
  assert.equal(comp.highlights.bestUpsideId, "00981A");
  assert.equal(comp.highlights.lowestPeId, "00981A");
  assert.equal(comp.highlights.highestYieldId, "00981A");
  assert.equal(comp.highlights.highestRevYoyId, "00981A");

  // Secondary #5: buildRevenueSparklineModel falls through truthy non-string item.ym to item.date
  const sparkFallback = buildRevenueSparklineModel([
    { ym: Object.create(null), date: "2026-06-01", revenue: 100, yoy_pct: 12 },
  ]);
  assert.equal(sparkFallback.status, "ready");
  assert.equal(sparkFallback.bars.length, 1);
  assert.equal(sparkFallback.bars[0].ym, "2026-06");
});

// ---------------------------------------------------------------------------
// Iteration 4 Regression Tests (Challenger 1 R3 + Challenger 2 R3 Counterexamples)
// ---------------------------------------------------------------------------

test("R4-F1 real-backend ok_own_pe -> no_eps clears stale pe_quantiles, peer_pe_percentile & quality_flags without breaking R2-F2", () => {
  const seeded = buildDetailFromRow({
    stock_id: "3363",
    status: "ok_own_pe",
    valuation_method: "own_pe",
    band_metric: "pe",
    band_source: "own_history",
    tier: "合理",
    current_close: 100,
    annual_eps_est: 5,
    ttm_eps: 4.5,
    current_pe: 20,
    pe_percentile: 52,
    peer_pe_percentile: 40,
    anchor_values_json: "[10, 12, 15, 18, 22, 26]",
    price_b1: 60,
    price_b2: 75,
    price_b3: 90,
    price_b4: 110,
    price_b5: 130,
    pe_q1: 12,
    pe_q2: 15,
    pe_q3: 18,
    pe_q4: 22,
    pe_q5: 26,
    quality_flags: ["forward_consensus_vs_ttm_multiple"],
  });

  const realNoEpsPayload = {
    stock_id: "3363",
    name: "測試股",
    as_of: "2026-06-30",
    fair_price: null,
    upside_to_fair_pct: null,
    current_ps: null,
    peer_pe_percentile: null,
    has_consensus: false,
    has_catalyst: false,
    quality_flags: [],
    snapshot: {
      stock_id: "3363",
      status: "no_eps",
      status_reason: "缺 EPS",
      valuation_method: null,
      band_metric: null,
      tier: "未知",
      current_close: 50,
      annual_eps_est: null,
      ttm_eps: 2.0,
      current_pe: null,
      current_ps: null,
      pe_percentile: null,
      peer_pe_percentile: null,
      anchor_values_json: null,
      price_anchors_json: null,
      price_b1: null,
      price_b2: null,
      price_b3: null,
      price_b4: null,
      price_b5: null,
      pe_q1: null,
      pe_q2: null,
      pe_q3: null,
      pe_q4: null,
      pe_q5: null,
      fair_price: null,
      upside_to_fair_pct: null,
      peer_count: 0,
      quality_flags: [],
    },
    primary_valuation: {
      status: "no_eps",
      reason: "缺 EPS",
      method: null,
      band_metric: null,
      band_source: null,
      tier: "未知",
      metric_anchors: [],
      price_anchors: [],
      price_boundaries: [],
      peer_count: 0,
    },
    peer_basis: { source: null, sample_count: 0, metric: null, precise_group: "", industry: "" },
    pe_quantiles: [null, null, null, null, null],
    pe_history: [
      { ym: "2025-11", close_avg: 95, ttm_eps: 4.5, pe: 21.1 },
      { ym: "2025-12", close_avg: 100, ttm_eps: 4.5, pe: 22.2 },
    ],
    revenue_history: [],
    scenario_valuations: [],
    consensus: null,
    catalyst_scenarios: [],
  };

  const merged = mergeValuationDetail(seeded, realNoEpsPayload);
  assert.deepEqual(merged.pe_quantiles, []);
  assert.deepEqual(computeTtmBounds(2.0, merged.pe_quantiles), []);
  assert.equal(buildPeRiverChartModel(merged).status, "no_anchors");
  assert.equal(merged.peer_pe_percentile, null);
  assert.equal(merged.snapshot.peer_pe_percentile, null);
  assert.deepEqual(merged.quality_flags, []);
  assert.deepEqual(merged.snapshot.quality_flags, []);
  assert.equal(merged.fair_price, null);
  assert.equal(merged.upside_to_fair_pct, null);

  // Same-mode explicit empty quality_flags and null peer_pe_percentile must also clear stale values
  const clearedSameMode = mergeValuationDetail(seeded, {
    stock_id: "3363",
    quality_flags: [],
    peer_pe_percentile: null,
    snapshot: { status: "ok_own_pe", current_close: 105 },
  });
  assert.deepEqual(clearedSameMode.quality_flags, []);
  assert.deepEqual(clearedSameMode.snapshot.quality_flags, []);
  assert.equal(clearedSameMode.peer_pe_percentile, null);
  // Preserves seeded pe_quantiles when payload did not touch pe_q1..pe_q5 / pe_quantiles
  assert.deepEqual(clearedSameMode.pe_quantiles, [12, 15, 18, 22, 26]);
});

test("R4-F2 non-OK statuses never fabricate own_pe/pe and ok_peer_ps -> no_eps scrubs stale P/S anchors & fair_price", () => {
  for (const nonOk of ["no_eps", "no_shares", "no_price", "insufficient_peers"]) {
    const mNull = mergeValuationDetail(null, {
      stock_id: "9999",
      snapshot: { status: nonOk, current_close: 50, status_reason: "資料不足" },
    });
    assert.equal(mNull.primary_valuation.status, nonOk);
    assert.equal(mNull.primary_valuation.method, null);
    assert.equal(mNull.primary_valuation.band_metric, null);
    assert.deepEqual(mNull.primary_valuation.metric_anchors, []);
    assert.deepEqual(mNull.primary_valuation.price_boundaries, []);
    assert.equal(valuationMethodLabel(mNull.primary_valuation), "估值資料狀態");
    assert.equal(mNull.fair_price, null);
    assert.equal(mNull.upside_to_fair_pct, null);
  }

  // Seeded no_eps merged with partial no_eps update must NOT regress method to own_pe
  const seededNoEps = buildDetailFromRow({ stock_id: "9999", status: "no_eps", current_close: 50 });
  assert.equal(valuationMethodLabel(seededNoEps.primary_valuation), "估值資料狀態");
  const mSeeded = mergeValuationDetail(seededNoEps, {
    stock_id: "9999",
    snapshot: { status: "no_eps", current_close: 55 },
  });
  assert.equal(mSeeded.primary_valuation.method, null);
  assert.equal(mSeeded.primary_valuation.band_metric, null);
  assert.equal(valuationMethodLabel(mSeeded.primary_valuation), "估值資料狀態");

  // ok_peer_ps -> no_eps partial transition must scrub stale P/S method, anchors, bounds & fair_price
  const psSeeded = buildDetailFromRow({
    stock_id: "3363",
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    current_close: 80,
    current_ps: 2.4,
    anchor_values_json: "[1, 1.5, 2, 2.5, 3, 3.5]",
    price_b1: 20,
    price_b2: 30,
    price_b3: 40,
    price_b4: 50,
    price_b5: 60,
  });
  const mPsToNoEps = mergeValuationDetail(psSeeded, {
    stock_id: "3363",
    snapshot: { status: "no_eps", current_close: 80, status_reason: "缺乏資料" },
  });
  assert.equal(mPsToNoEps.primary_valuation.status, "no_eps");
  assert.equal(mPsToNoEps.primary_valuation.method, null);
  assert.equal(mPsToNoEps.primary_valuation.band_metric, null);
  assert.deepEqual(mPsToNoEps.primary_valuation.metric_anchors, []);
  assert.deepEqual(mPsToNoEps.primary_valuation.price_boundaries, []);
  assert.equal(valuationMethodLabel(mPsToNoEps.primary_valuation), "估值資料狀態");
  assert.equal(mPsToNoEps.fair_price, null);
  assert.equal(mPsToNoEps.upside_to_fair_pct, null);
  assert.equal(isPsValuation(mPsToNoEps), false);
  assert.equal(isPsValuation(mPsToNoEps.snapshot), false);

  // ok_peer_pe without explicit valuation_method infers peer_pe cleanly
  const peerPe = mergeValuationDetail(null, {
    stock_id: "8358",
    snapshot: { status: "ok_peer_pe", current_close: 100, annual_eps_est: 5 },
  });
  assert.equal(peerPe.primary_valuation.method, "peer_pe");
  assert.equal(peerPe.primary_valuation.band_metric, "pe");
});

test("R4-F3 top-level P/S <-> PE and non-OK scrubbing in mergeValuationDetail prevents river-chart ps_mode breakage & PE leakage", () => {
  // P/S -> PE transition when rowDetail carries top-level P/S keys
  const psPrior = mergeValuationDetail(null, {
    stock_id: "3363",
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    snapshot: {
      status: "ok_peer_ps",
      band_metric: "ps",
      valuation_method: "peer_ps",
      current_close: 80,
      current_ps: 2.4,
    },
  });
  const peMerged = mergeValuationDetail(psPrior, {
    stock_id: "3363",
    snapshot: {
      status: "ok_own_pe",
      valuation_method: "own_pe",
      band_metric: "pe",
      current_close: 100,
      annual_eps_est: 5,
      anchor_values_json: "[10, 12, 15, 18, 22, 26]",
      price_anchors_json: "[50, 60, 75, 90, 110, 130]",
      price_b1: 60,
      price_b2: 75,
      price_b3: 90,
      price_b4: 110,
      price_b5: 130,
    },
    pe_history: [
      { ym: "2026-05", close_avg: 95, ttm_eps: 5, pe: 19 },
      { ym: "2026-06", close_avg: 100, ttm_eps: 5, pe: 20 },
    ],
  });
  assert.equal(isPsValuation(peMerged), false);
  assert.equal(buildPeRiverChartModel(peMerged).status, "ready");
  assert.equal(buildFallbackScenarios(peMerged)[0].band_metric, "pe");

  // Top-level PE leakage scrubbed on BOTH null-seeded and seeded P/S merges
  const psLeak = mergeValuationDetail(null, {
    stock_id: "3363",
    current_pe: 99,
    pe_percentile: 88,
    snapshot: {
      status: "ok_peer_ps",
      band_metric: "ps",
      valuation_method: "peer_ps",
      current_close: 80,
      current_ps: 2.4,
    },
  });
  assert.equal(psLeak.current_pe, null);
  assert.equal(psLeak.pe_percentile, null);

  const pePrior = mergeValuationDetail(null, {
    stock_id: "3363",
    status: "ok_own_pe",
    band_metric: "pe",
    valuation_method: "own_pe",
    current_pe: 25,
    pe_percentile: 70,
    snapshot: { status: "ok_own_pe", band_metric: "pe", valuation_method: "own_pe", current_close: 100, annual_eps_est: 4 },
  });
  const peToPsLeak = mergeValuationDetail(pePrior, {
    stock_id: "3363",
    current_pe: 99,
    pe_percentile: 88,
    snapshot: {
      status: "ok_peer_ps",
      band_metric: "ps",
      valuation_method: "peer_ps",
      current_close: 80,
      current_ps: 2.4,
      price_b1: 20,
      price_b2: 30,
      price_b3: 40,
      price_b4: 50,
      price_b5: 60,
    },
  });
  assert.equal(peToPsLeak.current_pe, null);
  assert.equal(peToPsLeak.pe_percentile, null);
  assert.equal(buildPeRiverChartModel(peToPsLeak).status, "ps_mode");
  assert.equal(buildFallbackScenarios(peToPsLeak)[0].band_metric, "ps");
});

test("R4-LIVE sentinel stock ID rejection, PE quantile anchor fallback on primary_valuation, and empty consensus normalization", () => {
  // R3-LIVE-1: Reserved sentinel URL strings rejected; real TW stocks, ETFs & global tickers preserved
  for (const sentinel of ["true", "TRUE", " True ", "false", "FALSE", "null", "NULL", "undefined", "NaN", "Infinity", "none", "NONE"]) {
    assert.equal(normalizeWatchlistStockId(sentinel), "");
  }
  for (const valid of ["2330", "8358", "00981A", "0050", "NVDA", "AAPL", "TSM"]) {
    assert.equal(normalizeWatchlistStockId(valid), valid);
  }
  const parsedSentinelQuery = parseValuationRouteQuery({
    stock_id: "true",
    compare: ["true", "false", "null", "undefined", "nan", "infinity", "2330"],
  });
  assert.equal(parsedSentinelQuery.stockId, "");
  assert.deepEqual(parsedSentinelQuery.compare, ["2330"]);

  // R3-LIVE-2: PE quantile fallback populates primary_valuation.metric_anchors when anchor_values_json is empty/missing
  const psSeeded9921 = buildDetailFromRow({
    stock_id: "9921",
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    current_close: 80,
    current_ps: 2.4,
  });
  const merged9921 = mergeValuationDetail(psSeeded9921, {
    stock_id: "9921",
    pe_quantiles: [],
    snapshot: {
      status: "ok_own_pe",
      valuation_method: "own_pe",
      band_metric: "pe",
      current_close: 150,
      annual_eps_est: 10,
      pe_q1: 10,
      pe_q2: 12,
      pe_q3: 15,
      pe_q4: 18,
      pe_q5: 22,
    },
  });
  assert.deepEqual(merged9921.primary_valuation.metric_anchors, [8, 10, 12, 15, 18, 22]);

  const seeded9923 = buildDetailFromRow({
    stock_id: "9923",
    status: "ok_own_pe",
    valuation_method: "own_pe",
    band_metric: "pe",
    anchor_values_json: "[]",
    current_close: 150,
    annual_eps_est: 10,
    pe_q1: 10,
    pe_q2: 12,
    pe_q3: 15,
    pe_q4: 18,
    pe_q5: 22,
  });
  assert.deepEqual(seeded9923.primary_valuation.metric_anchors, [8, 10, 12, 15, 18, 22]);
  const merged9923ExplicitEmptyPrimary = mergeValuationDetail(seeded9923, {
    stock_id: "9923",
    pe_quantiles: [],
    snapshot: {
      status: "ok_own_pe",
      anchor_values_json: "[]",
      pe_q1: 10,
      pe_q2: 12,
      pe_q3: 15,
      pe_q4: 18,
      pe_q5: 22,
    },
    primary_valuation: {
      status: "ok_own_pe",
      method: "own_pe",
      band_metric: "pe",
      metric_anchors: [],
    },
  });
  assert.deepEqual(merged9923ExplicitEmptyPrimary.primary_valuation.metric_anchors, [8, 10, 12, 15, 18, 22]);

  // R3-LIVE-3: hasMeaningfulConsensus + empty consensus normalized to null in all 3 mergeValuationDetail branches
  assert.equal(hasMeaningfulConsensus(null), false);
  assert.equal(hasMeaningfulConsensus({ source_count: 0, median_eps: null, sources: [] }), false);
  assert.equal(hasMeaningfulConsensus({ source_count: 2, median_eps: null, sources: [] }), true);
  assert.equal(hasMeaningfulConsensus({ source_count: 0, median_eps: 12.5, sources: [] }), true);
  assert.equal(hasMeaningfulConsensus({ source_count: 0, median_eps: null, sources: [{ institution: "A", eps: 10 }] }), true);

  const emptyCons = { source_count: 0, median_eps: null, sources: [] };
  const nullBranch = mergeValuationDetail(null, {
    stock_id: "9925",
    snapshot: { status: "ok_own_pe", current_close: 100 },
    consensus: emptyCons,
  });
  assert.equal(nullBranch.consensus, null);
  assert.equal(nullBranch.has_consensus, false);

  const fallbackBranch = mergeValuationDetail(seeded9923, {
    stock_id: "9925",
    snapshot: {},
    consensus: emptyCons,
  });
  assert.equal(fallbackBranch.consensus, null);
  assert.equal(fallbackBranch.has_consensus, false);

  const seededBranch = mergeValuationDetail(seeded9923, {
    stock_id: "9925",
    snapshot: { status: "ok_own_pe", current_close: 150 },
    consensus: emptyCons,
  });
  assert.equal(seededBranch.consensus, null);
  assert.equal(seededBranch.has_consensus, false);
});

test("R4-S1..S5 secondary hardening: cyclic flattenNested speed, topFairPrice/currentPs sync, empty-snapshot flags, strict ascending pe_quantiles & neighbor zero-collapse", () => {
  // S1: Multi-branch cyclic array (b=10) completes in < 50ms with zero exponential blowup
  const cyc = ["2330"];
  for (let i = 0; i < 10; i += 1) cyc.push(cyc);
  const t0 = performance.now();
  const parsedCyc = parseValuationRouteQuery({ compare: cyc, stock_id: cyc });
  const builtCyc = buildValuationRouteQuery({ compare: cyc });
  const elapsedMs = performance.now() - t0;
  assert.deepEqual(parsedCyc.compare, ["2330"]);
  assert.equal(parsedCyc.stockId, "2330");
  assert.equal(builtCyc.query.compare, "2330");
  assert.ok(elapsedMs < 50, `Multi-branch cyclic flattenNested took too long: ${elapsedMs.toFixed(2)}ms`);

  // S2: Seeded mergeValuationDetail aligns topFairPrice, snapshot.fair_price, upside_to_fair_pct & snapshot.current_ps
  const seeded = buildDetailFromRow({
    stock_id: "2330",
    status: "ok_own_pe",
    band_metric: "pe",
    current_close: 100,
    fair_price: 120,
    upside_to_fair_pct: 20,
  });
  const aligned = mergeValuationDetail(seeded, {
    stock_id: "2330",
    fair_price: 150,
    current_ps: 2.8,
    snapshot: {
      status: "ok_own_pe",
      band_metric: "pe",
      fair_price: 130,
      current_close: 100,
    },
  });
  assert.equal(aligned.fair_price, 150);
  assert.equal(aligned.snapshot.fair_price, 150);
  assert.equal(Math.round(aligned.upside_to_fair_pct * 100) / 100, 50);
  assert.equal(Math.round(aligned.snapshot.upside_to_fair_pct * 100) / 100, 50);
  assert.equal(aligned.current_ps, 2.8);
  assert.equal(aligned.snapshot.current_ps, 2.8);

  // S3: Empty-snapshot fallback syncs has_consensus and has_catalyst
  const emptySnapWithSignals = mergeValuationDetail(seeded, {
    stock_id: "2330",
    snapshot: {},
    consensus: { source_count: 3, median_eps: 50 },
    catalyst_scenarios: [{ scenario_id: "c1", title: "AI" }],
  });
  assert.equal(emptySnapWithSignals.has_consensus, true);
  assert.equal(emptySnapWithSignals.has_catalyst, true);
  assert.equal(emptySnapWithSignals.consensus.source_count, 3);

  // S4: Non-ascending payload pe_quantiles falls back to strictly ascending snapshot.pe_q1..pe_q5
  const strictQ = mergeValuationDetail(null, {
    stock_id: "2330",
    pe_quantiles: [10, 12, 12, 18, 22],
    snapshot: {
      status: "ok_own_pe",
      band_metric: "pe",
      pe_q1: 10,
      pe_q2: 12,
      pe_q3: 15,
      pe_q4: 18,
      pe_q5: 22,
    },
  });
  assert.deepEqual(strictQ.pe_quantiles, [10, 12, 15, 18, 22]);
  assert.deepEqual(computeTtmBounds(10, strictQ.pe_quantiles), [100, 120, 150, 180, 220]);

  // S5: formatMetricAnchorEndpoint escalates on neighbor zero-collapse
  const tinyAnchors = [0.01, 0.02, 0.03, 0.04, 0.049, 0.051];
  assert.equal(formatMetricRange(4, tinyAnchors), "0.049–0.051x");
  assert.equal(formatMetricRange(5, tinyAnchors), "> 0.051x");
});

test("T5 BUG-VAL-01 & BUG-VAL-06: CSV formula injection neutralization preserves finite negatives, isSafeHttpUrl rejects control chars, and formatMetricAnchorsList avoids 0.0x collapse", () => {
  // BUG-VAL-01: Spreadsheet formula prefixes (=, +, -, @, \t, \r, leading-space =) neutralized on text cells
  const hostileCsv = buildValuationCsv([
    {
      stock_id: "2330",
      name: "=CMD|' /C calc'!A0",
      industry: "+2+3",
      precise_group: "@SUM(1+1)*cmd|' /C calc'!A0",
      current_close: 100.0,
      tier: "合理",
      fair_price: 87.66,
      upside_to_fair_pct: -12.34,
      price_b2: 80,
      price_b3: 95.32,
      annual_eps_est: -0.5,
      ttm_eps: -1.25,
      eps_grade: " =1+1",
      revenue_avg_yoy: -15.67,
      latest_eps_quarter: "-2+3+cmd|' /C calc'!A0",
      as_of: "\t=HYPERLINK(\"http://evil.example\")",
    },
    {
      stock_id: "2317",
      name: "\r=1+1,quote\"test",
      industry: "電子零組件",
      current_close: 50,
      upside_to_fair_pct: -0.5,
    },
  ]);
  assert.ok(hostileCsv.startsWith("\uFEFF"));
  const lines = hostileCsv.slice(1).split("\r\n");
  const row1 = lines[1];
  assert.ok(row1.includes(",'=CMD|' /C calc'!A0,"), `Expected neutralized '=' in: ${row1}`);
  assert.ok(row1.includes(",'+2+3,"), `Expected neutralized '+' in: ${row1}`);
  assert.ok(row1.includes(",'@SUM(1+1)*cmd|' /C calc'!A0,"), `Expected neutralized '@' in: ${row1}`);
  assert.ok(row1.includes(",' =1+1,"), `Expected neutralized leading-space '=' in: ${row1}`);
  assert.ok(row1.includes(",'-2+3+cmd|' /C calc'!A0,"), `Expected neutralized '-' text formula in: ${row1}`);
  assert.ok(
    row1.includes(",\"'\t=HYPERLINK(\"\"http://evil.example\"\")\""),
    `Expected neutralized tab formula with RFC-4180 quoting in: ${row1}`,
  );
  assert.ok(row1.includes(",-12.34,"), `Expected unquoted numeric negative upside -12.34 in: ${row1}`);
  assert.ok(row1.includes(",-0.50,"), `Expected unquoted numeric negative EPS -0.50 in: ${row1}`);
  assert.ok(row1.includes(",-1.25,"), `Expected unquoted numeric negative TTM EPS -1.25 in: ${row1}`);
  assert.ok(row1.includes(",-15.67,"), `Expected unquoted numeric negative YoY -15.67 in: ${row1}`);
  assert.ok(
    hostileCsv.includes("2317,\"'\r=1+1,quote\"\"test\",電子零組件,"),
    `Expected neutralized \\r + RFC-4180 quoting in row2: ${hostileCsv}`,
  );

  // isSafeHttpUrl rejects control characters BEFORE trim (e.g. trailing \r\n, \n, \t, \x00)
  assert.equal(isSafeHttpUrl("http://evil.com\r\n"), false);
  assert.equal(isSafeHttpUrl("https://evil.com\n"), false);
  assert.equal(isSafeHttpUrl("\thttps://evil.com"), false);
  assert.equal(isSafeHttpUrl("https://evil.com\x00"), false);
  assert.equal(isSafeHttpUrl("https://example.com/report?id=1"), true);
  assert.equal(isSafeHttpUrl("  https://example.com/report  "), true);

  // BUG-VAL-06: formatMetricAnchorsList dynamically escalates decimals on ultra-low <0.05x anchors
  assert.equal(
    formatMetricAnchorsList([0.01, 0.02, 0.03, 0.04, 0.049, 0.051]),
    "0.01x / 0.02x / 0.03x / 0.04x / 0.049x / 0.051x",
  );
  assert.equal(
    formatMetricAnchorsList([10, 12, 14, 16, 18, 20]),
    "10.0x / 12.0x / 14.0x / 16.0x / 18.0x / 20.0x",
  );
  assert.equal(formatMetricAnchorsList([0.01, 0.02]), EM_DASH);
  assert.equal(formatMetricAnchorsList([0.01, 0.02, NaN, 0.04, 0.05, 0.06]), EM_DASH);
});

test("T5 BUG-VAL-01 R2: CSV numeric sentinel cannot be forged via JSON/Symbol.for/null-proto/Proxy, hostile objects & leading whitespace/BOM/NUL formulas stay safe, and negatives/-0 remain exact", () => {
  const nullProtoForged = Object.assign(Object.create(null), { __csvNumeric: true, value: "+1+1" });
  const throwingGetter = {
    get __csvNumeric() {
      throw new Error("should not read __csvNumeric");
    },
  };
  const hostileProxy = new Proxy(
    {},
    {
      get() {
        throw new Error("should not trap Proxy get");
      },
      getOwnPropertyDescriptor() {
        throw new Error("should not trap Proxy getOwnPropertyDescriptor");
      },
    },
  );
  const customToString = {
    toString() {
      return "=CMD|calc";
    },
  };
  const throwingToString = {
    toString() {
      throw new Error("should not invoke toString");
    },
  };

  // Row 1: Forged __csvNumeric / Symbol.for / throwing getter / hostile Proxy across all 8 raw text columns
  // Row 2: Custom/throwing toString, Symbol, Object.create(null), nested array
  // Row 3: Leading spaces/tab/CR/LF/BOM/NUL + formula, unknown quality_flags formula, finite negatives & -0 / tiny negatives
  const csv = buildValuationCsv([
    {
      stock_id: { __csvNumeric: true, value: "=CMD|calc" },
      name: { __csvNumeric: true, value: "=CMD|calc" },
      industry: nullProtoForged,
      precise_group: { [Symbol.for("csvNumeric")]: true, value: "@SUM(A1)" },
      tier: throwingGetter,
      eps_grade: hostileProxy,
      latest_eps_quarter: { __csvNumeric: true, value: "-2+3" },
      as_of: { __csvNumeric: true, value: "\t=HYPERLINK(\"http://evil.example\")" },
    },
    {
      stock_id: "2330",
      name: customToString,
      industry: throwingToString,
      precise_group: Symbol("=CMD|calc"),
      tier: Object.create(null),
      eps_grade: [["=CMD|calc"]],
      latest_eps_quarter: null,
      as_of: undefined,
    },
    {
      stock_id: "8358",
      name: "  =1+1",
      industry: "\t+1+1",
      precise_group: "\r@SUM(A1)",
      tier: "\n=1+1",
      eps_grade: "\uFEFF=1+1",
      latest_eps_quarter: "\x00=1+1",
      quality_flags: ["=CMD|calc"],
      as_of: "2026-06-30",
      current_close: -0,
      upside_to_fair_pct: -12.34,
      pb_ratio: 0,
      dividend_yield: -0.001,
      annual_eps_est: -0.01,
      ttm_eps: -0.004,
      revenue_avg_yoy: -15.67,
      pe_percentile: -0.04,
    },
  ]);

  assert.equal(csv.startsWith("\uFEFF"), true);
  assert.ok(!csv.includes("-0.00"), `Must never emit negative zero -0.00: ${csv}`);
  assert.ok(!csv.includes("-0.0,"), `Must never emit negative zero -0.0: ${csv}`);

  const lines = csv.slice(1).split("\r\n");
  assert.equal(lines.length, 5); // header + 3 rows + trailing empty after final CRLF

  // Row 1: All 8 forged/hostile text cells MUST coerce cleanly to "" (ZERO forged formula leakage)
  const row1Cols = lines[1].split(",");
  assert.equal(row1Cols.length, 25);
  for (const idx of [0, 1, 2, 3, 5, 15, 22, 24]) {
    assert.equal(row1Cols[idx], "", `Expected forged/hostile text col ${idx} to be empty in: ${lines[1]}`);
  }
  assert.ok(!lines[1].includes("=CMD|calc"));
  assert.ok(!lines[1].includes("+1+1"));
  assert.ok(!lines[1].includes("@SUM(A1)"));
  assert.ok(!lines[1].includes("-2+3"));
  assert.ok(!lines[1].includes("HYPERLINK"));

  // Row 2: Custom/throwing toString, Symbol, Object.create(null), nested array all coerce to ""
  const row2Cols = lines[2].split(",");
  assert.equal(row2Cols.length, 25);
  assert.equal(row2Cols[0], "2330");
  for (const idx of [1, 2, 3, 5, 15, 22, 24]) {
    assert.equal(row2Cols[idx], "", `Expected hostile non-string col ${idx} to be empty in: ${lines[2]}`);
  }
  assert.ok(!lines[2].includes("=CMD|calc"));

  // Row 3: Whitespace/BOM/NUL formula prefixes neutralized, quality_flags neutralized, finite negatives & zeros exact
  const row3 = lines[3];
  assert.ok(row3.startsWith("8358,'  =1+1,'\t+1+1,\"'\r@SUM(A1)\",0.00,\"'\n=1+1\","), `Unexpected row3 prefix: ${row3}`);
  assert.ok(row3.includes(",-12.34,"), `Expected unquoted numeric -12.34 in: ${row3}`);
  assert.ok(row3.includes(",0.00,0.00,-0.01,0.00,'\uFEFF=1+1,-15.67,0.0,"), `Expected clean zeros, BOM neutralization, and negatives in: ${row3}`);
  assert.ok(row3.endsWith(",'\x00=1+1,'=CMD|calc,2026-06-30"), `Expected NUL & quality_flag neutralization in: ${row3}`);
});

test("T5 BUG-VAL-08 & BUG-VAL-11: mergeValuationDetail strips non-plain-object scenario/catalyst entries across all branches and normalizeReviewQueuePayload rejects control-char URLs before trim", () => {
  // BUG-VAL-08 Branch 1: unseeded (rowDetail = null)
  const unseeded = mergeValuationDetail(null, {
    stock_id: "8358",
    snapshot: { status: "ok_own_pe", band_metric: "pe", current_close: 100 },
    scenario_valuations: [null, undefined, "bad", 42, ["arr"], { id: "base", label: "基準" }],
    catalyst_scenarios: [null, "bad", { scenario_id: "cat-1", title: "新產品" }],
  });
  assert.deepEqual(unseeded.scenario_valuations, [{ id: "base", label: "基準" }]);
  assert.deepEqual(unseeded.catalyst_scenarios, [{ scenario_id: "cat-1", title: "新產品" }]);
  assert.equal(unseeded.has_catalyst, true);

  // Only malformed non-object catalyst entries -> has_catalyst MUST be false
  const onlyBadCatalysts = mergeValuationDetail(null, {
    stock_id: "8358",
    snapshot: { status: "ok_own_pe", band_metric: "pe", current_close: 100 },
    catalyst_scenarios: [null, "bad", 123, []],
  });
  assert.deepEqual(onlyBadCatalysts.catalyst_scenarios, []);
  assert.equal(onlyBadCatalysts.has_catalyst, false);

  // BUG-VAL-08 Branch 2: empty-snapshot fallback (seeded + snapshot: {})
  const seeded = buildDetailFromRow({
    stock_id: "8358",
    status: "ok_own_pe",
    band_metric: "pe",
    current_close: 100,
    fair_price: 120,
  });
  const emptySnapFallback = mergeValuationDetail(seeded, {
    stock_id: "8358",
    snapshot: {},
    scenario_valuations: [null, { id: "ttm", label: "TTM" }],
    catalyst_scenarios: [null, 99, { scenario_id: "cat-2", title: "擴產" }],
  });
  assert.deepEqual(emptySnapFallback.scenario_valuations, [{ id: "ttm", label: "TTM" }]);
  assert.deepEqual(emptySnapFallback.catalyst_scenarios, [{ scenario_id: "cat-2", title: "擴產" }]);
  assert.equal(emptySnapFallback.has_catalyst, true);

  const emptySnapOnlyBad = mergeValuationDetail(seeded, {
    stock_id: "8358",
    snapshot: {},
    catalyst_scenarios: [null, "nope"],
  });
  assert.deepEqual(emptySnapOnlyBad.catalyst_scenarios, []);
  assert.equal(emptySnapOnlyBad.has_catalyst, false);

  // BUG-VAL-08 Branch 3: full seeded merge
  const fullMerged = mergeValuationDetail(seeded, {
    stock_id: "8358",
    snapshot: { status: "ok_own_pe", band_metric: "pe", current_close: 105 },
    scenario_valuations: [null, "str", { id: "ttm", label: "TTM" }, { id: "base", label: "基準" }],
    catalyst_scenarios: [null, ["bad"], { scenario_id: "cat-3", title: "AI" }],
  });
  assert.deepEqual(fullMerged.scenario_valuations, [
    { id: "ttm", label: "TTM" },
    { id: "base", label: "基準" },
  ]);
  assert.deepEqual(fullMerged.catalyst_scenarios, [{ scenario_id: "cat-3", title: "AI" }]);

  // BUG-VAL-11: normalizeReviewQueuePayload validates raw source_url BEFORE trim (rejecting \r, \n, \t, \x00)
  const rq = normalizeReviewQueuePayload({
    generated_at: "2026-06-30T18:00:00",
    items: [
      { stock_id: "2330", source_url: "http://evil.com\r\n", institution: "A" },
      { stock_id: "2317", source_url: "https://evil.com\n", institution: "B" },
      { stock_id: "2454", source_url: "\thttps://evil.com", institution: "C" },
      { stock_id: "2308", source_url: "https://evil.com\t", institution: "D" },
      { stock_id: "2303", source_url: "https://evil.com\x00", institution: "E" },
      { stock_id: "8358", source_url: "  https://ok.example/report?id=1  ", institution: "F" },
    ],
  });
  assert.equal(rq.count, 6);
  const bySid = Object.fromEntries(rq.items.map((item) => [item.stockId, item.sourceUrl]));
  assert.equal(bySid["2330"], null);
  assert.equal(bySid["2317"], null);
  assert.equal(bySid["2454"], null);
  assert.equal(bySid["2308"], null);
  assert.equal(bySid["2303"], null);
  assert.equal(bySid["8358"], "https://ok.example/report?id=1");
});

test("First-class P/B primary valuation: detection, formatters, river mode, merge transitions, compare/CSV & quality flags", () => {
  const pbRow = {
    stock_id: "2002",
    name: "中鋼",
    industry: "鋼鐵工業",
    precise_group: "鋼鐵",
    status: "ok_peer_pb",
    valuation_method: "peer_pb",
    band_metric: "pb",
    band_source: "industry",
    peer_count: 18,
    current_close: 19.5,
    annual_eps_est: 0.05,
    ttm_eps: 0.05,
    pb_ratio: 0.88,
    dividend_yield: 2.1,
    pe_percentile: 99.0,
    peer_pe_percentile: 95.0,
    price_b1: 18.0,
    price_b2: 21.0,
    price_b3: 24.0,
    price_b4: 28.0,
    price_b5: 32.0,
    anchor_values_json: JSON.stringify([0.7, 0.81, 0.95, 1.08, 1.26, 1.44]),
    price_anchors_json: JSON.stringify([15.5, 18.0, 21.0, 24.0, 28.0, 32.0]),
    tier: "便宜",
    quality_flags: [
      "cyclical_pb_primary",
      "official_pe_eps_calibrated",
      "aggressive_run_rate_extrapolation",
    ],
  };

  assert.equal(isPbValuation(pbRow), true);
  assert.equal(isPsValuation(pbRow), false);
  assert.equal(isPbValuation({ status: "ok_own_pb" }), true);
  assert.equal(isPbValuation({ valuation_method: "own_pb" }), true);
  assert.equal(isPbValuation({ status: "ok_own_pe", band_metric: "pe" }), false);

  assert.equal(computeRowPe(pbRow), null);
  assert.equal(formatRowMultiple(pbRow), "0.88x P/B");
  assert.equal(formatRowMultiple({ band_metric: "pb", pb_ratio: null }), "P/B 估值");
  assert.equal(valuationStatusLabel("ok_own_pb"), "自身 P/B");
  assert.equal(valuationStatusLabel("ok_peer_pb"), "同業 P/B");
  assert.equal(valuationMethodLabel("own_pb"), "自身歷史 P/B");
  assert.equal(valuationMethodLabel("peer_pb"), "同業 P/B 估值");
  assert.equal(forecastMethodLabel("own_pb"), "自身 P/B");
  assert.equal(forecastMethodLabel("peer_pb"), "同業 P/B");

  // New accuracy quality flags resolve with proper metadata
  const flagDescs = describeQualityFlags(pbRow.quality_flags);
  assert.equal(flagDescs.length, 3);
  assert.equal(flagDescs[0].shortLabel, "P/B 主估值");
  assert.equal(flagDescs[1].shortLabel, "官方PE校正EPS");
  assert.equal(flagDescs[2].shortLabel, "推估偏樂觀");
  assert.equal(flagDescs[2].tone, "warn");

  // buildDetailFromRow scrubs PE/percentiles on P/B rows
  const pbDetail = buildDetailFromRow(pbRow);
  assert.equal(pbDetail.snapshot.current_pe, null);
  assert.equal(pbDetail.snapshot.pe_percentile, null);
  assert.equal(pbDetail.peer_pe_percentile, null);
  assert.deepEqual(pbDetail.pe_quantiles, []);
  assert.equal(pbDetail.primary_valuation.band_metric, "pb");
  assert.equal(pbDetail.primary_valuation.status, "ok_peer_pb");

  // buildFallbackScenarios emits P/B base scenario
  const scenarios = buildFallbackScenarios(pbDetail);
  assert.equal(scenarios.length, 1);
  assert.equal(scenarios[0].band_metric, "pb");
  assert.equal(scenarios[0].method, "peer_pb");
  assert.equal(scenarios[0].current_pe, null);
  assert.equal(scenarios[0].eps, null);
  assert.deepEqual(scenarios[0].price_bounds, [18.0, 21.0, 24.0, 28.0, 32.0]);

  // River chart enters pb_mode empty state cleanly
  const river = buildPeRiverChartModel(pbDetail);
  assert.equal(river.status, "pb_mode");
  assert.equal(river.isPb, true);
  assert.equal(river.isPs, false);

  // Sorting by pe_percentile pushes P/B rows to NULLS LAST
  const peRow = {
    stock_id: "2330",
    name: "台積電",
    status: "ok_own_pe",
    band_metric: "pe",
    current_close: 1000,
    annual_eps_est: 50,
    current_pe: 20,
    pe_percentile: 40,
    price_b2: 950,
    price_b3: 1100,
    tier: "合理",
  };
  const sortedByPct = sortValuationRows([pbRow, peRow], "pe_percentile", "asc");
  assert.equal(sortedByPct[0].stock_id, "2330");
  assert.equal(sortedByPct[1].stock_id, "2002");

  // Mode transitions: PE -> PB scrubs stale PE fields; PB -> PE restores PE cleanly
  const peDetail = buildDetailFromRow(peRow);
  const peToPb = mergeValuationDetail(peDetail, {
    stock_id: "2330",
    snapshot: {
      status: "ok_own_pb",
      valuation_method: "own_pb",
      band_metric: "pb",
      current_close: 90,
      pb_ratio: 1.2,
      price_b1: 70,
      price_b2: 85,
      price_b3: 100,
      price_b4: 115,
      price_b5: 130,
      tier: "合理",
    },
  });
  assert.equal(peToPb.snapshot.band_metric, "pb");
  assert.equal(peToPb.snapshot.status, "ok_own_pb");
  assert.equal(peToPb.snapshot.current_pe, null);
  assert.equal(peToPb.snapshot.pe_percentile, null);
  assert.equal(peToPb.primary_valuation.band_metric, "pb");
  assert.equal(peToPb.primary_valuation.method, "own_pb");

  const pbToPe = mergeValuationDetail(peToPb, {
    stock_id: "2330",
    snapshot: {
      status: "ok_own_pe",
      valuation_method: "own_pe",
      band_metric: "pe",
      current_close: 1000,
      annual_eps_est: 50,
      tier: "合理",
    },
  });
  assert.equal(pbToPe.snapshot.band_metric, "pe");
  assert.equal(pbToPe.snapshot.status, "ok_own_pe");
  assert.equal(pbToPe.snapshot.current_pe, 20);
  assert.equal(pbToPe.primary_valuation.band_metric, "pe");

  // Compare tray & CSV exclude P/B rows from PE/percentile & lowestPe highlight
  const compare = buildValuationCompareItems([pbRow, peRow], ["2002", "2330"]);
  assert.equal(compare.items[0].isPb, true);
  assert.equal(compare.items[0].current_pe, null);
  assert.equal(compare.items[0].pe_percentile, null);
  assert.equal(compare.highlights.lowestPeId, "2330");

  const csv = buildValuationCsv([pbRow]);
  const dataCols = csv.replace(/^\uFEFF/, "").trim().split("\r\n")[1].split(",");
  assert.equal(dataCols[9], "");   // 本益比(PE) blank
  assert.equal(dataCols[11], "0.88"); // P/B populated
  assert.equal(dataCols[17], "");  // PE百分位 blank
  assert.equal(dataCols[19], "同業 P/B");
});


