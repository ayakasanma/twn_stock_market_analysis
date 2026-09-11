import assert from "node:assert/strict";
import test from "node:test";
import { cachedFetch, invalidate, invalidatePrefix, peek, MAX_CACHE_ENTRIES } from "./apiCache.js";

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
