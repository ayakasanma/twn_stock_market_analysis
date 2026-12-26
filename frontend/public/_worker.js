// Dynamic Cloudflare Pages Functions routes for /intraday/*.
// Keep _routes.json restricted to these four paths so the large /static-api tree
// continues to use unlimited static asset delivery.
const TPEX_SOURCE = "TPEx OpenAPI";
const TPEX_SOURCE_URL = "https://www.tpex.org.tw/openapi/";
const TWSE_OPENAPI_URL = "https://openapi.twse.com.tw/";
const MIS_SOURCE = "TWSE/TPEx MIS";
const MIS_SOURCE_URL = "https://mis.twse.com.tw/stock/index.jsp";
const YAHOO_SOURCE = "Yahoo Finance";

const ROUTE_TPEX_BOARD = "/intraday/tpex-board";
const ROUTE_MARKET_BOARD = "/intraday/market-board";
const ROUTE_QUOTES = "/intraday/quotes";
const ROUTE_CHART = "/intraday/chart";

const TPEX_ENDPOINTS = Object.freeze({
  gainers: "https://www.tpex.org.tw/openapi/v1/tpex_active_advanced",
  decliners: "https://www.tpex.org.tw/openapi/v1/tpex_active_declined",
  active: "https://www.tpex.org.tw/openapi/v1/tpex_active_dollar_volume",
});

const TWSE_ENDPOINTS = Object.freeze({
  dailyAll: "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
  miIndex: "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX",
});

const SECTOR_WHITELIST = [
  "半導體類指數",
  "電子工業類指數",
  "電腦及週邊設備類指數",
  "電子零組件類指數",
  "通信網路類指數",
  "光電類指數",
  "其他電子類指數",
  "電子通路類指數",
  "電機機械類指數",
  "航運類指數",
  "金融保險類指數",
  "生技醫療類指數",
  "建材營造類指數",
  "資訊服務類指數",
  "鋼鐵類指數",
  "綠能環保類指數",
];

const USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const FETCH_TIMEOUT_MS = 5_000;
const MARKET_FETCH_TIMEOUT_MS = 8_000;
const MAX_TPEX_RESPONSE_BYTES = 128_000;
const MAX_TWSE_RESPONSE_BYTES = 2_500_000;
const MAX_QUOTES_RESPONSE_BYTES = 512_000;
const MAX_CHART_RESPONSE_BYTES = 512_000;
const MAX_SOURCE_AGE_DAYS = 14;
const EDGE_TTL_SECONDS = 600;
const MAX_QUOTE_SYMBOLS = 40;
const SYMBOL_KEY_PATTERN = /^(?:(tse)_(t00)|(otc)_(o00)|(tse|otc)_([0-9]{4,6}[A-Za-z]?))$/;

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

function taipeiParts(now) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    weekday: "short",
    hourCycle: "h23",
  }).formatToParts(now);
  const pick = (type) => parts.find((part) => part.type === type)?.value;
  return {
    date: `${pick("year")}-${pick("month")}-${pick("day")}`,
    hour: Number(pick("hour")),
    minute: Number(pick("minute")),
    weekday: pick("weekday"),
  };
}

function taipeiDate(now) {
  return taipeiParts(now).date;
}

function isTaipeiTradingWindow(now) {
  const { weekday, hour, minute } = taipeiParts(now);
  if (weekday === "Sat" || weekday === "Sun") return false;
  const clock = hour * 60 + minute;
  return clock >= 8 * 60 + 45 && clock <= 13 * 60 + 40;
}

function dateFromSource(value, today) {
  if (typeof value !== "string" || !/^\d{8}$/.test(value)) {
    throw new BoardError("invalid_source_date");
  }
  const iso = `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`;
  const millis = Date.parse(`${iso}T00:00:00.000Z`);
  const todayMillis = Date.parse(`${today}T00:00:00.000Z`);
  if (
    !Number.isFinite(millis) ||
    new Date(millis).toISOString().slice(0, 10) !== iso ||
    millis > todayMillis ||
    todayMillis - millis > MAX_SOURCE_AGE_DAYS * 86_400_000
  ) {
    throw new BoardError("invalid_source_date");
  }
  return iso;
}

