// 簡易前端 API 快取：避免切頁重新抓取資料
// - cachedFetch(key, fetcher, { force, ttlMs }) 會先看快取命中
// - 同一個 key 若有 in-flight request 會共用 promise，避免重複打 API
// - 使用者按「重新載入」時傳 force: true 重新抓
const cache = new Map(); // key -> { data, ts, promise }
const DEFAULT_TTL = 10 * 60 * 1000; // 10 分鐘
export const MAX_CACHE_ENTRIES = 64;
function touch(key, entry) {
  cache.delete(key);
  cache.set(key, entry);
}
function trimCache() {
  for (const [key, entry] of cache) {
    if (cache.size <= MAX_CACHE_ENTRIES) break;
    // Keep in-flight requests shared; trim again as each request settles.
    if (!entry.promise) cache.delete(key);
  }
}
export const isStaticApiMode = import.meta.env?.VITE_STATIC_API === "true";
const STATIC_API_BASE = import.meta.env?.VITE_STATIC_API_BASE || "/static-api";

export function staticApiSlug(url) {
  const raw = String(url ?? "").replace(/^https?:\/\/[^/]+/i, "");
  return raw
    .replace(/^\/+/, "")
    .replace(/[^0-9A-Za-z._-]+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_+|_+$/g, "") || "root";
}

function staticApiUrl(url) {
  return `${STATIC_API_BASE.replace(/\/$/, "")}/${staticApiSlug(url)}.json`;
}

export async function cachedFetch(key, fetcherOrOptions, options = {}) {
  let fetcher = fetcherOrOptions;
  let opts = options;
  if (typeof fetcherOrOptions !== "function") {
    opts = fetcherOrOptions || {};
    fetcher = null;
  }
  const { force = false, ttlMs = DEFAULT_TTL } = opts;
  const runFetch = fetcher || (() => fetchJson(key, { force }));
  const now = Date.now();
  const entry = cache.get(key);

  if (!force && entry) {
    // 有回傳完成的資料且尚未過期
    if (entry.data !== undefined && now - entry.ts < ttlMs) {
      touch(key, entry);
      return entry.data;
    }
    // 正在抓取中（共享 promise）
    if (entry.promise) {
      return entry.promise;
    }
  }

  const p = Promise.resolve()
    .then(() => runFetch())
    .then((data) => {
      // An older response must not undo a refresh or repopulate invalidated data.
      if (cache.get(key)?.promise === p) {
        touch(key, { data, ts: Date.now(), promise: null });
        trimCache();
      }
      return data;
    })
    .catch((err) => {
      // 失敗不寫入快取，下一次會重試；若原本就無資料則移除空槽避免浪費 LRU 名額
      const cur = cache.get(key);
      if (cur && cur.promise === p) {
        if (cur.data === undefined) {
          cache.delete(key);
        } else {
          cache.set(key, { ...cur, promise: null });
        }
        trimCache();
      }
      throw err;
    });

  cache.set(key, { data: entry?.data, ts: entry?.ts || 0, promise: p });
  trimCache();
  return p;
}

export function invalidate(key) {
  cache.delete(key);
}

export function invalidatePrefix(prefix) {
  for (const k of Array.from(cache.keys())) {
    if (k.startsWith(prefix)) cache.delete(k);
  }
}

export function peek(key) {
  const e = cache.get(key);
  return e?.data;
}

export async function fetchJson(url, init) {
  const { force = false, ...requestInit } = init || {};
  const method = String(requestInit.method || "GET").toUpperCase();
  let target = url;
  let effectiveInit = requestInit;

  if (isStaticApiMode && String(url).startsWith("/api/")) {
    if (method !== "GET" && method !== "HEAD") {
      throw new Error("靜態免費版不支援寫入或即時重算；請等待每日資料排程更新。");
    }
    target = staticApiUrl(url);
    if (force) target = `${target}?refresh=${Date.now()}`;
    effectiveInit = {
      ...requestInit,
      method: "GET",
      cache: force ? "reload" : (requestInit.cache || "default"),
    };
  } else if (force) {
    effectiveInit = { ...requestInit, cache: "reload" };
  }

  const res = await fetch(target, effectiveInit);
  const contentType = res.headers.get("content-type") || "";
  if (!res.ok) {
    const errBody = await res.json().catch(() => ({}));
    const err = new Error(errBody?.detail || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  if (isStaticApiMode && String(url).startsWith("/api/") && !contentType.includes("application/json")) {
    throw new Error(`靜態快取尚未包含 ${url}`);
  }
  let json;
  try {
    json = await res.json();
  } catch {
    throw new Error(`資料格式解析失敗（${url}）`);
  }
  if (isStaticApiMode && json?._static_export_error) {
    throw new Error(`本次靜態資料更新失敗：${json._static_export_error}`);
  }
  return json;
}

export async function fetchStaticManifest({ force = false } = {}) {
  if (!isStaticApiMode) return null;
  const base = STATIC_API_BASE.replace(/\/$/, "");
  const manifestKey = "__static_manifest__";
  try {
    return await cachedFetch(
      manifestKey,
      async () => {
        const target = force ? `${base}/_manifest.json?refresh=${Date.now()}` : `${base}/_manifest.json`;
        const res = await fetch(target, { cache: force ? "reload" : "default" });
        const contentType = res.headers.get("content-type") || "";
        if (!res.ok || !contentType.includes("application/json")) return null;
        return await res.json();
      },
      { force, ttlMs: 5 * 60 * 1000 },
    );
  } catch {
    return null;
  }
}
