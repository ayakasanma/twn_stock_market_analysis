import test from "node:test";
import assert from "node:assert/strict";
import {
  buildEtfRouteQuery,
  filterEtfWorkbenchItems,
  filterHoldingDiffRows,
  formatCompactValue,
  formatPercent,
  formatSignedNumber,
  formatSignedPercent,
  metricTone,
  normalizeEtfWorkbenchItems,
  parseEtfRouteQuery,
  resolveScoreBreakdown,
  sortEtfWorkbenchItems,
} from "./etfWorkbenchModel.js";

const recommendations = [
  {
    etf_id: "00713",
    name: "元大台灣高息低波",
    is_active: false,
    theme: "高股息",
    score: 78,
    weighted_return_20d_pct: 2.13,
    top10_weight_pct: 35.94,
  },
  {
    etf_id: "00915",
    name: "凱基優選高股息30",
    is_active: false,
    theme: "高股息",
    score: 69,
    weighted_return_20d_pct: -0.21,
    top10_weight_pct: 48.2,
  },
];

const overview = [
  { etf_id: "00713", issuer: "元大", net_buy_value: 120_000_000, holdings_count: 50 },
  { etf_id: "00980A", name: "野村臺灣智慧優選主動式ETF", issuer: "野村", is_active: true },
];

test("normalizes recommendation and overview payloads without losing overview-only ETFs", () => {
  const items = normalizeEtfWorkbenchItems(recommendations, overview);
  assert.equal(items.length, 3);
  assert.equal(items[0].issuer, "元大");
  assert.equal(items[0].netBuyValue, 120_000_000);
  assert.equal(items[2].etfId, "00980A");
  assert.equal(items[2].isActive, true);
});

test("filters and sorts ETF workbench results", () => {
  const items = normalizeEtfWorkbenchItems(recommendations, overview);
  const filtered = filterEtfWorkbenchItems(items, { query: "凱基", theme: "高股息" });
  assert.deepEqual(filtered.map((item) => item.etfId), ["00915"]);
  assert.deepEqual(sortEtfWorkbenchItems(items, "momentum").map((item) => item.etfId), ["00713", "00915", "00980A"]);
});

test("formats signed compact values for the existing ETF flow contract", () => {
  assert.equal(formatCompactValue(120_000_000), "+1.20 億");
  assert.equal(formatCompactValue(-22_000), "−2.2 萬");
  assert.equal(formatCompactValue(null), "—");
});

test("resolveScoreBreakdown consumes M1 backend score_breakdown verbatim without recalculating", () => {
  const rec = {
    etf_id: "0050",
    score: 72.1,
    freshness: "current",
    holding_lag_sessions: 0,
    score_breakdown: {
      view: { score: 62.5, weight: 0.35, raw: 25.0, available: true },
      momentum: { score: 65.0, weight: 0.25, raw: 5.0, available: true },
      breadth: { score: 70.0, weight: 0.15, raw: 70.0, available: true },
      diversification: { score: 85.0, weight: 0.15, raw: 65.0, available: true },
      freshness: { score: 100.0, weight: 0.1, lag_sessions: 0, status: "current", available: true },
      bearish_penalty: 4.0,
      total: 72.1,
    },
  };
  const bd = resolveScoreBreakdown(rec);
  assert.equal(bd.source, "backend");
  assert.equal(bd.view.score, 62.5);
  assert.equal(bd.view.weight, 0.35);
  assert.equal(bd.momentum.score, 65.0);
  assert.equal(bd.breadth.score, 70.0);
  assert.equal(bd.diversification.score, 85.0);
  assert.equal(bd.freshness.score, 100.0);
  assert.equal(bd.freshness.lag_sessions, 0);
  assert.equal(bd.bearish_penalty, 4.0);
  assert.equal(bd.total, 72.1);

  const normalized = normalizeEtfWorkbenchItems([rec], []);
  assert.equal(normalized[0].holdingLagSessions, 0);
  assert.equal(normalized[0].scoreBreakdown.diversification.score, 85.0);
});

