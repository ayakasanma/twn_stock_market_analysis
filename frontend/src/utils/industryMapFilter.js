const UNVERIFIED_PROSE_PATTERN = /外部參考|未逐檔覆核|未覆核|待覆核|待補證據|外部候選/;
const HTTP_URL_PATTERN = /^https?:\/\/\S+/i;

export function validSourceItems(sources) {
  if (!Array.isArray(sources)) return [];
  return sources
    .filter((item) => item && typeof item === "object" && HTTP_URL_PATTERN.test(String(item.url || "").trim()))
    .map((item) => ({ ...item, url: String(item.url).trim() }));
}

export function hasSourceUrl(sources) {
  return validSourceItems(sources).length > 0;
}

export function isVerifiedMapStock(stock) {
  const rawConf = stock?.confidence;
  if (typeof rawConf === "boolean" || rawConf === null || rawConf === undefined) return false;
  if (typeof rawConf === "string" && !rawConf.trim()) return false;
  if (typeof rawConf !== "number" && typeof rawConf !== "string") return false;
  const conf = Number(rawConf);
  return stock?.source === "curated"
    && Number.isFinite(conf)
    && conf >= 0.7
    && String(stock?.review_status || "").startsWith("verified")
    && hasSourceUrl(stock?.sources);
}

export const isVerifiedIndustryStock = isVerifiedMapStock;

export function verifiedSegmentStocks(segment) {
  return (segment?.stocks || []).filter(isVerifiedMapStock);
}

export const filterVerifiedSegmentStocks = verifiedSegmentStocks;

export function segmentDisplayStockCount(segment) {
  if (Array.isArray(segment?.stocks)) return verifiedSegmentStocks(segment).length;
  return Number(segment?.display_stock_count ?? segment?.verified_stock_count ?? 0);
}

export function verifiedStockThemes(stock) {
  return (stock?.themes || []).filter(
    (theme) => Boolean(String(theme?.name || "").trim())
      && theme?.status !== "market_narrative_watch"
      && theme?.source_kind !== "user_supplied_offline_snapshot"
      && hasSourceUrl(theme?.sources),
  );
}

export function cleanStockSummary(stock) {
  const status = String(stock?.profile_source_status || "");
  const raw = String(stock?.profile?.summary || "").trim();
  if ((status === "curated" || status === "official_website") && raw && !UNVERIFIED_PROSE_PATTERN.test(raw)) {
    return raw;
  }
  const role = String(stock?.product_role || "").trim();
  return role && !UNVERIFIED_PROSE_PATTERN.test(role) ? role : "";
}

export function cleanStockPositioning(stock, fallbackSegmentName = "") {
  const status = String(stock?.profile_source_status || "");
  const pos = String(stock?.profile?.positioning || "").trim();
  if (
    status !== "reference"
    && status !== "taxonomy_fallback"
    && pos
    && !UNVERIFIED_PROSE_PATTERN.test(pos)
    && pos !== "業務定位待補"
  ) {
    return pos;
  }
  const role = String(stock?.product_role || "").trim();
  if (role && !UNVERIFIED_PROSE_PATTERN.test(role)) return role;
  return String(fallbackSegmentName || "");
}

function sanitizeStockProfile(stock, fallbackSegmentName = "") {
  const rawProfile = stock?.profile && typeof stock.profile === "object" ? stock.profile : {};
  const projected = {};
  for (const [key, value] of Object.entries(rawProfile)) {
    if (
      key.startsWith("external_reference_")
      || key.startsWith("tpex_reference_")
      || key.startsWith("reference_")
    ) {
      continue;
    }
    projected[key] = value;
  }
  const status = String(stock?.profile_source_status || "");
  const trustedProfile = status === "curated" || status === "official_website";
  projected.summary = cleanStockSummary(stock);
  projected.positioning = cleanStockPositioning(stock, fallbackSegmentName);
  if (Array.isArray(projected.products)) {
    projected.products = trustedProfile
      ? projected.products
        .map((item) => String(item || "").trim())
        .filter((item) => item && !UNVERIFIED_PROSE_PATTERN.test(item))
      : [];
  }
  projected.sources = trustedProfile ? validSourceItems(projected.sources) : [];
  if (!trustedProfile && projected.status === "external_reference_unverified") {
    projected.status = status || "taxonomy_fallback";
  }
  return projected;
}

export function sanitizeMapStock(stock, fallbackSegmentName = "") {
  return {
    ...stock,
    sources: validSourceItems(stock?.sources),
    profile: sanitizeStockProfile(stock, fallbackSegmentName),
    themes: verifiedStockThemes(stock).map((theme) => ({
      ...theme,
      sources: validSourceItems(theme.sources),
    })),
  };
}

export function sanitizeMapSegments(segments) {
  if (!Array.isArray(segments)) return [];
  return segments.map((segment) => {
    const stocks = verifiedSegmentStocks(segment).map((stock) => sanitizeMapStock(stock, segment?.name));
    return {
      ...segment,
      stocks,
      display_stock_count: stocks.length,
    };
  });
}
