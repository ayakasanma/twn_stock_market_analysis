import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { handleIntradayRequest, normalizeMisQuote } from "../public/_worker.js";

const NOW = new Date("2026-09-23T07:00:00.000Z"); // 15:00 Taipei (off-hours)
const NOW_SESSION = new Date("2026-09-23T02:15:00.000Z"); // 10:15 Taipei (in-session)
const ENDPOINTS = {
  gainers: "https://www.tpex.org.tw/openapi/v1/tpex_active_advanced",
  decliners: "https://www.tpex.org.tw/openapi/v1/tpex_active_declined",
  active: "https://www.tpex.org.tw/openapi/v1/tpex_active_dollar_volume",
};
const TWSE_DAILY = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL";
const TWSE_MI_INDEX = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX";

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

test("only the four intraday API routes invoke Pages Functions; static requests remain static", () => {
  const routes = JSON.parse(readFileSync(new URL("../public/_routes.json", import.meta.url), "utf8"));
  assert.deepEqual(routes, {
    version: 1,
    include: [
      "/intraday/quotes",
      "/intraday/chart",
      "/intraday/market-board",
      "/intraday/tpex-board",
    ],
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

test("/intraday/quotes normalizes MIS quotes, 5-level order book, indicative midpoint, limits, and canonical cache key", async () => {
  const entries = new Map();
  const cache = {
    async match(key) { return entries.get(key.url)?.clone() ?? null; },
    async put(key, response) { entries.set(key.url, response.clone()); },
  };
  let misCalls = 0;
  const fetchImpl = async (url) => {
    misCalls += 1;
    assert.match(url, /^https:\/\/mis\.twse\.com\.tw\/stock\/api\/getStockInfo\.jsp/);
    return new Response(JSON.stringify({
      msgArray: [
        {
          ex: "tse", c: "2330", n: "台積電", y: "1000.00", z: "1100.00",
          o: "1010.00", h: "1100.00", l: "1005.00", u: "1100.00", w: "900.00",
          v: "15234", tv: "12", d: "20260923", t: "10:15:00",
          b: "1095.0_1090.0_", g: "300_200_", a: "1100.0_", f: "500_",
        },
        {
          ex: "otc", c: "8358", n: "金居", y: "80.00", z: "-",
          b: "81.00_", g: "40_", a: "82.00_", f: "60_",
          d: "20260923", t: "08:55:00",
        },
      ],
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  const first = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=tse_2330,otc_8358"),
    {}, undefined, { fetchImpl, cache, now: () => NOW_SESSION },
  );
  assert.equal(first.status, 200);
  assert.match(first.headers.get("Cache-Control"), /s-maxage=15/);
  const data = await first.json();
  assert.equal(data.source, "TWSE/TPEx MIS");
  assert.equal(data.in_session, true);
  assert.equal(data.count, 2);
  assert.equal(data.quotes.tse_2330.limit_state, "limit_up");
  assert.equal(data.quotes.tse_2330.bid_ratio_pct, 50);
  assert.equal(data.quotes.otc_8358.price, null);
  assert.equal(data.quotes.otc_8358.indicative_price, 81.5);
  assert.equal(data.quotes.otc_8358.price_source, "bid_ask_midpoint");

  // Reversed symbol order hits the exact same sorted canonical cache key
  const second = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=otc_8358,tse_2330"),
    {}, undefined, { fetchImpl, cache, now: () => NOW_SESSION },
  );
  assert.equal(second.status, 200);
  assert.equal(misCalls, 1);
  assert.equal(normalizeMisQuote(null), null);
});

test("/intraday/quotes rejects invalid or excessive symbols and falls back to Yahoo v8 on MIS outage", async () => {
  const badResp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=tse_2330;drop"),
    {}, undefined, { fetchImpl: async () => { throw new Error("should not call"); }, cache: null, now: () => NOW },
  );
  assert.equal(badResp.status, 400);
  assert.equal((await badResp.json()).code, "invalid_symbol");

  const tooMany = Array.from({ length: 41 }, (_, i) => `tse_${1000 + i}`).join(",");
  const tooManyResp = await handleIntradayRequest(
    new Request(`https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=${tooMany}`),
    {}, undefined, { fetchImpl: async () => { throw new Error("should not call"); }, cache: null, now: () => NOW },
  );
  assert.equal(tooManyResp.status, 400);
  assert.equal((await tooManyResp.json()).code, "too_many_symbols");

  const fallbackFetch = async (url) => {
    if (url.startsWith("https://mis.twse.com.tw/")) {
      return new Response("unavailable", { status: 503 });
    }
    return new Response(JSON.stringify({
      chart: {
        result: [{
          meta: {
            chartPreviousClose: 1000,
            regularMarketPrice: 1020,
            regularMarketDayHigh: 1025,
            regularMarketDayLow: 1005,
            regularMarketVolume: 12_000_000,
            regularMarketTime: 1790127000,
          },
          timestamp: [1790125200, 1790125500],
          indicators: { quote: [{ open: [1005, 1012], high: [1015, 1025], low: [1005, 1010], close: [1012, 1020], volume: [1_000_000, 1_000_000] }] },
        }],
      },
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  const fbResp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=tse_2330"),
    {}, undefined, { fetchImpl: fallbackFetch, cache: null, now: () => NOW_SESSION },
  );
  assert.equal(fbResp.status, 200);
  const fbBody = await fbResp.json();
  assert.equal(fbBody.fallback, true);
  assert.equal(fbBody.source, "Yahoo Finance");
  assert.equal(fbBody.quotes.tse_2330.price, 1020);
  assert.equal(fbBody.quotes.tse_2330.price_source, "yahoo_fallback");
});

test("/intraday/chart returns 5m bars with VWAP and rejects unsupported otc_o00", async () => {
  const badOtc = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/chart?symbol=otc_o00"),
    {}, undefined, { fetchImpl: async () => { throw new Error("should not call"); }, cache: null, now: () => NOW },
  );
  assert.equal(badOtc.status, 400);

  const fetchImpl = async (url) => {
    assert.match(url, /2330\.TW\?interval=5m&range=1d$/);
    return new Response(JSON.stringify({
      chart: {
        result: [{
          meta: {
            chartPreviousClose: 1000,
            regularMarketPrice: 1020,
            regularMarketDayHigh: 1025,
            regularMarketDayLow: 1005,
            regularMarketVolume: 15_000_000,
            regularMarketTime: 1790127000,
          },
          timestamp: [1790125200, 1790125500, 1790125800],
          indicators: {
            quote: [{
              open: [1005, 1010, 1015],
              high: [1012, 1018, 1025],
              low: [1005, 1008, 1014],
              close: [1010, 1015, 1020],
              volume: [1_000_000, 2_000_000, 1_000_000],
            }],
          },
        }],
      },
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  const resp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/chart?symbol=tse_2330"),
    {}, undefined, { fetchImpl, cache: null, now: () => NOW },
  );
  assert.equal(resp.status, 200);
  assert.match(resp.headers.get("Cache-Control"), /s-maxage=600/);
  const chart = await resp.json();
  assert.equal(chart.vwap, 1015);
  assert.equal(chart.points.length, 3);
  assert.equal(chart.day_volume_lots, 15000);
});

test("/intraday/market-board merges TWSE+TPEx, handles -- sector pct, and degrades fail-soft", async () => {
  const twseStocks = [
    { Date: "1150923", Code: "2330", Name: "台積電", TradeVolume: "30,000,000", TradeValue: "30,600,000,000", ClosingPrice: "1,020.00", Change: "+20.00" },
    { Date: "1150923", Code: "2603", Name: "長榮", TradeVolume: "15,000,000", TradeValue: "3,000,000,000", ClosingPrice: "200.00", Change: "-5.00" },
  ];
  const twseIndices = [
    { 指數: "半導體類指數", 收盤指數: "650.00", 漲跌: "+", 漲跌點數: "12.50", 漲跌百分比: "1.96" },
    { 指數: "航運類指數", 收盤指數: "200.00", 漲跌: "-", 漲跌點數: "0.02", 漲跌百分比: "--" },
  ];

  // TPEx fails while TWSE succeeds -> fail-soft 200
  const twseOnlyFetch = async (url) => {
    if (url === TWSE_DAILY) {
      return new Response(JSON.stringify(twseStocks), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    if (url === TWSE_MI_INDEX) {
      return new Response(JSON.stringify(twseIndices), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    return new Response("tpex down", { status: 503 });
  };

  const resp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/market-board"),
    {}, undefined, { fetchImpl: twseOnlyFetch, cache: null, now: () => NOW },
  );
  assert.equal(resp.status, 200);
  const body = await resp.json();
  assert.equal(body.sources.twse.status, "ok");
  assert.equal(body.sources.tpex.status, "unavailable");
  assert.equal(body.breadth.advancers, 1);
  assert.equal(body.breadth.decliners, 1);
  assert.equal(body.sectors.length, 2);
  assert.equal(body.sectors[1].name, "航運");
  assert.equal(body.sectors[1].change_pct, -0.01);

  // Both TWSE and TPEx fail -> 503 no-store
  const allFail = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/market-board"),
    {}, undefined, { fetchImpl: async () => new Response("down", { status: 503 }), cache: null, now: () => NOW },
  );
  assert.equal(allFail.status, 503);
  assert.equal(allFail.headers.get("Cache-Control"), "no-store");
  // Degraded market-board uses shorter TTL than full dual-market response
  assert.match(resp.headers.get("Cache-Control"), /s-maxage=60/);
});

test("rejects cross-exchange index keys, missing symbols, and skips null Yahoo timestamps", async () => {
  const noCall = async () => { throw new Error("should not call upstream"); };
  for (const url of [
    "https://twn-stock-market-analysis.pages.dev/intraday/quotes",
    "https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=otc_t00",
    "https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=tse_o00",
    "https://twn-stock-market-analysis.pages.dev/intraday/chart?symbol=otc_t00",
    "https://twn-stock-market-analysis.pages.dev/intraday/chart?symbol=tse_o00",
    "https://twn-stock-market-analysis.pages.dev/intraday/chart",
  ]) {
    const resp = await handleIntradayRequest(new Request(url), {}, undefined, { fetchImpl: noCall, cache: null, now: () => NOW });
    assert.equal(resp.status, 400, `expected 400 for ${url}`);
    assert.equal(resp.headers.get("Cache-Control"), "no-store");
  }

  // Null/zero/negative/out-of-range timestamps in Yahoo payload must be skipped without throwing RangeError
  const nullTsFetch = async () => new Response(JSON.stringify({
    chart: {
      result: [{
        meta: { chartPreviousClose: 100, regularMarketPrice: 102, regularMarketTime: 1e20 },
        timestamp: [null, 0, -5, 1e20, 1790125200],
        indicators: { quote: [{ open: [100, 100, 100, 100, 101], high: [101, 101, 101, 101, 103], low: [99, 99, 99, 99, 100], close: [100, 100, 100, 100, 102], volume: [1000, 1000, 1000, 1000, 2000] }] },
      }],
    },
  }), { status: 200, headers: { "Content-Type": "application/json" } });

  const chartResp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/chart?symbol=tse_2330"),
    {}, undefined, { fetchImpl: nullTsFetch, cache: null, now: () => NOW },
  );
  assert.equal(chartResp.status, 200);
  const chart = await chartResp.json();
  assert.equal(chart.points.length, 1);
  assert.equal(chart.points[0].time, 1790125200);
  assert.equal(chart.market_time, null);
});

test("empty MIS quotes are never edge-cached and malformed TWSE daily rows fail closed", async () => {
  let cacheWrites = 0;
  const cache = {
    async match() { return null; },
    async put() { cacheWrites += 1; },
  };
  const emptyMisResp = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/quotes?symbols=tse_2330"),
    {}, undefined, {
      fetchImpl: async () => new Response(JSON.stringify({ msgArray: [] }), { status: 200, headers: { "Content-Type": "application/json" } }),
      cache,
      now: () => NOW,
    },
  );
  assert.equal(emptyMisResp.status, 200);
  assert.equal(emptyMisResp.headers.get("Cache-Control"), "no-store");
  assert.equal(cacheWrites, 0);

  // TWSE payload with only invalid/non-equity rows + unavailable TPEx -> 503
  const malformedTwse = await handleIntradayRequest(
    new Request("https://twn-stock-market-analysis.pages.dev/intraday/market-board"),
    {}, undefined, {
      fetchImpl: async (url) => {
        if (url === TWSE_DAILY) {
          return new Response(JSON.stringify([{ Code: "BAD", Name: "", ClosingPrice: "--" }]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response("down", { status: 503 });
      },
      cache: null,
      now: () => NOW,
    },
  );
  assert.equal(malformedTwse.status, 503);
  assert.equal(malformedTwse.headers.get("Cache-Control"), "no-store");
});
