const numberOrNull = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

const text = (value) => String(value ?? "").trim();

export function normalizeEtfWorkbenchItems(recommendationItems = [], overviewItems = []) {
  const overviewById = new Map(
    overviewItems
      .filter((item) => text(item?.etf_id))
      .map((item) => [text(item.etf_id), item])
  );
  const recommendationById = new Map(
    recommendationItems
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

export function filterEtfWorkbenchItems(items, { query = "", theme = "all", type = "all", action = "all" } = {}) {
  const normalizedQuery = text(query).toLocaleLowerCase("zh-Hant");
  return items.filter((item) => {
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
  const sorted = [...items];
  const descending = (key) => (a, b) => (b[key] ?? Number.NEGATIVE_INFINITY) - (a[key] ?? Number.NEGATIVE_INFINITY);
  const sorters = {
    match: descending("score"),
    momentum: descending("momentum20d"),
    flow: descending("netBuyValue"),
    diversification: (a, b) => (a.concentration ?? Number.POSITIVE_INFINITY) - (b.concentration ?? Number.POSITIVE_INFINITY),
    code: (a, b) => a.etfId.localeCompare(b.etfId, "zh-Hant", { numeric: true }),
  };
  return sorted.sort(sorters[sort] || sorters.match);
}

export function formatSignedPercent(value, digits = 2) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  return `${parsed > 0 ? "+" : ""}${parsed.toFixed(digits)}%`;
}

export function formatPercent(value, digits = 1) {
  const parsed = numberOrNull(value);
  return parsed === null ? "—" : `${parsed.toFixed(digits)}%`;
}

export function formatCompactValue(value) {
  const parsed = numberOrNull(value);
  if (parsed === null) return "—";
  const absolute = Math.abs(parsed);
  const sign = parsed > 0 ? "+" : parsed < 0 ? "−" : "";
  if (absolute >= 100_000_000) return `${sign}${(absolute / 100_000_000).toFixed(2)} 億`;
  if (absolute >= 10_000) return `${sign}${(absolute / 10_000).toFixed(1)} 萬`;
  return `${sign}${absolute.toLocaleString("zh-TW", { maximumFractionDigits: 0 })}`;
}

export function metricTone(value, inverse = false) {
  const parsed = numberOrNull(value);
  if (parsed === null || parsed === 0) return "neutral";
  const positive = inverse ? parsed < 0 : parsed > 0;
  return positive ? "positive" : "negative";
}

