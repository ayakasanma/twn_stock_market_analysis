import assert from "node:assert/strict";
import test from "node:test";
import { cachedFetch, fetchJson, invalidate, invalidatePrefix, peek, MAX_CACHE_ENTRIES } from "./apiCache.js";

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

test("cache bounds completed entries and keeps recently visited data", async () => {
  for (let i = 0; i < MAX_CACHE_ENTRIES; i++) {
    await cachedFetch(`bounded/${i}`, () => i);
  }
  await cachedFetch("bounded/0", () => assert.fail("must reuse cached data"));
  await cachedFetch("bounded/new", () => "new");
  assert.equal(peek("bounded/0"), 0);
  assert.equal(peek("bounded/1"), undefined);
  assert.equal(peek("bounded/new"), "new");
  invalidatePrefix("bounded/");
});

test("concurrent readers share one request", async () => {
  const request = deferred();
  let calls = 0;
  const fetcher = () => { calls++; return request.promise; };
  const first = cachedFetch("shared", fetcher);
  const second = cachedFetch("shared", fetcher);
  request.resolve("result");
  assert.deepEqual(await Promise.all([first, second]), ["result", "result"]);
  assert.equal(calls, 1);
  invalidate("shared");
});

test("late old response cannot overwrite a forced refresh", async () => {
  const old = deferred();
  const first = cachedFetch("refresh", () => old.promise);
  await cachedFetch("refresh", () => "new", { force: true });
  old.resolve("old");
  await first;
  assert.equal(peek("refresh"), "new");
  invalidate("refresh");
});

test("invalidating an in-flight request keeps the cache invalid", async () => {
  const old = deferred();
  const first = cachedFetch("invalidated", () => old.promise);
  invalidate("invalidated");
  old.resolve("old");
  await first;
  assert.equal(peek("invalidated"), undefined);
});

test("failed initial fetch does not retain an empty LRU slot", async () => {
  for (let i = 0; i < MAX_CACHE_ENTRIES; i++) {
    await cachedFetch(`slot/${i}`, () => i);
  }
  await assert.rejects(() => cachedFetch("slot/fail", () => Promise.reject(new Error("boom"))));
  assert.equal(peek("slot/fail"), undefined);
  // slot/0 would be evicted if the failed entry were kept; after cleanup all 64 slots stay usable.
  await cachedFetch("slot/after", () => "ok");
  assert.equal(peek("slot/after"), "ok");
  invalidatePrefix("slot/");
});

test("cachedFetch default fetcher forwards force reload and fetchJson rejects corrupt HTTP 200 JSON", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    if (String(url).includes("corrupt")) {
      return new Response("{broken", { status: 200, headers: { "Content-Type": "application/json" } });
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  try {
    const data = await cachedFetch("/api/health", { force: true });
    assert.deepEqual(data, { ok: true });
    assert.equal(calls[0].init.cache, "reload");
    await assert.rejects(() => fetchJson("/api/corrupt"), /資料格式解析失敗/);
  } finally {
    globalThis.fetch = originalFetch;
    invalidate("/api/health");
  }
});

test("fetchJson handles HTTP error with JSON null body without TypeError", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response("null", { status: 500, headers: { "Content-Type": "application/json" } });
    await assert.rejects(
      () => fetchJson("/api/null-error"),
      (err) => {
        assert.equal(err instanceof Error, true);
        assert.equal(err.message, "HTTP 500");
        assert.equal(err.status, 500);
        return true;
      },
    );

    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: "upstream timeout" }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      });
    await assert.rejects(
      () => fetchJson("/api/detail-error"),
      (err) => {
        assert.equal(err instanceof Error, true);
        assert.equal(err.message, "upstream timeout");
        assert.equal(err.status, 503);
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