test("resolveScoreBreakdown legacy fallback matches exact backend constants and returns null for overview-only items", () => {
  assert.equal(resolveScoreBreakdown({ etf_id: "00980A" }), null);

  const legacy65 = resolveScoreBreakdown({
    score: 70,
    weighted_view_score: 20,
    weighted_return_20d_pct: 5,
    bullish_weight_pct: 60,
    top10_weight_pct: 65,
    freshness: "recent",
    holding_lag_sessions: 1,
  }, { score: -15 });
  assert.equal(legacy65.source, "legacy");
  assert.equal(legacy65.view.score, 60);
  assert.equal(legacy65.momentum.score, 65);
  assert.equal(legacy65.breadth.score, 60);
  assert.equal(legacy65.diversification.score, 85);
  assert.equal(legacy65.freshness.score, 72);
  assert.equal(legacy65.bearish_penalty, 4.0);

  const legacy95 = resolveScoreBreakdown({ score: 55, top10_weight_pct: 95 });
  assert.equal(legacy95.diversification.score, 40);

  const legacy100 = resolveScoreBreakdown({ score: 50, top10_weight_pct: 100 });
  assert.equal(legacy100.diversification.score, 35);
});

test("rejects booleans and preserves zero-coverage nulls across formatters and sorters", () => {
  assert.equal(formatSignedPercent(true), "—");
  assert.equal(formatSignedPercent(false), "—");
  assert.equal(formatPercent(true), "—");
  assert.equal(formatSignedNumber(false), "—");
  assert.equal(formatSignedNumber(12.34, 1), "+12.3");
  assert.equal(formatCompactValue(true), "—");
  assert.equal(metricTone(true), "neutral");
  assert.equal(metricTone(false), "neutral");

  const zeroCoverage = normalizeEtfWorkbenchItems([
    {
      etf_id: "00999",
      score: 52,
      bullish_weight_pct: null,
      weighted_view_score: null,
      weighted_return_20d_pct: null,
      top10_weight_pct: null,
      score_breakdown: {
        view: { score: 50, weight: 0.35, raw: null, available: false },
        momentum: { score: 50, weight: 0.25, raw: null, available: false },
        breadth: { score: 0, weight: 0.15, raw: null, available: false },
        diversification: { score: 100, weight: 0.15, raw: null, available: false },
        freshness: { score: 100, weight: 0.1, lag_sessions: 0, status: "current", available: true },
        bearish_penalty: 0,
        total: 52,
      },
    },
    { etf_id: "0050", score: 75, weighted_return_20d_pct: 3.5, top10_weight_pct: 68 },
  ], [
    { etf_id: "0050", net_buy_value: 50_000_000 },
    { etf_id: "00999", net_buy_value: null },
  ]);

  assert.equal(zeroCoverage[0].bullishWeight, null);
  assert.equal(zeroCoverage[0].momentum20d, null);
  assert.equal(zeroCoverage[0].weightedViewScore, null);
  assert.equal(zeroCoverage[0].scoreBreakdown.view.available, false);
  assert.equal(zeroCoverage[0].scoreBreakdown.momentum.available, false);
  assert.deepEqual(sortEtfWorkbenchItems(zeroCoverage, "momentum").map((i) => i.etfId), ["0050", "00999"]);
  assert.deepEqual(sortEtfWorkbenchItems(zeroCoverage, "flow").map((i) => i.etfId), ["0050", "00999"]);
  assert.deepEqual(sortEtfWorkbenchItems(zeroCoverage, "diversification").map((i) => i.etfId), ["0050", "00999"]);
  assert.deepEqual(sortEtfWorkbenchItems(zeroCoverage, "code").map((i) => i.etfId), ["0050", "00999"]);
});

