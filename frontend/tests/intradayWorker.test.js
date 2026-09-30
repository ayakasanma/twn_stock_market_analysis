import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { handleIntradayRequest } from "../public/_worker.js";

const NOW = new Date("2026-09-23T07:00:00.000Z");
const ENDPOINTS = {
  gainers: "https://www.tpex.org.tw/openapi/v1/tpex_active_advanced",
  decliners: "https://www.tpex.org.tw/openapi/v1/tpex_active_declined",
  active: "https://www.tpex.org.tw/openapi/v1/tpex_active_dollar_volume",
};

function sourceRows(date = "20260923") {
  return {
    gainers: [{
      Date: date,
      SecuritiesCompanyCode: "1595",
      CompanyName: "川寶",
      ClosingPrice: "78.50",
      Up: "4.40",
      UpRatio: "5.93%",
    }],
    decliners: [{
      Date: date,
      SecuritiesCompanyCode: "3081",
      CompanyName: "聯亞",
      ClosingPrice: "2,680.00",
      Down: "-145.00",
      DownRatio: "-5.13%",
    }],
    active: [{
      Date: date,
      SecuritiesCompanyCode: "1815",
      CompanyName: "富喬",
      NumberOfThousandSharesTraded: "32,320",
      TradeAmount: "3,927,376",
    }],
  };
}

function createFetcher(rows = sourceRows(), options = {}) {
  const calls = [];
  const responseHeaders = {
    gainers: "Wed, 23 Sep 2026 06:02:15 GMT",
    decliners: "Wed, 23 Sep 2026 06:02:17 GMT",
    active: "Wed, 23 Sep 2026 06:02:13 GMT",
  };
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    const kind = Object.keys(ENDPOINTS).find((candidate) => ENDPOINTS[candidate] === url);
    assert.ok(kind, `unexpected outbound URL: ${url}`);
    if (options.failure === kind) return new Response("unavailable", { status: 503 });
    if (options.redirect === kind) return new Response(null, { status: 302, headers: { Location: "https://example.invalid/" } });
    if (options.abort === kind) throw new DOMException("aborted", "AbortError");
    const body = options.rawBody?.[kind] ?? JSON.stringify(rows[kind]);
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": options.contentType?.[kind] ?? "application/json",
        ...(options.noModified === kind ? {} : { "Last-Modified": responseHeaders[kind] }),
      },
    });
  };
  return { fetchImpl, calls };
}

async function requestBoard(fetchImpl, extras = {}) {
  return handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/tpex-board?ignored=1"),
    {},
    undefined,
    { fetchImpl, now: () => NOW, ...extras },
  );
}

test("only the board route invokes Pages Functions; static requests remain static", () => {
  const routes = JSON.parse(readFileSync(new URL("../public/_routes.json", import.meta.url), "utf8"));
  assert.deepEqual(routes, {
    version: 1,
    include: ["/intraday/tpex-board"],
    exclude: [],
  });
});

test("normalizes the official three-board schema without inventing quote timestamps", async () => {
  const { fetchImpl, calls } = createFetcher();
  const response = await requestBoard(fetchImpl, { cache: null });
  assert.equal(response.status, 200);
  assert.match(response.headers.get("Cache-Control"), /s-maxage=600/);
  const board = await response.json();
  assert.equal(board.source, "TPEx OpenAPI");
  assert.equal(board.as_of, "2026-09-23");
  assert.equal(board.fetched_at, NOW.toISOString());
  assert.equal(board.source_modified_at, "2026-09-23T06:02:13.000Z");
  assert.equal(board.source_modified_at_latest, "2026-09-23T06:02:17.000Z");
  assert.deepEqual(board.rankings.gainers[0], {
    stock_id: "1595", name: "川寶", price: 78.5, change: 4.4,
    change_pct: 5.93, volume_lots: null, trade_amount: null,
  });
  assert.deepEqual(board.rankings.decliners[0], {
    stock_id: "3081", name: "聯亞", price: 2680, change: -145,
    change_pct: -5.13, volume_lots: null, trade_amount: null,
  });
  assert.deepEqual(board.rankings.active[0], {
    stock_id: "1815", name: "富喬", price: null, change: null,
    change_pct: null, volume_lots: 32320, trade_amount: 3927376,
  });
  assert.deepEqual(new Set(calls.map(({ url }) => url)), new Set(Object.values(ENDPOINTS)));
  assert.ok(calls.every(({ init }) => init.redirect === "manual" && init.signal && init.headers.Accept === "application/json"));
});

test("does not imply an upstream update time when any Last-Modified is absent", async () => {
  const { fetchImpl } = createFetcher(sourceRows(), { noModified: "active" });
  const response = await requestBoard(fetchImpl, { cache: null });
  const board = await response.json();
  assert.equal(board.source_modified_at, null);
  assert.equal(board.source_modified_at_latest, null);
});

