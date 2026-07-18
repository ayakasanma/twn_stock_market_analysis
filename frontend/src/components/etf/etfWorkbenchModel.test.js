import test from "node:test";
import assert from "node:assert/strict";
import {
  filterEtfWorkbenchItems,
  formatCompactValue,
  normalizeEtfWorkbenchItems,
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
