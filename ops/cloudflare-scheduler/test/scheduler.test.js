import assert from "node:assert/strict";
import test from "node:test";

import worker, {
  CRON_ROUTES,
  TWSE_OPENAPI_HOLIDAY_URL,
  TWSE_RWD_HOLIDAY_URL,
  handleScheduled,
  isTaiwanTradingDay,
  parseTwseDateIso,
} from "../src/index.js";

test("parseTwseDateIso supports ROC 7-digit, ISO, and compact AD formats", () => {
  assert.equal(parseTwseDateIso("1151225"), "2026-12-25");
  assert.equal(parseTwseDateIso("2026-12-25"), "2026-12-25");
  assert.equal(parseTwseDateIso("20261225"), "2026-12-25");
  assert.equal(parseTwseDateIso("invalid"), null);
});

test("Dec 25 OpenAPI year rollover falls back to TWSE RWD 2026 schedule and skips dispatch", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url === TWSE_OPENAPI_HOLIDAY_URL) {
      // Simulate TWSE OpenAPI already rolled over to 2027 (ROC 116)
      return new Response(
        JSON.stringify([{ Date: "1160101", Name: "開國紀念日", Description: "依規定放假1日。" }]),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.startsWith(`${TWSE_RWD_HOLIDAY_URL}?date=20260101`)) {
      return new Response(
        JSON.stringify({
          stat: "ok",
          data: [["2026-12-25", "行憲紀念日", "依規定放假1日。"]],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    throw new Error(`unexpected URL: ${url}`);
  };

  const result = await handleScheduled(
    { cron: "55 5 * * 1-5" },
    { GITHUB_OWNER: "ayakasanma", GITHUB_REPO: "twn_stock_market_analysis", GITHUB_TOKEN: "tok" },
    { fetchImpl, now: new Date("2026-12-25T05:55:00.000Z") }
  );

  assert.equal(result.dispatched, false);
  assert.equal(result.reason, "official_closed");
  assert.equal(result.calendarSource, "twse_rwd_year");
  assert.equal(calls.length, 2);
});

test("weekday trading day dispatches exact workflow with GitHub API headers", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url === TWSE_OPENAPI_HOLIDAY_URL) {
      return new Response(
        JSON.stringify([{ Date: "1151225", Name: "行憲紀念日", Description: "依規定放假1日。" }]),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.includes("/actions/workflows/deploy-cloudflare-pages.yml/dispatches")) {
      return new Response(null, { status: 204 });
    }
    throw new Error(`unexpected URL: ${url}`);
  };

  const result = await handleScheduled(
    { cron: "15 9 * * 1-5" },
    {
      GITHUB_OWNER: "ayakasanma",
      GITHUB_REPO: "twn_stock_market_analysis",
      GITHUB_REF: "main",
      GITHUB_TOKEN: "secret-pat",
    },
    { fetchImpl, now: new Date("2026-12-24T09:15:00.000Z") }
  );

  assert.equal(result.dispatched, true);
  assert.equal(result.workflow, "deploy-cloudflare-pages.yml");
  assert.deepEqual(result.inputs, { refresh_mode: "daily" });
  const dispatchCall = calls.find((c) => c.url.includes("/dispatches"));
  assert.ok(dispatchCall);
  assert.equal(dispatchCall.init.method, "POST");
  assert.equal(dispatchCall.init.headers.Authorization, "Bearer secret-pat");
  assert.equal(dispatchCall.init.headers["X-GitHub-Api-Version"], "2022-11-28");
  assert.deepEqual(JSON.parse(dispatchCall.init.body), {
    ref: "main",
    inputs: { refresh_mode: "daily" },
  });
});