function rocDateToIso(value) {
  const s = String(value || "").trim().replace(/[^0-9]/g, "");
  if (s.length === 7) {
    const year = Number(s.slice(0, 3)) + 1911;
    const month = s.slice(3, 5);
    const day = s.slice(5, 7);
    const iso = `${year}-${month}-${day}`;
    const ms = Date.parse(`${iso}T00:00:00.000Z`);
    if (Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === iso) {
      return iso;
    }
  }
  if (s.length === 8) {
    const iso = `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
    const ms = Date.parse(`${iso}T00:00:00.000Z`);
    if (Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === iso) {
      return iso;
    }
  }
  return null;
}

function numeric(value, { positive = false, nonnegative = false, percent = false } = {}) {
  if (typeof value !== "string" && typeof value !== "number") {
    throw new BoardError("invalid_source_row");
  }
  const normalized = String(value).trim().replaceAll(",", "");
  const pattern = percent ? /^[+-]?\d+(?:\.\d+)?%?$/ : /^[+-]?\d+(?:\.\d+)?$/;
  if (!pattern.test(normalized)) throw new BoardError("invalid_source_row");
  const result = Number(percent ? normalized.replace(/%$/, "") : normalized);
  if (
    !Number.isFinite(result) ||
    !Number.isSafeInteger(Math.trunc(result)) ||
    (positive && result <= 0) ||
    (nonnegative && result < 0)
  ) {
    throw new BoardError("invalid_source_row");
  }
  return result;
}

function softNumber(value) {
  if (value == null || typeof value === "boolean") return null;
  const s = String(value).trim().replaceAll(",", "").replace(/%$/, "");
  if (!s || s === "-" || s === "--" || s.startsWith("X")) return null;
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
}

function parseTpexRow(raw, kind) {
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
    market: "tpex",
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
    if (
      (kind === "gainers" && (row.change < 0 || row.change_pct < 0)) ||
      (kind === "decliners" && (row.change > 0 || row.change_pct > 0))
    ) {
      throw new BoardError("invalid_source_row");
    }
  }
  return row;
}

async function boundedJson(response, maxBytes = MAX_TPEX_RESPONSE_BYTES) {
  const declaredLength = Number(response.headers.get("Content-Length"));
  if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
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
      if (total > maxBytes) {
        await reader.cancel().catch(() => {});
        throw new BoardError("invalid_source_response");
      }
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

async function fetchJsonAllowlisted(url, {
  fetchImpl,
  timeoutMs = FETCH_TIMEOUT_MS,
  maxBytes = MAX_TPEX_RESPONSE_BYTES,
  headers = {},
  redirect = "manual",
}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(url, {
      headers: { Accept: "application/json", ...headers },
      redirect,
      signal: controller.signal,
    });
    if (!response.ok) throw new BoardError("upstream_unavailable", 503);
    if (!/^application\/json(?:\s*;|$)/i.test(response.headers.get("Content-Type") ?? "")) {
      throw new BoardError("invalid_source_response");
    }
    const payload = await boundedJson(response, maxBytes);
    return { payload, headers: response.headers };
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

async function fetchTpexBoardKind(kind, today, fetchImpl, now) {
  const { payload: rawRows, headers } = await fetchJsonAllowlisted(TPEX_ENDPOINTS[kind], {
    fetchImpl,
    timeoutMs: FETCH_TIMEOUT_MS,
    maxBytes: MAX_TPEX_RESPONSE_BYTES,
    headers: { "User-Agent": USER_AGENT },
    redirect: "manual",
  });
  if (!Array.isArray(rawRows) || rawRows.length < 1 || rawRows.length > 100) {
    throw new BoardError("invalid_source_response");
  }
  const dates = new Set(rawRows.map((row) => dateFromSource(row?.Date, today)));
  if (dates.size !== 1) throw new BoardError("mixed_source_dates");
  const rows = rawRows.map((row) => parseTpexRow(row, kind));
  if (new Set(rows.map((row) => row.stock_id)).size !== rows.length) {
    throw new BoardError("duplicate_source_rows");
  }
  // OpenAPI arrays are stock-code ordered, not rank ordered.
  const metric = kind === "active" ? "trade_amount" : "change_pct";
  const direction = kind === "decliners" ? 1 : -1;
  rows.sort((a, b) => direction * (a[metric] - b[metric]) || a.stock_id.localeCompare(b.stock_id));
  return {
    as_of: [...dates][0],
    rows,
    modified_at: parseModifiedHeader(headers.get("Last-Modified"), now),
  };
}

async function fetchTpexFull(today, fetchImpl, now) {
  const [gainers, decliners, active] = await Promise.all([
    fetchTpexBoardKind("gainers", today, fetchImpl, now),
    fetchTpexBoardKind("decliners", today, fetchImpl, now),
    fetchTpexBoardKind("active", today, fetchImpl, now),
  ]);
  if (new Set([gainers.as_of, decliners.as_of, active.as_of]).size !== 1) {
    throw new BoardError("mixed_source_dates");
  }
  const modified = [gainers.modified_at, decliners.modified_at, active.modified_at];
  const hasAllModified = modified.every(Boolean);
  // Strip `market` for legacy /intraday/tpex-board schema parity when needed.
  const stripMarket = (row) => {
    const { market: _ignored, ...rest } = row;
    return rest;
  };
  return {
    as_of: gainers.as_of,
    source_modified_at: hasAllModified ? modified.reduce((a, b) => (a < b ? a : b)) : null,
    source_modified_at_latest: hasAllModified ? modified.reduce((a, b) => (a > b ? a : b)) : null,
    rankings: {
      gainers: gainers.rows,
      decliners: decliners.rows,
      active: active.rows,
    },
    legacyRankings: {
      gainers: gainers.rows.map(stripMarket),
      decliners: decliners.rows.map(stripMarket),
      active: active.rows.map(stripMarket),
    },
  };
}

function parseOrderBookLevels(pricesRaw, lotsRaw) {
  if (!pricesRaw || !lotsRaw) return [];
  const prices = String(pricesRaw).split("_");
  const lots = String(lotsRaw).split("_");
  const levels = [];
  for (let i = 0; i < Math.min(prices.length, lots.length, 5); i += 1) {
    const price = softNumber(prices[i]);
    const lotCount = softNumber(lots[i]);
    if (price != null && price > 0 && lotCount != null && lotCount >= 0) {
      levels.push({ price, lots: Math.round(lotCount) });
    }
  }
  return levels;
}

export function normalizeMisQuote(item) {
  if (!item || typeof item !== "object") return null;
  const ex = String(item.ex || "").trim().toLowerCase();
  const code = String(item.c || "").trim();
  if ((ex !== "tse" && ex !== "otc") || !code) return null;
  const key = `${ex}_${code}`;
  const isIndex = code === "t00" || code === "o00";
  const prevClose = softNumber(item.y);
  const tradePrice = softNumber(item.z);
  const open = softNumber(item.o);
  const high = softNumber(item.h);
  const low = softNumber(item.l);
  const limitUp = softNumber(item.u);
  const limitDown = softNumber(item.w);
  const volumeLots = softNumber(item.v);
  const lastTradeLots = softNumber(item.tv);
  const bids = isIndex ? [] : parseOrderBookLevels(item.b, item.g);
  const asks = isIndex ? [] : parseOrderBookLevels(item.a, item.f);
  const bidTotalLots = bids.reduce((sum, lvl) => sum + lvl.lots, 0);
  const askTotalLots = asks.reduce((sum, lvl) => sum + lvl.lots, 0);
  const bookTotal = bidTotalLots + askTotalLots;
  const bidRatioPct = bookTotal > 0 ? Math.round((bidTotalLots / bookTotal) * 1000) / 10 : null;

  let price = tradePrice != null && tradePrice > 0 ? tradePrice : null;
  let priceSource = price != null ? "trade" : "unavailable";
  let indicativePrice = null;
  if (price == null) {
    const bestBid = bids[0]?.price ?? null;
    const bestAsk = asks[0]?.price ?? null;
    if (bestBid != null && bestAsk != null) {
      indicativePrice = Math.round(((bestBid + bestAsk) / 2) * 100) / 100;
      priceSource = "bid_ask_midpoint";
    } else if (bestBid != null || bestAsk != null) {
      indicativePrice = bestBid ?? bestAsk;
      priceSource = "bid_ask_indicative";
    }
  }
  const refPrice = price ?? indicativePrice;
  const change = refPrice != null && prevClose != null && prevClose > 0
    ? Math.round((refPrice - prevClose) * 10000) / 10000
    : null;
  const changePct = change != null && prevClose > 0
    ? Math.round((change / prevClose) * 10000) / 100
    : null;

  let limitState = null;
  if (!isIndex && price != null) {
    if (limitUp != null && limitUp > 0 && price >= limitUp - 1e-6) limitState = "limit_up";
    else if (limitDown != null && limitDown > 0 && price <= limitDown + 1e-6) limitState = "limit_down";
  }

  return {
    key,
    stock_id: code,
    name: String(item.n || item.nf || code).trim(),
    market: ex === "tse" ? "twse" : "tpex",
    is_index: isIndex,
    price,
    indicative_price: indicativePrice,
    price_source: priceSource,
    prev_close: prevClose,
    open: open != null && open > 0 ? open : null,
    high: high != null && high > 0 ? high : null,
    low: low != null && low > 0 ? low : null,
    limit_up: !isIndex && limitUp != null && limitUp > 0 ? limitUp : null,
    limit_down: !isIndex && limitDown != null && limitDown > 0 ? limitDown : null,
    limit_state: limitState,
    change,
    change_pct: changePct,
    volume_lots: volumeLots != null && volumeLots >= 0 ? Math.round(volumeLots) : null,
    last_trade_lots: lastTradeLots != null && lastTradeLots >= 0 ? Math.round(lastTradeLots) : null,
    trade_date: rocDateToIso(item.d),
    trade_time: typeof item.t === "string" && /^\d{2}:\d{2}:\d{2}$/.test(item.t.trim()) ? item.t.trim() : null,
    bids,
    asks,
    bid_total_lots: bidTotalLots,
    ask_total_lots: askTotalLots,
    bid_ratio_pct: bidRatioPct,
  };
}

function normalizeSymbolKey(raw) {
  const match = SYMBOL_KEY_PATTERN.exec(raw);
  if (!match) return null;
  if (match[1] && match[2]) return `${match[1]}_${match[2]}`;
  if (match[3] && match[4]) return `${match[3]}_${match[4]}`;
  return `${match[5]}_${match[6].toUpperCase()}`;
}

function parseRequestedSymbols(rawParam) {
  if (!rawParam) return [];
  const seen = new Set();
  const list = [];
  for (const token of String(rawParam).split(",")) {
    const raw = token.trim();
    if (!raw) continue;
    const normalized = normalizeSymbolKey(raw);
    if (!normalized) throw new BoardError("invalid_symbol", 400);
    if (!seen.has(normalized)) {
      seen.add(normalized);
      list.push(normalized);
      if (list.length > MAX_QUOTE_SYMBOLS) {
        throw new BoardError("too_many_symbols", 400);
      }
    }
  }
  return list.sort();
}

function symbolKeyToYahoo(key) {
  const [ex, code] = key.split("_");
  if (ex === "tse" && code === "t00") return "^TWII";
  if (code === "t00" || code === "o00") return null;
  return ex === "tse" ? `${code}.TW` : `${code}.TWO`;
}

const MAX_EPOCH_SECONDS = 8_640_000_000_000;

function validEpochSeconds(raw) {
  const n = softNumber(raw);
  if (n == null || n <= 0 || n > MAX_EPOCH_SECONDS) return null;
  const ts = Math.trunc(n);
  if (ts <= 0) return null;
  const dt = new Date(ts * 1000);
  return Number.isNaN(dt.getTime()) ? null : ts;
}

async function fetchYahooChart(key, fetchImpl) {
  const yahooSym = symbolKeyToYahoo(key);
  if (!yahooSym) throw new BoardError("unsupported_chart_symbol", 400);
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(yahooSym)}?interval=5m&range=1d`;
  const { payload } = await fetchJsonAllowlisted(url, {
    fetchImpl,
    timeoutMs: MARKET_FETCH_TIMEOUT_MS,
    maxBytes: MAX_CHART_RESPONSE_BYTES,
    headers: { "User-Agent": USER_AGENT },
    redirect: "manual",
  });
  const result = payload?.chart?.result?.[0];
  if (!result || !result.meta) throw new BoardError("invalid_source_response");
  const meta = result.meta;
  const timestamps = Array.isArray(result.timestamp) ? result.timestamp : [];
  const quote = result.indicators?.quote?.[0] || {};
  const opens = quote.open || [];
  const highs = quote.high || [];
  const lows = quote.low || [];
  const closes = quote.close || [];
  const volumes = quote.volume || [];

  const points = [];
  let pvSum = 0;
  let volSum = 0;
  for (let i = 0; i < timestamps.length; i += 1) {
    const ts = validEpochSeconds(timestamps[i]);
    const close = softNumber(closes[i]);
    if (ts == null || close == null || close <= 0) continue;
    const open = softNumber(opens[i]) ?? close;
    const high = softNumber(highs[i]) ?? close;
    const low = softNumber(lows[i]) ?? close;
    const volShares = Math.max(0, softNumber(volumes[i]) ?? 0);
    const volLots = Math.round(volShares / 1000);
    if (volShares > 0) {
      pvSum += close * volShares;
      volSum += volShares;
    }
    const dt = new Date(ts * 1000);
    const { hour, minute } = taipeiParts(dt);
    const label = `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
    points.push({
      time: ts,
      label,
      open: Math.round(open * 100) / 100,
      high: Math.round(high * 100) / 100,
      low: Math.round(low * 100) / 100,
      close: Math.round(close * 100) / 100,
      volume_lots: volLots,
    });
  }

  const regTime = validEpochSeconds(meta.regularMarketTime);
  const lastTs = points.length ? points[points.length - 1].time : (regTime ?? 0);
  const asOf = lastTs > 0 ? taipeiDate(new Date(lastTs * 1000)) : null;
  const prevClose = softNumber(meta.chartPreviousClose ?? meta.previousClose);
  const regularPrice = softNumber(meta.regularMarketPrice) ?? (points.length ? points[points.length - 1].close : null);
  const dayVolumeShares = softNumber(meta.regularMarketVolume);
  const vwap = volSum > 0 ? Math.round((pvSum / volSum) * 100) / 100 : null;

  return {
    source: YAHOO_SOURCE,
    symbol: key,
    yahoo_symbol: yahooSym,
    as_of: asOf,
    prev_close: prevClose,
    price: regularPrice,
    day_high: softNumber(meta.regularMarketDayHigh),
    day_low: softNumber(meta.regularMarketDayLow),
    day_volume_lots: dayVolumeShares != null ? Math.round(dayVolumeShares / 1000) : null,
    market_time: regTime != null ? new Date(regTime * 1000).toISOString() : null,
    vwap,
    points,
  };
}

async function fetchTwseMarketSummary(fetchImpl) {
  const [dailyRes, indexRes] = await Promise.all([
    fetchJsonAllowlisted(TWSE_ENDPOINTS.dailyAll, {
      fetchImpl,
      timeoutMs: MARKET_FETCH_TIMEOUT_MS,
      maxBytes: MAX_TWSE_RESPONSE_BYTES,
      headers: { "User-Agent": USER_AGENT },
      redirect: "manual",
    }),
    fetchJsonAllowlisted(TWSE_ENDPOINTS.miIndex, {
      fetchImpl,
      timeoutMs: MARKET_FETCH_TIMEOUT_MS,
      maxBytes: 512_000,
      headers: { "User-Agent": USER_AGENT },
      redirect: "manual",
    }).catch(() => ({ payload: [] })),
  ]);

  const rawStocks = Array.isArray(dailyRes.payload) ? dailyRes.payload : [];
  if (!rawStocks.length) throw new BoardError("invalid_source_response");

  let asOf = null;
  let advancers = 0;
  let declinersCount = 0;
  let unchanged = 0;
  let limitUpCount = 0;
  let limitDownCount = 0;
  let totalTurnoverTwd = 0;
  const equityRows = [];

  for (const raw of rawStocks) {
    if (!raw || typeof raw !== "object") continue;
    const code = String(raw.Code || "").trim();
    const name = String(raw.Name || "").trim();
    if (!asOf && raw.Date) asOf = rocDateToIso(raw.Date);
    const close = softNumber(raw.ClosingPrice);
    const change = softNumber(raw.Change);
    const volumeShares = softNumber(raw.TradeVolume) ?? 0;
    const valueTwd = softNumber(raw.TradeValue) ?? 0;
    if (valueTwd > 0) totalTurnoverTwd += valueTwd;

    if (!/^\d{4}$/.test(code) || !name || close == null || close <= 0) continue;
    const prevClose = change != null ? close - change : null;
    const changePct = prevClose != null && prevClose > 0 && change != null
      ? Math.round((change / prevClose) * 10000) / 100
      : null;

    if (change != null) {
      if (change > 0) advancers += 1;
      else if (change < 0) declinersCount += 1;
      else unchanged += 1;
    }
    if (changePct != null) {
      if (changePct >= 9.5) limitUpCount += 1;
      else if (changePct <= -9.5) limitDownCount += 1;
    }

    equityRows.push({
      stock_id: code,
      name,
      market: "twse",
      price: close,
      change,
      change_pct: changePct,
      volume_lots: Math.round(volumeShares / 1000),
      trade_amount_billion: Math.round((valueTwd / 1e8) * 100) / 100,
      trade_amount: Math.round(valueTwd / 1000), // thousand TWD for cross-market parity
    });
  }

  if (!equityRows.length) throw new BoardError("invalid_source_response");

  const gainers = equityRows
    .filter((r) => r.change_pct != null && r.change_pct > 0 && r.volume_lots >= 100)
    .sort((a, b) => b.change_pct - a.change_pct || b.trade_amount_billion - a.trade_amount_billion || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);

  const decliners = equityRows
    .filter((r) => r.change_pct != null && r.change_pct < 0 && r.volume_lots >= 100)
    .sort((a, b) => a.change_pct - b.change_pct || b.trade_amount_billion - a.trade_amount_billion || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);

  const activeValue = equityRows
    .filter((r) => r.trade_amount_billion > 0)
    .sort((a, b) => b.trade_amount_billion - a.trade_amount_billion || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);

  const activeVolume = equityRows
    .filter((r) => r.volume_lots > 0)
    .sort((a, b) => b.volume_lots - a.volume_lots || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);

  // Parse sector indices from MI_INDEX
  const sectors = [];
  const rawIndices = Array.isArray(indexRes.payload) ? indexRes.payload : [];
  const sectorSet = new Set(SECTOR_WHITELIST);
  for (const row of rawIndices) {
    const idxName = String(row?.["指數"] || "").trim();
    if (!sectorSet.has(idxName)) continue;
    const close = softNumber(row?.["收盤指數"]);
    const dir = String(row?.["漲跌"] || "").trim();
    const rawChange = softNumber(row?.["漲跌點數"]);
    let signedChange = rawChange;
    if (signedChange != null && dir === "-" && signedChange > 0) signedChange = -signedChange;
    let pct = softNumber(row?.["漲跌百分比"]);
    if (pct == null && close != null && signedChange != null) {
      const prev = close - signedChange;
      if (prev > 0) pct = Math.round((signedChange / prev) * 10000) / 100;
    } else if (pct != null && dir === "-" && pct > 0) {
      pct = -pct;
    }
    if (close != null && pct != null) {
      sectors.push({
        name: idxName.replace(/類指數$/, ""),
        full_name: idxName,
        close,
        change: signedChange,
        change_pct: pct,
      });
    }
  }
  sectors.sort((a, b) => b.change_pct - a.change_pct);

  return {
    as_of: asOf,
    breadth: {
      total_equities: equityRows.length,
      advancers,
      decliners: declinersCount,
      unchanged,
      limit_up: limitUpCount,
      limit_down: limitDownCount,
      turnover_billion: Math.round((totalTurnoverTwd / 1e8) * 10) / 10,
    },
    sectors,
    rankings: {
      gainers,
      decliners,
      active_value: activeValue,
      active_volume: activeVolume,
    },
  };
}

async function readEdgeCache(cache, cacheKey) {
  if (!cache) return null;
  try {
    return (await cache.match(cacheKey)) || null;
  } catch {
    return null;
  }
}

async function writeEdgeCache(cache, ctx, cacheKey, response) {
  if (!cache) return;
  try {
    const write = cache.put(cacheKey, response.clone());
    if (ctx?.waitUntil) ctx.waitUntil(write.catch(() => {}));
    else await write.catch(() => {});
  } catch {
    // Optional cache write failure must never fail a verified response.
  }
}

async function handleLegacyTpexBoard(request, url, ctx, { fetchImpl, cache, now }) {
  const cacheKey = new Request(`${url.origin}${ROUTE_TPEX_BOARD}`);
  const hit = await readEdgeCache(cache, cacheKey);
  if (hit) return hit;

  try {
    const checkedAt = now();
    const today = taipeiDate(checkedAt);
    const tpex = await fetchTpexFull(today, fetchImpl, checkedAt);
    const response = jsonResponse({
      source: TPEX_SOURCE,
      source_url: TPEX_SOURCE_URL,
      as_of: tpex.as_of,
      fetched_at: now().toISOString(),
      source_modified_at: tpex.source_modified_at,
      source_modified_at_latest: tpex.source_modified_at_latest,
      rankings: tpex.legacyRankings,
    }, 200, `public, max-age=60, s-maxage=${EDGE_TTL_SECONDS}`);
    await writeEdgeCache(cache, ctx, cacheKey, response);
    return response;
  } catch (error) {
    const failure = error instanceof BoardError ? error : new BoardError("internal_error", 503);
    return jsonResponse({
      status: "unavailable",
      source: TPEX_SOURCE,
      checked_at: now().toISOString(),
      code: failure.code,
    }, failure.status, "no-store");
  }
}

async function handleQuotes(request, url, ctx, { fetchImpl, cache, now }) {
  let symbols;
  try {
    symbols = parseRequestedSymbols(url.searchParams.get("symbols"));
  } catch (error) {
    const failure = error instanceof BoardError ? error : new BoardError("invalid_symbol", 400);
    return jsonResponse({ status: "error", code: failure.code }, failure.status, "no-store");
  }
  if (!symbols.length) {
    return jsonResponse({ status: "error", code: "missing_symbols" }, 400, "no-store");
  }

  const canonicalQuery = symbols.join(",");
  const cacheKey = new Request(`${url.origin}${ROUTE_QUOTES}?symbols=${encodeURIComponent(canonicalQuery)}`);
  const hit = await readEdgeCache(cache, cacheKey);
  if (hit) return hit;

  const checkedAt = now();
  const inSession = isTaipeiTradingWindow(checkedAt);
  const cacheControl = inSession
    ? "public, max-age=10, s-maxage=15"
    : "public, max-age=60, s-maxage=300";

  const exCh = symbols.map((sym) => `${sym}.tw`).join("|");
  const misUrl = `https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=${encodeURIComponent(exCh)}&json=1&delay=0`;

  try {
    const { payload } = await fetchJsonAllowlisted(misUrl, {
      fetchImpl,
      timeoutMs: MARKET_FETCH_TIMEOUT_MS,
      maxBytes: MAX_QUOTES_RESPONSE_BYTES,
      headers: {
        "User-Agent": USER_AGENT,
        Referer: "https://mis.twse.com.tw/stock/fibest.jsp",
      },
      redirect: "manual",
    });
    if (!payload || !Array.isArray(payload.msgArray)) {
      throw new BoardError("invalid_source_response");
    }
    const quotes = {};
    for (const raw of payload.msgArray) {
      const normalized = normalizeMisQuote(raw);
      if (normalized) quotes[normalized.key] = normalized;
    }
    const quoteCount = Object.keys(quotes).length;
    const responseCacheControl = quoteCount > 0 ? cacheControl : "no-store";
    const response = jsonResponse({
      source: MIS_SOURCE,
      source_url: MIS_SOURCE_URL,
      fetched_at: now().toISOString(),
      in_session: inSession,
      count: quoteCount,
      quotes,
    }, 200, responseCacheControl);
    if (quoteCount > 0) {
      await writeEdgeCache(cache, ctx, cacheKey, response);
    }
    return response;
  } catch (error) {
    // Fail-soft fallback to Yahoo Finance v8 for small symbol batches (<= 8) if MIS is unreachable.
    if (symbols.length <= 8) {
      const fallbackQuotes = {};
      await Promise.all(
        symbols.map(async (key) => {
          const yahooSym = symbolKeyToYahoo(key);
          if (!yahooSym) return;
          try {
            const chart = await fetchYahooChart(key, fetchImpl);
            const [ex, code] = key.split("_");
            const prev = chart.prev_close;
            const price = chart.price;
            const change = price != null && prev != null && prev > 0 ? Math.round((price - prev) * 10000) / 10000 : null;
            const changePct = change != null && prev > 0 ? Math.round((change / prev) * 10000) / 100 : null;
            fallbackQuotes[key] = {
              key,
              stock_id: code,
              name: code === "t00" ? "發行量加權股價指數" : code,
              market: ex === "tse" ? "twse" : "tpex",
              is_index: code === "t00",
              price,
              indicative_price: null,
              price_source: price != null ? "yahoo_fallback" : "unavailable",
              prev_close: prev,
              open: chart.points[0]?.open ?? null,
              high: chart.day_high,
              low: chart.day_low,
              limit_up: null,
              limit_down: null,
              limit_state: null,
              change,
              change_pct: changePct,
              volume_lots: chart.day_volume_lots,
              last_trade_lots: null,
              trade_date: chart.as_of,
              trade_time: chart.points.length ? `${chart.points[chart.points.length - 1].label}:00` : null,
              bids: [],
              asks: [],
              bid_total_lots: 0,
              ask_total_lots: 0,
              bid_ratio_pct: null,
            };
          } catch {
            // Skip failed fallback symbol.
          }
        }),
      );
      if (Object.keys(fallbackQuotes).length > 0) {
        const response = jsonResponse({
          source: YAHOO_SOURCE,
          source_url: MIS_SOURCE_URL,
          fetched_at: now().toISOString(),
          in_session: inSession,
          fallback: true,
          count: Object.keys(fallbackQuotes).length,
          quotes: fallbackQuotes,
        }, 200, "public, max-age=30, s-maxage=60");
        await writeEdgeCache(cache, ctx, cacheKey, response);
        return response;
      }
    }
    const failure = error instanceof BoardError ? error : new BoardError("upstream_unavailable", 503);
    return jsonResponse({
      status: "unavailable",
      source: MIS_SOURCE,
      checked_at: now().toISOString(),
      code: failure.code,
    }, failure.status, "no-store");
  }
}

async function handleChart(request, url, ctx, { fetchImpl, cache, now }) {
  const rawSym = String(url.searchParams.get("symbol") || "").trim();
  const symbolKey = normalizeSymbolKey(rawSym);
  if (!symbolKey || symbolKey === "otc_o00") {
    return jsonResponse({ status: "error", code: "invalid_symbol" }, 400, "no-store");
  }

  const cacheKey = new Request(`${url.origin}${ROUTE_CHART}?symbol=${encodeURIComponent(symbolKey)}`);
  const hit = await readEdgeCache(cache, cacheKey);
  if (hit) return hit;

  const checkedAt = now();
  const inSession = isTaipeiTradingWindow(checkedAt);
  const cacheControl = inSession
    ? "public, max-age=30, s-maxage=60"
    : "public, max-age=120, s-maxage=600";

  try {
    const chart = await fetchYahooChart(symbolKey, fetchImpl);
    const response = jsonResponse({
      ...chart,
      fetched_at: now().toISOString(),
      in_session: inSession,
    }, 200, cacheControl);
    await writeEdgeCache(cache, ctx, cacheKey, response);
    return response;
  } catch (error) {
    const failure = error instanceof BoardError ? error : new BoardError("upstream_unavailable", 503);
    return jsonResponse({
      status: "unavailable",
      source: YAHOO_SOURCE,
      checked_at: now().toISOString(),
      code: failure.code,
    }, failure.status, "no-store");
  }
}

async function handleMarketBoard(request, url, ctx, { fetchImpl, cache, now }) {
  const cacheKey = new Request(`${url.origin}${ROUTE_MARKET_BOARD}`);
  const hit = await readEdgeCache(cache, cacheKey);
  if (hit) return hit;

  const checkedAt = now();
  const today = taipeiDate(checkedAt);
  const [twseRes, tpexRes] = await Promise.allSettled([
    fetchTwseMarketSummary(fetchImpl),
    fetchTpexFull(today, fetchImpl, checkedAt),
  ]);

  const twse = twseRes.status === "fulfilled" ? twseRes.value : null;
  const tpex = tpexRes.status === "fulfilled" ? tpexRes.value : null;
  if (!twse && !tpex) {
    return jsonResponse({
      status: "unavailable",
      source: "TWSE / TPEx OpenAPI",
      checked_at: now().toISOString(),
      code: "upstream_unavailable",
    }, 503, "no-store");
  }

  const allGainers = [...(twse?.rankings.gainers || []), ...(tpex?.rankings.gainers || [])]
    .sort((a, b) => (b.change_pct ?? -999) - (a.change_pct ?? -999) || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);
  const allDecliners = [...(twse?.rankings.decliners || []), ...(tpex?.rankings.decliners || [])]
    .sort((a, b) => (a.change_pct ?? 999) - (b.change_pct ?? 999) || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);
  const allActiveValue = [...(twse?.rankings.active_value || []), ...(tpex?.rankings.active || [])]
    .sort((a, b) => (b.trade_amount ?? 0) - (a.trade_amount ?? 0) || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);
  const allActiveVolume = [...(twse?.rankings.active_volume || []), ...(tpex?.rankings.active || [])]
    .sort((a, b) => (b.volume_lots ?? 0) - (a.volume_lots ?? 0) || a.stock_id.localeCompare(b.stock_id))
    .slice(0, 30);

  const boardCacheControl = twse && tpex
    ? "public, max-age=60, s-maxage=300"
    : "public, max-age=30, s-maxage=60";

  const response = jsonResponse({
    source: "TWSE / TPEx OpenAPI",
    sources: {
      twse: { status: twse ? "ok" : "unavailable", as_of: twse?.as_of ?? null, url: TWSE_OPENAPI_URL },
      tpex: {
        status: tpex ? "ok" : "unavailable",
        as_of: tpex?.as_of ?? null,
        modified_at: tpex?.source_modified_at_latest ?? null,
        url: TPEX_SOURCE_URL,
      },
    },
    as_of: twse?.as_of || tpex?.as_of || null,
    fetched_at: now().toISOString(),
    breadth: twse?.breadth || null,
    sectors: twse?.sectors || [],
    rankings: {
      all: {
        gainers: allGainers,
        decliners: allDecliners,
        active_value: allActiveValue,
        active_volume: allActiveVolume,
      },
      twse: twse?.rankings || { gainers: [], decliners: [], active_value: [], active_volume: [] },
      tpex: tpex
        ? {
            gainers: tpex.rankings.gainers,
            decliners: tpex.rankings.decliners,
            active_value: tpex.rankings.active,
            active_volume: [...tpex.rankings.active].sort(
              (a, b) => (b.volume_lots ?? 0) - (a.volume_lots ?? 0) || a.stock_id.localeCompare(b.stock_id),
            ),
          }
        : { gainers: [], decliners: [], active_value: [], active_volume: [] },
    },
  }, 200, boardCacheControl);

  await writeEdgeCache(cache, ctx, cacheKey, response);
  return response;
}

export async function handleIntradayRequest(request, env, ctx, {
  fetchImpl = globalThis.fetch,
  cache = globalThis.caches?.default,
  now = () => new Date(),
} = {}) {
  const url = new URL(request.url);
  const isDynamicRoute =
    url.pathname === ROUTE_TPEX_BOARD ||
    url.pathname === ROUTE_MARKET_BOARD ||
    url.pathname === ROUTE_QUOTES ||
    url.pathname === ROUTE_CHART;

  if (!isDynamicRoute) return env.ASSETS.fetch(request);
  if (request.method !== "GET") {
    const response = jsonResponse({ status: "error", code: "method_not_allowed" }, 405, "no-store");
    response.headers.set("Allow", "GET");
    return response;
  }

  const deps = { fetchImpl, cache, now };
  if (url.pathname === ROUTE_TPEX_BOARD) return handleLegacyTpexBoard(request, url, ctx, deps);
  if (url.pathname === ROUTE_QUOTES) return handleQuotes(request, url, ctx, deps);
  if (url.pathname === ROUTE_CHART) return handleChart(request, url, ctx, deps);
  return handleMarketBoard(request, url, ctx, deps);
}

export default {
  fetch(request, env, ctx) {
    return handleIntradayRequest(request, env, ctx);
  },
};