test("parseEtfRouteQuery and buildEtfRouteQuery handle aliases, caps, implicit stock-lookup tab, and foreign params", () => {
  const clean = parseEtfRouteQuery({ oci_browser_smoke: "123" });
  assert.equal(clean.tab, "decision");
  assert.equal(clean.etf, "");
  assert.deepEqual(clean.stocks, []);
  assert.deepEqual(clean.compare, []);
  assert.equal(clean.hasManagedParams, false);

  const builtClean = buildEtfRouteQuery(clean, { oci_browser_smoke: "123" });
  assert.deepEqual(builtClean.query, { oci_browser_smoke: "123" });

  const stockAlias = parseEtfRouteQuery({ stock: "2330, 8358, 2330, bad, 2454, 2317" });
  assert.equal(stockAlias.tab, "stock-lookup");
  assert.deepEqual(stockAlias.stocks, ["2330", "8358", "2454"]);

  const full = parseEtfRouteQuery({
    tab: "performance",
    etf: "00981a",
    stock_id: "8358",
    compare: "0050,0056,0050,00878,00713,00919,00929",
  });
  assert.equal(full.tab, "performance");
  assert.equal(full.etf, "00981A");
  assert.deepEqual(full.stocks, ["8358"]);
  assert.deepEqual(full.compare, ["0050", "0056", "00878", "00713", "00919"]);

  const builtFull = buildEtfRouteQuery(full, { oci_browser_smoke: "1", stock: "8358" });
  assert.deepEqual(builtFull.query, {
    oci_browser_smoke: "1",
    tab: "performance",
    etf: "00981A",
    stock_id: "8358",
    compare: "0050,0056,00878,00713,00919",
  });
});

test("filterHoldingDiffRows filters by status buckets and stock code/name query", () => {
  const rows = [
    { stock_id: "2330", stock_name: "台積電", status: "increased" },
    { stock_id: "8358", stock_name: "金居", status: "added" },
    { stock_id: "2603", stock_name: "長榮", status: "removed" },
    { stock_id: "2317", stock_name: "鴻海", status: "unchanged" },
    { stock_id: "2454", stock_name: "聯發科", status: "baseline" },
  ];
  assert.equal(filterHoldingDiffRows(rows, { status: "all" }).length, 5);
  assert.deepEqual(filterHoldingDiffRows(rows, { status: "changed" }).map((r) => r.stock_id), ["2330", "8358", "2603"]);
  assert.deepEqual(filterHoldingDiffRows(rows, { status: "entry_exit" }).map((r) => r.stock_id), ["8358", "2603"]);
  assert.deepEqual(filterHoldingDiffRows(rows, { status: "all", query: "金居" }).map((r) => r.stock_id), ["8358"]);
  assert.deepEqual(filterHoldingDiffRows(rows, { status: "changed", query: "2330" }).map((r) => r.stock_id), ["2330"]);
});

test("buildEtfRouteQuery round-trips tab='decision' with non-empty stocks idempotently without polluting clean default URLs", () => {
  const decisionWithStock = { tab: "decision", etf: "00981A", stocks: ["8358"], compare: [] };
  const q1 = buildEtfRouteQuery(decisionWithStock, { oci_browser_smoke: "1" });
  assert.deepEqual(q1.query, {
    oci_browser_smoke: "1",
    tab: "decision",
    etf: "00981A",
    stock_id: "8358",
  });
  const parsed = parseEtfRouteQuery(q1.query);
  assert.equal(parsed.tab, "decision");
  assert.equal(parsed.etf, "00981A");
  assert.deepEqual(parsed.stocks, ["8358"]);
  const q2 = buildEtfRouteQuery(parsed, q1.query);
  assert.equal(q2.signature, q1.signature);
  assert.deepEqual(q2.query, q1.query);

  // Clean default without stocks still omits tab param
  const cleanBuilt = buildEtfRouteQuery({ tab: "decision", etf: "", stocks: [], compare: [] }, { oci_browser_smoke: "999" });
  assert.deepEqual(cleanBuilt.query, { oci_browser_smoke: "999" });
});