test("Saturday TDCC schedule dispatches without weekday holiday check", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return new Response(null, { status: 204 });
  };
  const result = await handleScheduled(
    { cron: "30 1 * * 6" },
    { GITHUB_OWNER: "ayakasanma", GITHUB_REPO: "twn_stock_market_analysis", GITHUB_TOKEN: "tok" },
    { fetchImpl, now: new Date("2026-12-26T01:30:00.000Z") }
  );
  assert.equal(result.dispatched, true);
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /deploy-cloudflare-pages\.yml\/dispatches$/);
});

test("TWSE calendar failure fails open so real trading days are not skipped", async () => {
  const fetchImpl = async () => {
    throw new Error("network down");
  };
  const status = await isTaiwanTradingDay("2026-12-24", fetchImpl);
  assert.equal(status.tradingDay, true);
  assert.match(status.reason, /^calendar_fallback:/);
});

test("CRON_ROUTES fits within Cloudflare Workers Free 5-cron cap and fetch returns 404", async () => {
  assert.ok(Object.keys(CRON_ROUTES).length <= 5);
  const resp = await worker.fetch(new Request("https://example.invalid/"));
  assert.equal(resp.status, 404);
  assert.equal(resp.headers.get("Cache-Control"), "no-store");
});

test("handleScheduled rejects Object.prototype cron keys without dispatching", async () => {
  let called = 0;
  const fetchImpl = async () => {
    called += 1;
    throw new Error("should not call fetch for unmapped prototype cron");
  };
  for (const badCron of ["constructor", "toString", "__proto__", "valueOf", "hasOwnProperty"]) {
    const result = await handleScheduled(
      { cron: badCron },
      { GITHUB_OWNER: "ayakasanma", GITHUB_REPO: "twn_stock_market_analysis", GITHUB_TOKEN: "tok" },
      { fetchImpl, now: new Date("2026-12-24T09:15:00.000Z") }
    );
    assert.equal(result.dispatched, false);
    assert.equal(result.reason, `unmapped_cron:${badCron}`);
  }
  assert.equal(called, 0);
});

test("parseTwseDateIso rejects impossible calendar dates and accepts valid leap days", () => {
  assert.equal(parseTwseDateIso("1150230"), null);
  assert.equal(parseTwseDateIso("2026-13-45"), null);
  assert.equal(parseTwseDateIso("2026-02-29"), null);
  assert.equal(parseTwseDateIso("20260431"), null);
  assert.equal(parseTwseDateIso("1150001"), null);
  assert.equal(parseTwseDateIso("2024-02-29"), "2024-02-29");
  assert.equal(parseTwseDateIso("1130229"), "2024-02-29");
  assert.equal(parseTwseDateIso("20240229"), "2024-02-29");
});

test("handleScheduled falls back to main when GITHUB_REF is whitespace-only", async () => {
  let dispatchedBody = null;
  const fetchImpl = async (url, init = {}) => {
    if (String(url).startsWith("https://api.github.com/")) {
      dispatchedBody = JSON.parse(init.body);
      return new Response(null, { status: 204 });
    }
    return new Response(
      JSON.stringify([{ Date: "1150101", Name: "開國紀念日", Description: "休市" }]),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };
  const result = await handleScheduled(
    { cron: "30 1 * * 6" },
    { GITHUB_OWNER: "acme", GITHUB_REPO: "stocks", GITHUB_REF: "   ", GITHUB_TOKEN: "tok" },
    { fetchImpl, now: new Date("2026-08-15T01:30:00Z") },
  );
  assert.equal(result.dispatched, true);
  assert.equal(result.ref, "main");
  assert.equal(dispatchedBody.ref, "main");

  dispatchedBody = null;
  const customResult = await handleScheduled(
    { cron: "30 1 * * 6" },
    { GITHUB_OWNER: "acme", GITHUB_REPO: "stocks", GITHUB_REF: "  release/v2  ", GITHUB_TOKEN: "tok" },
    { fetchImpl, now: new Date("2026-08-15T01:30:00Z") },
  );
  assert.equal(customResult.dispatched, true);
  assert.equal(customResult.ref, "release/v2");
  assert.equal(dispatchedBody.ref, "release/v2");
});