test("sorts validated ranking measures, never the upstream stock-code order", async () => {
  const rows = sourceRows();
  rows.gainers.push(
    { ...rows.gainers[0], SecuritiesCompanyCode: "1001", UpRatio: "2.00%" },
    { ...rows.gainers[0], SecuritiesCompanyCode: "9001", UpRatio: "9.00%" },
  );
  rows.decliners.push(
    { ...rows.decliners[0], SecuritiesCompanyCode: "1002", DownRatio: "-1.00%" },
    { ...rows.decliners[0], SecuritiesCompanyCode: "9002", DownRatio: "-8.00%" },
  );
  rows.active.push(
    { ...rows.active[0], SecuritiesCompanyCode: "1003", TradeAmount: "1,000" },
    { ...rows.active[0], SecuritiesCompanyCode: "9003", TradeAmount: "9,000,000" },
  );
  const { fetchImpl } = createFetcher(rows);
  const response = await requestBoard(fetchImpl, { cache: null });
  assert.equal(response.status, 200);
  const board = await response.json();
  assert.deepEqual(board.rankings.gainers.map((row) => row.stock_id), ["9001", "1595", "1001"]);
  assert.deepEqual(board.rankings.decliners.map((row) => row.stock_id), ["9002", "3081", "1002"]);
  assert.deepEqual(board.rankings.active.map((row) => row.stock_id), ["9003", "1815", "1003"]);
});

test("a single fixed cache key ignores caller query strings and skips upstream on hit", async () => {
  const entries = new Map();
  const cache = {
    async match(key) { return entries.get(key.url)?.clone() ?? null; },
    async put(key, response) { entries.set(key.url, response.clone()); },
  };
  const { fetchImpl, calls } = createFetcher();
  const first = await requestBoard(fetchImpl, { cache });
  assert.equal(first.status, 200);
  const second = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/tpex-board?different=2"),
    {}, undefined, { fetchImpl, cache, now: () => NOW },
  );
  assert.equal(second.status, 200);
  assert.equal(calls.length, 3);
  assert.deepEqual([...entries.keys()], ["https://twn-stock-market-analysis.pages.dev/intraday/tpex-board"]);
});

test("mixed dates across boards or within one board fail closed and are never cached", async () => {
  for (const rows of [
    { ...sourceRows(), active: sourceRows("20260922").active },
    { ...sourceRows(), gainers: [...sourceRows().gainers, { ...sourceRows("20260922").gainers[0], SecuritiesCompanyCode: "3294" }] },
  ]) {
    let writes = 0;
    const { fetchImpl } = createFetcher(rows);
    const response = await requestBoard(fetchImpl, { cache: { match: async () => null, put: async () => { writes += 1; } } });
    assert.equal(response.status, 502);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    assert.equal((await response.json()).code, "mixed_source_dates");
    assert.equal(writes, 0);
  }
});

test("old, future, malformed, empty, duplicate, and invalid-number data fail closed", async () => {
  const cases = [
    sourceRows("20260801"),
    sourceRows("20260924"),
    sourceRows("20260932"),
    { ...sourceRows(), gainers: [] },
    { ...sourceRows(), gainers: [...sourceRows().gainers, sourceRows().gainers[0]] },
    { ...sourceRows(), gainers: [{ ...sourceRows().gainers[0], ClosingPrice: "NaN" }] },
  ];
  for (const rows of cases) {
    const { fetchImpl } = createFetcher(rows);
    const response = await requestBoard(fetchImpl, { cache: null });
    assert.equal(response.status, 502);
    assert.equal((await response.json()).status, "unavailable");
  }
});

test("bad HTTP/content type/JSON/oversized response and timeout never return a board", async () => {
  for (const options of [
    { failure: "gainers" },
    { redirect: "gainers" },
    { contentType: { gainers: "text/html" } },
    { rawBody: { gainers: "not-json" } },
    { rawBody: { gainers: "x".repeat(128_001) } },
    { abort: "gainers" },
  ]) {
    const { fetchImpl } = createFetcher(sourceRows(), options);
    const response = await requestBoard(fetchImpl, { cache: null });
    assert.ok([502, 503, 504].includes(response.status));
    assert.equal((await response.json()).status, "unavailable");
    assert.equal(response.headers.get("Cache-Control"), "no-store");
  }
});

test("non-GET methods are rejected and non-API paths fall back to assets", async () => {
  const { fetchImpl, calls } = createFetcher();
  const response = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/tpex-board", { method: "POST" }),
    {}, undefined, { fetchImpl, cache: null, now: () => NOW },
  );
  assert.equal(response.status, 405);
  assert.equal(response.headers.get("Allow"), "GET");
  assert.equal(calls.length, 0);

  let assetRequest = null;
  const home = new Request("https://twn-stock-market-analysis.pages.dev/");
  const asset = await handleIntradayRequest(home, {
    ASSETS: { fetch: async (request) => { assetRequest = request; return new Response("home"); } },
  }, undefined, { fetchImpl, cache: null, now: () => NOW });
  assert.equal(await asset.text(), "home");
  assert.equal(assetRequest, home);
});