test("rejects whitespace strings/arrays/objects and eliminates signed zero across workbench formatters", () => {
  for (const bad of ["   ", [], [1], {}, true, false, null, undefined]) {
    assert.equal(formatSignedNumber(bad), "—");
    assert.equal(formatSignedPercent(bad), "—");
    assert.equal(formatPercent(bad), "—");
    assert.equal(formatCompactValue(bad), "—");
    assert.equal(metricTone(bad), "neutral");
  }
  assert.equal(formatSignedNumber(-0.01, 1), "0.0");
  assert.equal(formatSignedNumber(0.01, 1), "0.0");
  assert.equal(formatSignedPercent(-0.001, 2), "0.00%");
  assert.equal(formatSignedPercent(0.001, 2), "0.00%");
  assert.equal(formatPercent(-0.01, 1), "0.0%");
  assert.equal(formatCompactValue(-0.1), "0");
  assert.equal(formatCompactValue(0.1), "0");
  assert.equal(formatCompactValue(-0), "0");
  assert.equal(formatCompactValue(-0.6), "−1");
  assert.equal(formatCompactValue(0.6), "+1");
});

test("resolveScoreBreakdown rejects empty object/array score_breakdown and handles null arguments safely", () => {
  assert.equal(resolveScoreBreakdown({ score: "   " }), null);
  const fromArray = resolveScoreBreakdown({ score: 70, top10_weight_pct: 65, score_breakdown: [] });
  assert.equal(fromArray.source, "legacy");
  assert.equal(fromArray.diversification.score, 85);

  const fromEmptyObj = resolveScoreBreakdown({ score: 70, top10_weight_pct: 65, score_breakdown: {} });
  assert.equal(fromEmptyObj.source, "legacy");
  assert.equal(fromEmptyObj.diversification.score, 85);

  assert.equal(resolveScoreBreakdown({ score: null, score_breakdown: {} }), null);
  assert.deepEqual(normalizeEtfWorkbenchItems(null, null), []);
  assert.deepEqual(filterEtfWorkbenchItems(null, null), []);
  assert.deepEqual(sortEtfWorkbenchItems(null), []);
  assert.deepEqual(filterHoldingDiffRows(null, null), []);
  assert.deepEqual(buildEtfRouteQuery(null, null).query, {});
});

test("defends against prototype sort keys, null array elements, null options, and array query leakage", () => {
  const items = normalizeEtfWorkbenchItems(recommendations, overview);
  for (const protoSort of ["__proto__", "constructor", "toString", "valueOf"]) {
    const sorted = sortEtfWorkbenchItems(items, protoSort);
    assert.deepEqual(sorted.map((item) => item.etfId), ["00713", "00915", "00980A"]);
  }

  assert.deepEqual(
    filterEtfWorkbenchItems([null, undefined, "bad", items[0]], { query: "00713" }).map((item) => item.etfId),
    ["00713"],
  );
  assert.deepEqual(
    sortEtfWorkbenchItems([null, items[1], undefined, items[0]], "match").map((item) => item.etfId),
    ["00713", "00915"],
  );
  assert.deepEqual(
    filterHoldingDiffRows([null, undefined, { stock_id: "2330", status: "added" }], { status: "all" }).map((r) => r.stock_id),
    ["2330"],
  );

  const builtFromArrayQuery = buildEtfRouteQuery({ tab: "overview" }, ["foo", "bar"]);
  assert.deepEqual(builtFromArrayQuery.query, { tab: "overview" });
  assert.deepEqual(buildEtfRouteQuery(["bad"], ["foo"]).query, {});

  const parsedWithNullOpts = parseEtfRouteQuery({ tab: "overview", compare: "0050,0056" }, null, null);
  assert.equal(parsedWithNullOpts.tab, "overview");
  assert.deepEqual(parsedWithNullOpts.compare, ["0050", "0056"]);
  assert.equal(parseEtfRouteQuery(["foo", "bar"]).tab, "decision");
});



