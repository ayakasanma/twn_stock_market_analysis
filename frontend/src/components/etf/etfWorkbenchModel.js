const numberOrNull = (value) => {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return null;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const clamp = (value, minimum, maximum) => Math.min(maximum, Math.max(minimum, value));
const round1 = (value) => Math.round(value * 10) / 10;
const text = (value) => String(value ?? "").trim();

export const DEFAULT_ETF_TABS = [
  "decision",
  "overview",
  "stock-lookup",
  "dividends",
  "performance",
  "similarity",
  "retirement",
];

const ETF_CODE_RE = /^[0-9]{4,6}[A-Z]?$/;
const STOCK_CODE_RE = /^\d{4}$/;
const MANAGED_ROUTE_KEYS = new Set(["tab", "etf", "stock", "stock_id", "compare"]);

const firstQueryScalar = (raw) => {
  if (Array.isArray(raw)) return raw.find((item) => item !== null && item !== undefined && String(item).trim() !== "") ?? "";
  return raw ?? "";
};

const splitQueryTokens = (raw) => {
  const entries = Array.isArray(raw) ? raw : [raw];
  return entries
    .flatMap((entry) => String(entry ?? "").split(","))
    .map((token) => token.trim())
    .filter(Boolean);
};

export function resolveScoreBreakdown(recommendation = {}, marketContext = null) {
  const rec = recommendation && typeof recommendation === "object" ? recommendation : {};
  const rawBreakdown = rec.score_breakdown;
  const backendBreakdown = rawBreakdown
    && typeof rawBreakdown === "object"
    && !Array.isArray(rawBreakdown)
    && ("view" in rawBreakdown
      || "momentum" in rawBreakdown
      || "breadth" in rawBreakdown
      || "diversification" in rawBreakdown
      || "freshness" in rawBreakdown)
    ? rawBreakdown
    : null;

  if (backendBreakdown) {
    const buildFactor = (rawComp, defaultWeight) => {
      const comp = rawComp && typeof rawComp === "object" ? rawComp : {};
      const raw = numberOrNull(comp.raw);
      const score = numberOrNull(comp.score);
      const weight = numberOrNull(comp.weight) ?? defaultWeight;
      const available = typeof comp.available === "boolean" ? comp.available : raw !== null;
      return { score, weight, raw, available };
    };
    const freshComp = backendBreakdown.freshness && typeof backendBreakdown.freshness === "object"
      ? backendBreakdown.freshness
      : {};
    const freshStatus = text(freshComp.status || rec.freshness);
    const freshScore = numberOrNull(freshComp.score);
    const freshWeight = numberOrNull(freshComp.weight) ?? 0.1;
    const freshLag = numberOrNull(freshComp.lag_sessions ?? rec.holding_lag_sessions);
    const freshAvailable = typeof freshComp.available === "boolean"
      ? freshComp.available
      : Boolean(freshStatus && freshScore !== null);

    return {
      source: "backend",
      view: buildFactor(backendBreakdown.view, 0.35),
      momentum: buildFactor(backendBreakdown.momentum, 0.25),
      breadth: buildFactor(backendBreakdown.breadth, 0.15),
      diversification: buildFactor(backendBreakdown.diversification, 0.15),
      freshness: {
        score: freshScore,
        weight: freshWeight,
        lag_sessions: freshLag,
        status: freshStatus,
        available: freshAvailable,
      },
      bearish_penalty: numberOrNull(backendBreakdown.bearish_penalty) ?? 0,
      total: numberOrNull(backendBreakdown.total) ?? numberOrNull(rec.score),
    };
  }

  const totalScore = numberOrNull(rec.score);
  if (totalScore === null) return null;

  const viewRaw = numberOrNull(rec.weighted_view_score);
  const viewAvailable = viewRaw !== null;
  const viewScore = viewAvailable ? round1(clamp(50 + viewRaw * 0.5, 0, 100)) : 50;

  const momentumRaw = numberOrNull(rec.weighted_return_20d_pct);
  const momentumAvailable = momentumRaw !== null;
  const momentumScore = momentumAvailable ? round1(clamp(50 + momentumRaw * 3.0, 0, 100)) : 50;

  const breadthRaw = numberOrNull(rec.bullish_weight_pct);
  const breadthAvailable = breadthRaw !== null;
  const breadthScore = breadthAvailable ? round1(clamp(breadthRaw, 0, 100)) : 0;

  const divRaw = numberOrNull(rec.top10_weight_pct);
  const divAvailable = divRaw !== null;
  const divScore = divAvailable ? round1(clamp(100 - Math.max(0, divRaw - 55) * 1.5, 35, 100)) : null;

  const freshStatus = text(rec.freshness);
  const freshAvailable = ["current", "recent", "stale"].includes(freshStatus);
  const freshScore = freshStatus === "current"
    ? 100
    : freshStatus === "recent"
      ? 72
      : freshStatus === "stale"
        ? 25
        : null;
  const marketScore = numberOrNull(marketContext?.score);

  return {
    source: "legacy",
    view: { score: viewScore, weight: 0.35, raw: viewRaw, available: viewAvailable },
    momentum: { score: momentumScore, weight: 0.25, raw: momentumRaw, available: momentumAvailable },
    breadth: { score: breadthScore, weight: 0.15, raw: breadthRaw, available: breadthAvailable },
    diversification: { score: divScore, weight: 0.15, raw: divRaw, available: divAvailable },
    freshness: {
      score: freshScore,
      weight: 0.1,
      lag_sessions: numberOrNull(rec.holding_lag_sessions),
      status: freshStatus,
      available: freshAvailable,
    },
    bearish_penalty: marketScore !== null && marketScore <= -12 ? 4.0 : 0.0,
    total: totalScore,
  };
}

export function normalizeEtfWorkbenchItems(recommendationItems = [], overviewItems = [], marketContext = null) {
  const safeRecs = Array.isArray(recommendationItems) ? recommendationItems : [];
  const safeOverview = Array.isArray(overviewItems) ? overviewItems : [];
  const overviewById = new Map(
    safeOverview
      .filter((item) => text(item?.etf_id))
      .map((item) => [text(item.etf_id), item])
  );
  const recommendationById = new Map(
    safeRecs
      .filter((item) => text(item?.etf_id))
      .map((item) => [text(item.etf_id), item])
  );
  const ids = [...new Set([...recommendationById.keys(), ...overviewById.keys()])];

  return ids.map((etfId, index) => {
    const recommendation = recommendationById.get(etfId) || {};
    const overview = overviewById.get(etfId) || {};
    const holdings = recommendation.top_holdings?.length
      ? recommendation.top_holdings
      : overview.top_holdings || [];

    return {
      etfId,
      name: text(recommendation.name || overview.name) || "名稱待補",
      issuer: text(recommendation.issuer || overview.issuer),
      theme: text(recommendation.theme) || (recommendation.is_active ?? overview.is_active ? "主動選股" : "台股綜合"),
      isActive: Boolean(recommendation.is_active ?? overview.is_active),
      asOf: text(recommendation.as_of || overview.as_of),
      rank: numberOrNull(recommendation.rank) ?? index + 1,
      score: numberOrNull(recommendation.score),
      action: text(recommendation.action) || "資料待補",
      confidence: text(recommendation.confidence) || "low",
      freshness: text(recommendation.freshness),
      holdingLagSessions: numberOrNull(recommendation.holding_lag_sessions),
      scoreBreakdown: resolveScoreBreakdown(recommendation, marketContext),
      momentum20d: numberOrNull(recommendation.weighted_return_20d_pct),
      bullishWeight: numberOrNull(recommendation.bullish_weight_pct),
      concentration: numberOrNull(recommendation.top10_weight_pct),
      strategyCoverage: numberOrNull(recommendation.strategy_coverage_pct),
      momentumCoverage: numberOrNull(recommendation.momentum_coverage_pct),
      weightedViewScore: numberOrNull(recommendation.weighted_view_score),
      holdingsCount: numberOrNull(recommendation.holding_count ?? overview.holdings_count),
      changedCount: numberOrNull(overview.changed_count),
      netBuyValue: numberOrNull(overview.net_buy_value),
      topHoldings: holdings,
      topBuys: overview.top_buys || [],
      topSells: overview.top_sells || [],
      reasons: recommendation.reasons || [],
      riskFlags: recommendation.risk_flags || [],
      raw: { recommendation, overview },
    };
  });
}

export function filterEtfWorkbenchItems(items, options = {}) {
  const { query = "", theme = "all", type = "all", action = "all" } = options && typeof options === "object" ? options : {};
  const normalizedQuery = text(query).toLocaleLowerCase("zh-Hant");
  return (Array.isArray(items) ? items : []).filter((item) => {
    if (!item || typeof item !== "object") return false;
    const matchesQuery = !normalizedQuery || [item.etfId, item.name, item.issuer, item.theme]
      .some((value) => text(value).toLocaleLowerCase("zh-Hant").includes(normalizedQuery));
    const matchesTheme = theme === "all" || item.theme === theme;
    const matchesType = type === "all"
      || (type === "active" && item.isActive)
      || (type === "passive" && !item.isActive);
    const matchesAction = action === "all" || item.action === action;
    return matchesQuery && matchesTheme && matchesType && matchesAction;
  });
}

export function sortEtfWorkbenchItems(items, sort = "match") {
  const sorted = Array.isArray(items) ? items.filter((item) => item && typeof item === "object") : [];
  const descending = (key) => (a, b) => (b[key] ?? Number.NEGATIVE_INFINITY) - (a[key] ?? Number.NEGATIVE_INFINITY);
  const sorters = {
    match: descending("score"),
    momentum: descending("momentum20d"),
    flow: descending("netBuyValue"),
    diversification: (a, b) => (a.concentration ?? Number.POSITIVE_INFINITY) - (b.concentration ?? Number.POSITIVE_INFINITY),
    code: (a, b) => text(a.etfId).localeCompare(text(b.etfId), "zh-Hant", { numeric: true }),
  };
  const comparator = typeof sort === "string" && Object.hasOwn(sorters, sort) ? sorters[sort] : sorters.match;
  return sorted.sort(comparator);
}

export function filterHoldingDiffRows(rows = [], options = {}) {
  const { status = "all", query = "" } = options && typeof options === "object" ? options : {};
  const normalizedQuery = text(query).toLocaleLowerCase("zh-Hant");
  return (Array.isArray(rows) ? rows : []).filter((row) => {
    if (!row || typeof row !== "object") return false;
    const rowStatus = text(row.status);
    if (status === "changed" && !["added", "removed", "increased", "decreased"].includes(rowStatus)) {
      return false;
    }
    if (status === "entry_exit" && !["added", "removed"].includes(rowStatus)) {
      return false;
    }
    if (!normalizedQuery) return true;
    return [row.stock_id, row.stock_name]
      .some((value) => text(value).toLocaleLowerCase("zh-Hant").includes(normalizedQuery));
  });
}

export function parseEtfRouteQuery(
  query = {},
  validTabs = DEFAULT_ETF_TABS,
  options = {},
) {
  const { maxCompare = 5, maxLookupStocks = 3 } = options && typeof options === "object" ? options : {};
  const safeQuery = query && typeof query === "object" && !Array.isArray(query) ? query : {};
  const allowedTabs = new Set(Array.isArray(validTabs) && validTabs.length ? validTabs : DEFAULT_ETF_TABS);

  const rawTab = text(firstQueryScalar(safeQuery.tab));
  const rawEtf = text(firstQueryScalar(safeQuery.etf)).toUpperCase();
  const etf = ETF_CODE_RE.test(rawEtf) ? rawEtf : "";

  const stockRaw = safeQuery.stock_id !== undefined ? safeQuery.stock_id : safeQuery.stock;
  const stocks = [...new Set(
    splitQueryTokens(stockRaw).filter((token) => STOCK_CODE_RE.test(token)),
  )].slice(0, Math.max(0, maxLookupStocks));

  const compare = [...new Set(
    splitQueryTokens(safeQuery.compare)
      .map((token) => token.toUpperCase())
      .filter((token) => ETF_CODE_RE.test(token)),
  )].slice(0, Math.max(0, maxCompare));

  const tab = allowedTabs.has(rawTab)
    ? rawTab
    : (stocks.length > 0 && allowedTabs.has("stock-lookup") ? "stock-lookup" : "decision");

  return {
    tab,
    etf,
    stocks,
    compare,
    hasManagedParams: Boolean(tab !== "decision" || etf || stocks.length || compare.length),
  };
}

export function buildEtfRouteQuery(
  state = {},
  currentQuery = {},
) {
  const { tab = "decision", etf = "", stocks = [], compare = [] } = state && typeof state === "object" && !Array.isArray(state) ? state : {};
  const query = {};
  if (currentQuery && typeof currentQuery === "object" && !Array.isArray(currentQuery)) {
    for (const [key, value] of Object.entries(currentQuery)) {
      if (MANAGED_ROUTE_KEYS.has(key) || value === undefined) continue;
      query[key] = value;
    }
  }

  const normalizedTab = DEFAULT_ETF_TABS.includes(text(tab)) ? text(tab) : "decision";
  const normalizedEtfRaw = text(etf).toUpperCase();
  const normalizedEtf = ETF_CODE_RE.test(normalizedEtfRaw) ? normalizedEtfRaw : "";
  const normalizedStocks = [...new Set(
    (Array.isArray(stocks) ? stocks : [])
      .map((item) => text(item))
      .filter((token) => STOCK_CODE_RE.test(token)),
  )].slice(0, 3);
  const normalizedCompare = [...new Set(
    (Array.isArray(compare) ? compare : [])
      .map((item) => text(item).toUpperCase())
      .filter((token) => ETF_CODE_RE.test(token)),
  )].slice(0, 5);

  if (normalizedTab !== "decision" || normalizedStocks.length > 0) query.tab = normalizedTab;
  if (normalizedEtf) query.etf = normalizedEtf;
  if (normalizedStocks.length) query.stock_id = normalizedStocks.join(",");
  if (normalizedCompare.length) query.compare = normalizedCompare.join(",");

  const signature = JSON.stringify({
    tab: query.tab || "decision",
    etf: query.etf || "",
    stock_id: query.stock_id || "",
    compare: query.compare || "",
  });

  return { query, signature };
}

export function formatSignedNumber(value, digits = 1) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(digits);
  if (Number(fixed) === 0) return (0).toFixed(digits);
  return `${parsed > 0 ? "+" : ""}${fixed}`;
}

