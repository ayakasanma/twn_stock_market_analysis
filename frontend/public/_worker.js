// The only dynamic route on this Pages site. Keep _routes.json restricted so
// the large static-api tree continues to use unlimited static asset requests.
const SOURCE = "TPEx OpenAPI";
const SOURCE_URL = "https://www.tpex.org.tw/openapi/";
const ROUTE = "/intraday/tpex-board";
const ENDPOINTS = Object.freeze({
  gainers: "https://www.tpex.org.tw/openapi/v1/tpex_active_advanced",
  decliners: "https://www.tpex.org.tw/openapi/v1/tpex_active_declined",
  active: "https://www.tpex.org.tw/openapi/v1/tpex_active_dollar_volume",
});
const FETCH_TIMEOUT_MS = 5_000;
const MAX_RESPONSE_BYTES = 128_000;
const MAX_SOURCE_AGE_DAYS = 14;
const EDGE_TTL_SECONDS = 600;

class BoardError extends Error {
  constructor(code, status = 502) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

function jsonResponse(body, status, cacheControl) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": cacheControl,
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function taipeiDate(now) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const pick = (type) => parts.find((part) => part.type === type)?.value;
  return `${pick("year")}-${pick("month")}-${pick("day")}`;
}

function dateFromSource(value, today) {
  if (typeof value !== "string" || !/^\d{8}$/.test(value)) {
    throw new BoardError("invalid_source_date");
  }
  const iso = `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`;
  const millis = Date.parse(`${iso}T00:00:00.000Z`);
  const todayMillis = Date.parse(`${today}T00:00:00.000Z`);
  if (!Number.isFinite(millis) || new Date(millis).toISOString().slice(0, 10) !== iso ||
      millis > todayMillis || todayMillis - millis > MAX_SOURCE_AGE_DAYS * 86_400_000) {
    throw new BoardError("invalid_source_date");
  }
  return iso;
}

function numeric(value, { positive = false, nonnegative = false, percent = false } = {}) {
  if (typeof value !== "string" && typeof value !== "number") {
    throw new BoardError("invalid_source_row");
  }
  const normalized = String(value).trim().replaceAll(",", "");
  const pattern = percent ? /^[+-]?\d+(?:\.\d+)?%?$/ : /^[+-]?\d+(?:\.\d+)?$/;
  if (!pattern.test(normalized)) throw new BoardError("invalid_source_row");
  const result = Number(percent ? normalized.replace(/%$/, "") : normalized);
  if (!Number.isFinite(result) || !Number.isSafeInteger(Math.trunc(result)) ||
      (positive && result <= 0) || (nonnegative && result < 0)) {
    throw new BoardError("invalid_source_row");
  }
  return result;
}

function parseRow(raw, kind) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new BoardError("invalid_source_row");
  }
  const stockId = String(raw.SecuritiesCompanyCode ?? "").trim();
  const name = String(raw.CompanyName ?? "").trim();
  if (!/^\d{4}$/.test(stockId) || !name || name.length > 80 || /[\u0000-\u001f]/.test(name)) {
    throw new BoardError("invalid_source_row");
  }
  const row = {
    stock_id: stockId,
    name,
    price: null,
    change: null,
    change_pct: null,
    volume_lots: null,
    trade_amount: null,
  };
  if (kind === "active") {
    // The official field is NumberOfThousandSharesTraded: 1,000 shares = 1 lot.
    row.volume_lots = numeric(raw.NumberOfThousandSharesTraded, { positive: true });
    row.trade_amount = numeric(raw.TradeAmount, { positive: true });
  } else {
    row.price = numeric(raw.ClosingPrice, { positive: true });
    row.change = numeric(kind === "gainers" ? raw.Up : raw.Down);
    row.change_pct = numeric(kind === "gainers" ? raw.UpRatio : raw.DownRatio, { percent: true });
    if ((kind === "gainers" && (row.change < 0 || row.change_pct < 0)) ||
        (kind === "decliners" && (row.change > 0 || row.change_pct > 0))) {
      throw new BoardError("invalid_source_row");
    }
  }
  return row;
}

async function boundedJson(response) {
  const declaredLength = Number(response.headers.get("Content-Length"));
  if (Number.isFinite(declaredLength) && declaredLength > MAX_RESPONSE_BYTES) {
    throw new BoardError("invalid_source_response");
  }
  if (!response.body) throw new BoardError("invalid_source_response");
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_RESPONSE_BYTES) throw new BoardError("invalid_source_response");
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    throw new BoardError("invalid_source_response");
  }
}

function parseModifiedHeader(value, now) {
  if (!value) return null;
  const millis = Date.parse(value);
  if (!Number.isFinite(millis) || millis > now.getTime() + 120_000) return null;
  return new Date(millis).toISOString();
}

