import assert from "node:assert/strict";
import test from "node:test";
import { resolveStock, searchStocks } from "./stockSearch.js";

const stocks = [
  { stock_id: "1303", name: "南亞", precise_group: "CCL" },
  { stock_id: "2408", name: "南亞科", precise_group: "DRAM" },
  { stock_id: "2330", name: "台積電", precise_group: "晶圓代工" },
  { stock_id: "4958", name: "臻鼎-KY", precise_group: "PCB" },
  { stock_id: "3093", name: "港建*", precise_group: "設備" },
  { stock_id: "00981A", name: "主動統一台股增長", precise_group: "主動ETF" },
  { stock_id: "NVDA", name: "NVIDIA", precise_group: "海外產業指標" },
];

test("exact stock name wins over a longer partial match", () => {
  assert.equal(resolveStock(stocks, "南亞").item?.stock_id, "1303");
  assert.equal(resolveStock(stocks, "南").ambiguous, true);
});

test("code, selected display value and normalized suffixes resolve", () => {
  assert.equal(resolveStock(stocks, "2330").item?.name, "台積電");
  assert.equal(resolveStock(stocks, "2330 台積電").item?.stock_id, "2330");
  assert.equal(resolveStock(stocks, "臻鼎KY").item?.stock_id, "4958");
  assert.equal(resolveStock(stocks, "港建").item?.stock_id, "3093");
});

test("ranking prefers code and name prefixes", () => {
  assert.deepEqual(searchStocks(stocks, "24").map((item) => item.stock_id), ["2408"]);
  assert.deepEqual(searchStocks(stocks, "南亞").map((item) => item.stock_id), ["1303", "2408"]);
});

test("overseas ticker, suffix ETF, and selected display values resolve", () => {
  assert.equal(resolveStock(stocks, "nvda").item?.name, "NVIDIA");
  assert.equal(resolveStock(stocks, "NVIDIA").item?.stock_id, "NVDA");
  assert.equal(resolveStock(stocks, "NVDA NVIDIA").item?.stock_id, "NVDA");
  assert.equal(resolveStock(stocks, "00981A 主動統一台股增長").item?.stock_id, "00981A");
});

test("searchStocks and resolveStock skip null and non-object entries without throwing", () => {
  const dirty = [null, undefined, "2330", 42, { stock_id: "2330", name: "台積電", precise_group: "晶圓代工" }];
  const found = searchStocks(dirty, "2330");
  assert.deepEqual(found.map((item) => item.stock_id), ["2330"]);
  const resolved = resolveStock(dirty, "2330");
  assert.equal(resolved.ambiguous, false);
  assert.equal(resolved.item?.stock_id, "2330");
  assert.equal(resolved.item?.name, "台積電");
  assert.deepEqual(searchStocks(null, "2330"), []);
  assert.equal(resolveStock(null, "2330").item, null);
});