export function formatSignedPercent(value, digits = 2) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(digits);
  if (Number(fixed) === 0) return `${(0).toFixed(digits)}%`;
  return `${parsed > 0 ? "+" : ""}${fixed}%`;
}

export function formatPercent(value, digits = 1) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(digits);
  return `${Number(fixed) === 0 ? (0).toFixed(digits) : fixed}%`;
}

export function formatCompactValue(value) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  const absolute = Math.abs(parsed);
  if (absolute >= 100_000_000) {
    const sign = parsed > 0 ? "+" : parsed < 0 ? "−" : "";
    return `${sign}${(absolute / 100_000_000).toFixed(2)} 億`;
  }
  if (absolute >= 10_000) {
    const sign = parsed > 0 ? "+" : parsed < 0 ? "−" : "";
    return `${sign}${(absolute / 10_000).toFixed(1)} 萬`;
  }
  const rounded = Math.round(parsed);
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  const sign = normalized > 0 ? "+" : normalized < 0 ? "−" : "";
  return `${sign}${Math.abs(normalized).toLocaleString("zh-TW", { maximumFractionDigits: 0 })}`;
}

export function metricTone(value, inverse = false) {
  const parsed = numberOrNull(value);
  if (parsed === null || parsed === 0) return "neutral";
  const positive = inverse ? parsed < 0 : parsed > 0;
  return positive ? "positive" : "negative";
}


