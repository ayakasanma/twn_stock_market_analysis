import assert from "node:assert/strict";
import test from "node:test";
import { cachedFetch, invalidate, peek } from "./apiCache.js";

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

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