async function fetchBoard(kind, today, fetchImpl, now) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  try {
    // The URL is chosen only from this fixed allowlist; no user input reaches TPEx.
    const response = await fetchImpl(ENDPOINTS[kind], {
      headers: { Accept: "application/json" },
      // Workers do not implement redirect:"error"; manual keeps the fixed
      // upstream allowlist intact because any 3xx fails the !response.ok gate.
      redirect: "manual",
      signal: controller.signal,
    });
    if (!response.ok) throw new BoardError("upstream_unavailable", 503);
    if (!/^application\/json(?:\s*;|$)/i.test(response.headers.get("Content-Type") ?? "")) {
      throw new BoardError("invalid_source_response");
    }
    const rawRows = await boundedJson(response);
    if (!Array.isArray(rawRows) || rawRows.length < 1 || rawRows.length > 100) {
      throw new BoardError("invalid_source_response");
    }
    const dates = new Set(rawRows.map((row) => dateFromSource(row?.Date, today)));
    if (dates.size !== 1) throw new BoardError("mixed_source_dates");
    const rows = rawRows.map((row) => parseRow(row, kind));
    if (new Set(rows.map((row) => row.stock_id)).size !== rows.length) {
      throw new BoardError("duplicate_source_rows");
    }
    // OpenAPI arrays are stock-code ordered, not rank ordered. Sort the
    // validated numeric measure before callers take a top-ten slice.
    const metric = kind === "active" ? "trade_amount" : "change_pct";
    const direction = kind === "decliners" ? 1 : -1;
    rows.sort((a, b) => direction * (a[metric] - b[metric]) || a.stock_id.localeCompare(b.stock_id));
    return {
      as_of: [...dates][0],
      rows,
      modified_at: parseModifiedHeader(response.headers.get("Last-Modified"), now),
    };
  } catch (error) {
    if (error instanceof BoardError) throw error;
    if (controller.signal.aborted || error?.name === "AbortError") {
      throw new BoardError("upstream_timeout", 504);
    }
    throw new BoardError("upstream_unavailable", 503);
  } finally {
    clearTimeout(timeout);
  }
}

export async function handleIntradayRequest(request, env, ctx, {
  fetchImpl = globalThis.fetch,
  cache = globalThis.caches?.default,
  now = () => new Date(),
} = {}) {
  const url = new URL(request.url);
  if (url.pathname !== ROUTE) return env.ASSETS.fetch(request);
  if (request.method !== "GET") {
    const response = jsonResponse({ status: "error", code: "method_not_allowed" }, 405, "no-store");
    response.headers.set("Allow", "GET");
    return response;
  }

  // Queries never control the upstream URL or create separate edge cache keys.
  const cacheKey = new Request(`${url.origin}${ROUTE}`);
  if (cache) {
    try {
      const hit = await cache.match(cacheKey);
      if (hit) return hit;
    } catch {
      // Cache availability is optional; validation still runs before returning data.
    }
  }

  try {
    const checkedAt = now();
    const today = taipeiDate(checkedAt);
    const [gainers, decliners, active] = await Promise.all([
      fetchBoard("gainers", today, fetchImpl, checkedAt),
      fetchBoard("decliners", today, fetchImpl, checkedAt),
      fetchBoard("active", today, fetchImpl, checkedAt),
    ]);
    if (new Set([gainers.as_of, decliners.as_of, active.as_of]).size !== 1) {
      throw new BoardError("mixed_source_dates");
    }
    const modified = [gainers.modified_at, decliners.modified_at, active.modified_at];
    const hasAllModified = modified.every(Boolean);
    const response = jsonResponse({
      source: SOURCE,
      source_url: SOURCE_URL,
      as_of: gainers.as_of,
      fetched_at: now().toISOString(),
      source_modified_at: hasAllModified ? modified.reduce((a, b) => a < b ? a : b) : null,
      source_modified_at_latest: hasAllModified ? modified.reduce((a, b) => a > b ? a : b) : null,
      rankings: {
        gainers: gainers.rows,
        decliners: decliners.rows,
        active: active.rows,
      },
    }, 200, `public, max-age=60, s-maxage=${EDGE_TTL_SECONDS}`);
    if (cache) {
      try {
        const write = cache.put(cacheKey, response.clone());
        if (ctx?.waitUntil) ctx.waitUntil(write.catch(() => {}));
        else await write.catch(() => {});
      } catch {
        // A failed optional cache write must not turn verified data into a 500.
      }
    }
    return response;
  } catch (error) {
    const failure = error instanceof BoardError ? error : new BoardError("internal_error", 503);
    return jsonResponse({
      status: "unavailable",
      source: SOURCE,
      checked_at: now().toISOString(),
      code: failure.code,
    }, failure.status, "no-store");
  }
}

export default {
  fetch(request, env, ctx) {
    return handleIntradayRequest(request, env, ctx);
  },
};
