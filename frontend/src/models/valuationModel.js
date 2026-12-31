import { normalizeIsoDate, resolveManifestKlineDate } from "./chartModel.js";

// ---------------------------------------------------------------------------
// Constants & Object.hasOwn-safe dictionaries
// ---------------------------------------------------------------------------

export const EM_DASH = "—";
export const VALUATION_TIERS = Object.freeze(["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"]);
export const VALUATION_TIER_RANK = Object.freeze({
  特價: 0,
  便宜: 1,
  合理: 2,
  偏高: 3,
  昂貴: 4,
  瘋狂: 5,
});
export const VALUATION_TIER_COLORS = Object.freeze([
  "#1f8a4c",
  "#55a95e",
  "#798b3d",
  "#b7791f",
  "#b4535a",
  "#8f3a78",
]);
export const VALUATION_EPS_GRADES = Object.freeze(["S", "AA", "A", "B"]);
export const MAX_COMPARE_STOCKS = 5;
export const WATCHLIST_STORAGE_KEY = "chip_strategy_watchlist_v1";

export const FORECAST_METHOD_LABELS = Object.freeze({
  analyst_consensus: "法人共識",
  ttm: "近四季 TTM",
  ytd_annualized: "今年年化",
  reported_run_rate: "公告年化",
  revenue_adjusted: "營收調整",
  revenue_run_rate: "營收動能",
  cyclical_revenue_run_rate: "循環營收推估",
  downward_revenue_run_rate: "營收轉弱下修",
  deteriorating_run_rate: "獲利轉弱下修",
  cycle_high: "景氣高檔推估",
  peer_ps: "同業 P/S",
  own_pb: "自身 P/B",
  peer_pb: "同業 P/B",
});

export const FORECAST_CONFIDENCE_LABELS = Object.freeze({
  reported: "已公告",
  medium: "中",
  low_medium: "低至中",
  low: "低",
  reference_only: "僅參考",
});

export const VALUATION_STATUS_LABELS = Object.freeze({
  ok_own_pe: "自身 PE",
  ok_peer_pe: "同業 PE",
  ok_peer_ps: "同業 P/S",
  ok_own_pb: "自身 P/B",
  ok_peer_pb: "同業 P/B",
  insufficient_peers: "同業不足",
  no_eps: "缺 EPS",
  no_shares: "缺股本",
  no_price: "缺價格",
});

export const VALUATION_METHOD_LABELS = Object.freeze({
  own_pe: "自身歷史 PE",
  peer_pe: "同業前瞻 PE",
  peer_ps: "同業 P/S 替代估值",
  own_pb: "自身歷史 P/B",
  peer_pb: "同業 P/B 估值",
});

export const BAND_SOURCE_LABELS = Object.freeze({
  own_history: "自身歷史倍數",
  precise_group: "精準可比族群同業",
  industry: "同產業同業",
  spot_only: "即時同業樣本",
});

export const EPS_SOURCE_LABELS = Object.freeze({
  mops: "MOPS 公開資訊觀測站",
  sinotrade: "永豐金財報",
  finmind: "FinMind",
  twse_openapi: "證交所 OpenAPI",
});

export const QUALITY_FLAG_META = Object.freeze({
  forward_consensus_vs_ttm_multiple: Object.freeze({
    label: "前瞻共識 vs 歷史 TTM 倍數口徑差異",
    shortLabel: "共識×TTM口徑差",
    tone: "info",
    detail: "前瞻 EPS 採用次年法人共識，但倍數帶以歷史 TTM PE 建立，跨期口徑不同請留意。",
  }),
  short_history_peer_fallback: Object.freeze({
    label: "歷史不足改採同業倍數",
    shortLabel: "短歷史改同業",
    tone: "warn",
    detail: "自身有效本益比歷史月數未滿門檻，已改採同業倍數分位建立估值帶。",
  }),
  earnings_deceleration: Object.freeze({
    label: "獲利與營收減速警示",
    shortLabel: "獲利減速下修",
    tone: "neg",
    detail: "近期營收與單季獲利出現轉弱訊號，前瞻 EPS 已套用下行修正保護。",
  }),
  aggressive_run_rate_extrapolation: Object.freeze({
    label: "前瞻 EPS 推估高於近四季逾 30%",
    shortLabel: "推估偏樂觀",
    tone: "warn",
    detail: "年化或營收動能推估大幅高於過去四季實際 EPS，若景氣轉折合理價將明顯回落，建議搭配 TTM 與 5Y PE 百分位判讀。",
  }),
  official_pe_eps_calibrated: Object.freeze({
    label: "分割／面額變更已依官方 PE 校正 EPS",
    shortLabel: "官方PE校正EPS",
    tone: "info",
    detail: "偵測到財報 EPS 與證交所官方 PE 存在明顯面額／分割單位落差，已改採官方反推 TTM EPS 避免合理價虛高。",
  }),
  cyclical_pb_primary: Object.freeze({
    label: "淨值／循環股改採 P/B 主估值",
    shortLabel: "P/B 主估值",
    tone: "info",
    detail: "屬淨值型產業或景氣循環極端盈餘區間，已改採股價淨值比（P/B）建立主估值帶，避免景氣高點低 PE 陷阱。",
  }),
  split_discontinuity_quarantined: Object.freeze({
    label: "已排除分割／減資前失真倍數",
    shortLabel: "分割跳空隔離",
    tone: "warn",
    detail: "偵測到歷史股價大幅跳空（分割／減資），已自動隔離事件前失真的歷史 PE。",
  }),
  convertible_dilution_possible: Object.freeze({
    label: "可轉債潛在股本稀釋注意",
    shortLabel: "可轉債稀釋注意",
    tone: "warn",
    detail: "存在流通在外可轉債，未來轉換可能造成股本與每股盈餘稀釋。",
  }),
});

export const VALUATION_PRESETS = Object.freeze([
  Object.freeze({
    id: "high_eps_cheap",
    label: "高EPS低估",
    description: "EPS 分級 S／AA／A 且位於特價或便宜段",
  }),
  Object.freeze({
    id: "deep_discount",
    label: "深度折價",
    description: "合理價上行空間 ≥ 20% 或位於特價段",
  }),
  Object.freeze({
    id: "growth_cheap",
    label: "高成長低估",
    description: "近 3 月營收 YoY ≥ 15% 且位於特價或便宜段",
  }),
  Object.freeze({
    id: "high_yield_value",
    label: "高殖利率價值",
    description: "殖利率 ≥ 4% 且位於特價／便宜／合理段",
  }),
  Object.freeze({
    id: "consensus_covered",
    label: "法人共識覆蓋",
    description: "具法人機構 EPS 共識追蹤",
  }),
  Object.freeze({
    id: "my_watchlist",
    label: "我的自選股",
    description: "僅顯示已加入自選清單的個股",
  }),
]);

const PRESET_ALIAS_MAP = Object.freeze({
  high_eps_cheap: "high_eps_cheap",
  deep_discount: "deep_discount",
  growth_cheap: "growth_cheap",
  high_growth_cheap: "growth_cheap",
  high_yield_value: "high_yield_value",
  consensus_covered: "consensus_covered",
  has_consensus: "consensus_covered",
  my_watchlist: "my_watchlist",
  watchlist: "my_watchlist",
});

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function safeString(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(Object.is(value, -0) || value === 0 ? 0 : value) : "";
  }
  if (typeof value === "bigint") return String(value);
  return "";
}

function ownLabel(map, key, fallback = EM_DASH) {
  return typeof key === "string" && Object.hasOwn(map, key) ? map[key] : fallback;
}

export function forecastMethodLabel(method) {
  return ownLabel(FORECAST_METHOD_LABELS, method, EM_DASH);
}

export function forecastConfidenceLabel(confidence) {
  return ownLabel(FORECAST_CONFIDENCE_LABELS, confidence, EM_DASH);
}

export function valuationStatusLabel(status) {
  return ownLabel(VALUATION_STATUS_LABELS, status, "未知");
}

export function valuationMethodLabel(primaryOrMethod) {
  const key = typeof primaryOrMethod === "string"
    ? primaryOrMethod
    : (primaryOrMethod?.method || primaryOrMethod?.valuation_method || "");
  return ownLabel(VALUATION_METHOD_LABELS, key, "估值資料狀態");
}

export function bandSourceLabel(source) {
  return ownLabel(BAND_SOURCE_LABELS, source, EM_DASH);
}

export function epsSourceLabel(source) {
  return ownLabel(EPS_SOURCE_LABELS, source, typeof source === "string" && source.trim() ? source.trim() : EM_DASH);
}

export function describeQualityFlags(flags) {
  if (!Array.isArray(flags) || !flags.length) return [];
  const seen = new Set();
  const result = [];
  for (const raw of flags) {
    if (typeof raw !== "string") continue;
    const key = raw.trim();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    if (Object.hasOwn(QUALITY_FLAG_META, key)) {
      const meta = QUALITY_FLAG_META[key];
      result.push({
        key,
        label: meta.label,
        shortLabel: meta.shortLabel,
        tone: meta.tone,
        detail: meta.detail,
      });
    } else {
      result.push({
        key,
        label: key,
        shortLabel: key,
        tone: "info",
        detail: "",
      });
    }
  }
  return result;
}

// ---------------------------------------------------------------------------
// Existing 8 Backward-Compatible Core Exports (preserved signatures/semantics)
// ---------------------------------------------------------------------------

export function valuationFinite(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return null;
  return parsed === 0 ? 0 : parsed;
}

function positiveFinite(value) {
  const n = valuationFinite(value);
  return n !== null && n > 0 ? n : null;
}

function isNonOkStatus(status) {
  if (typeof status !== "string") return false;
  const trimmed = status.trim();
  return trimmed.length > 0 && !trimmed.startsWith("ok_");
}

function extractValidPeQuantiles(source) {
  if (!Array.isArray(source) || source.length !== 5) return [];
  const parsed = source.map(valuationFinite);
  if (parsed.some((v) => v === null || v <= 0)) return [];
  for (let i = 1; i < 5; i += 1) {
    if (!(parsed[i] > parsed[i - 1])) return [];
  }
  return parsed;
}

function extractSnapshotPeQuantiles(snap) {
  if (!isPlainObject(snap)) return [];
  return extractValidPeQuantiles([snap.pe_q1, snap.pe_q2, snap.pe_q3, snap.pe_q4, snap.pe_q5]);
}

function synthesizeSixPeAnchorsFromQuantiles(quantiles) {
  const q = extractValidPeQuantiles(quantiles);
  if (q.length !== 5) return [];
  const rawA0 = q[0] - (q[1] - q[0]);
  if (!Number.isFinite(rawA0)) return [];
  const roundedA0 = Math.abs(rawA0) < 1e15 ? Number(rawA0.toFixed(4)) : rawA0;
  const a0 = Math.max(0.1, roundedA0);
  return Number.isFinite(a0) && a0 < q[0] ? [a0, ...q] : [];
}

export function hasMeaningfulConsensus(consensus) {
  if (!isPlainObject(consensus)) return false;
  const sourceCount = valuationFinite(consensus.source_count);
  if (sourceCount !== null && sourceCount > 0) return true;
  if (valuationFinite(consensus.median_eps) !== null) return true;
  if (Array.isArray(consensus.sources) && consensus.sources.length > 0) return true;
  return false;
}

export function isPsValuation(row) {
  if (!isPlainObject(row)) return false;
  return (
    row.band_metric === "ps"
    || row.status === "ok_peer_ps"
    || row.valuation_method === "peer_ps"
    || row.method === "peer_ps"
  );
}

export function isPbValuation(row) {
  if (!isPlainObject(row)) return false;
  return (
    row.band_metric === "pb"
    || row.status === "ok_own_pb"
    || row.status === "ok_peer_pb"
    || row.valuation_method === "own_pb"
    || row.valuation_method === "peer_pb"
    || row.method === "own_pb"
    || row.method === "peer_pb"
  );
}

export function parseNumberList(value) {
  let list = value;
  if (!Array.isArray(list)) {
    try {
      list = JSON.parse(value || "[]");
    } catch {
      return [];
    }
  }
  if (!Array.isArray(list)) return [];
  return list.map(valuationFinite).filter((item) => item !== null);
}

export function computeRowPe(row) {
  if (!isPlainObject(row) || isPsValuation(row) || isPbValuation(row)) return null;
  const direct = valuationFinite(row.current_pe);
  if (direct !== null && direct > 0) return direct;
  const eps = valuationFinite(row.annual_eps_est) ?? valuationFinite(row.forecast_eps);
  const close = valuationFinite(row.current_close);
  if (eps === null || eps <= 0 || close === null || close <= 0) return null;
  const pe = close / eps;
  return Number.isFinite(pe) && pe > 0 ? pe : null;
}

export function computeTtmBounds(ttmEps, peQuantiles) {
  const eps = valuationFinite(ttmEps);
  if (eps === null || eps <= 0 || !Array.isArray(peQuantiles) || peQuantiles.length !== 5) return [];
  const parsed = peQuantiles.map(valuationFinite);
  if (parsed.some((q) => q === null || q <= 0)) return [];
  const bounds = parsed.map((q) => q * eps);
  if (bounds.some((b) => !Number.isFinite(b) || b <= 0)) return [];
  return bounds;
}

export function parseMetricAnchors(direct, primary) {
  const directList = Array.isArray(direct) ? direct.map(valuationFinite) : [];
  if (directList.length === 6 && directList.every((v) => v !== null)) return directList;
  const primaryList = Array.isArray(primary) ? primary.map(valuationFinite) : [];
  if (primaryList.length === 6 && primaryList.every((v) => v !== null)) return primaryList;
  return [];
}

export function extractValidPriceBounds(values) {
  if (!Array.isArray(values)) return [];
  return values.map(valuationFinite).filter((v) => v !== null);
}

export function buildFallbackScenarios(detail) {
  const snapshot = isPlainObject(detail?.snapshot) ? detail.snapshot : {};
  const bounds = [snapshot.price_b1, snapshot.price_b2, snapshot.price_b3, snapshot.price_b4, snapshot.price_b5];
  const validBounds = extractValidPriceBounds(bounds);
  const anchors = parseNumberList(snapshot.anchor_values_json);

  if (isPsValuation(snapshot) || isPsValuation(detail?.primary_valuation) || isPsValuation(detail)) {
    if (validBounds.length !== 5) return [];
    return [{
      id: "base",
      label: "自動推薦：同業P/S",
      eps: null,
      method: snapshot.forecast_method || "peer_ps",
      confidence: snapshot.forecast_confidence || "low_medium",
      target_period: snapshot.target_period || "TTM revenue",
      current_pe: null,
      tier: snapshot.tier,
      price_bounds: validBounds,
      future_quarters: [],
      band_metric: "ps",
      metric_anchors: anchors,
    }];
  }

  if (isPbValuation(snapshot) || isPbValuation(detail?.primary_valuation) || isPbValuation(detail)) {
    if (validBounds.length !== 5) return [];
    const pbMethod = (snapshot.valuation_method === "own_pb" || snapshot.status === "ok_own_pb") ? "own_pb" : "peer_pb";
    return [{
      id: "base",
      label: pbMethod === "own_pb" ? "自動推薦：自身P/B" : "自動推薦：同業P/B",
      eps: null,
      method: pbMethod,
      confidence: pbMethod === "own_pb" ? "medium" : "low_medium",
      target_period: snapshot.target_period || "BVPS",
      current_pe: null,
      tier: snapshot.tier,
      price_bounds: validBounds,
      future_quarters: [],
      band_metric: "pb",
      metric_anchors: anchors,
    }];
  }

  const forecastEps = valuationFinite(snapshot.forecast_eps) ?? valuationFinite(snapshot.annual_eps_est);
  if (forecastEps === null || forecastEps <= 0) return [];
  return [{
    id: "base",
    label: "自動推薦",
    eps: forecastEps,
    method: snapshot.forecast_method,
    confidence: snapshot.forecast_confidence,
    target_period: snapshot.target_period,
    current_pe: computeRowPe(snapshot),
    tier: snapshot.tier,
    price_bounds: validBounds,
    future_quarters: detail?.estimates?.future_quarters || [],
    band_metric: snapshot.band_metric || "pe",
    metric_anchors: anchors,
  }];
}

// ---------------------------------------------------------------------------
// V-UX-05: Dynamic Rounding, Null Consistency, Derived Metrics & Marker Math
// ---------------------------------------------------------------------------

function sanitizeDigits(digits, fallback = 2) {
  const n = valuationFinite(digits);
  if (n === null || !Number.isInteger(n) || n < 0 || n > 20) return fallback;
  return n;
}

function toCleanFixed(n, digits, fallbackDigits = 2) {
  const d = sanitizeDigits(digits, fallbackDigits);
  const safe = Object.is(n, -0) || n === 0 ? 0 : n;
  const fixed = safe.toFixed(d);
  return Number(fixed) === 0 ? (0).toFixed(d) : fixed;
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function priceDecimals(value) {
  const n = valuationFinite(value);
  if (n === null) return null;
  const abs = Math.abs(n);
  if (abs < 10) {
    if (Math.abs(Number(toCleanFixed(abs, 2))) >= 10) return 1;
    return 2;
  }
  if (abs < 100) {
    if (Math.abs(Number(toCleanFixed(abs, 1))) >= 100) return 0;
    return 1;
  }
  return 0;
}

export function formatDynamicPrice(value) {
  const n = valuationFinite(value);
  if (n === null) return EM_DASH;
  return toCleanFixed(n, priceDecimals(n));
}

export function formatPriceRange(low, high) {
  const lo = valuationFinite(low);
  const hi = valuationFinite(high);
  if (lo === null || hi === null) return EM_DASH;
  let loStr = formatDynamicPrice(lo);
  let hiStr = formatDynamicPrice(hi);
  if (lo !== hi && Number(loStr) === Number(hiStr)) {
    const baseDigits = Math.max(priceDecimals(lo), priceDecimals(hi));
    for (let digits = Math.max(baseDigits, 1); digits <= 6; digits += 1) {
      const nextLo = toCleanFixed(lo, digits);
      const nextHi = toCleanFixed(hi, digits);
      loStr = nextLo;
      hiStr = nextHi;
      if (Number(nextLo) !== Number(nextHi)) break;
    }
  }
  return `${loStr}–${hiStr}`;
}

export function formatRowFairRange(row) {
  if (!isPlainObject(row)) return EM_DASH;
  return formatPriceRange(row.price_b2, row.price_b3);
}

export function formatTierRange(index, bounds) {
  if (!Number.isInteger(index) || index < 0 || index > 5) return EM_DASH;
  if (!Array.isArray(bounds) || bounds.length !== 5) return EM_DASH;
  const b = bounds.map(valuationFinite);
  if (b.some((item) => item === null)) return EM_DASH;
  if (index === 0) return `≤ ${formatDynamicPrice(b[0])}`;
  if (index === 5) return `> ${formatDynamicPrice(b[4])}`;
  return formatPriceRange(b[index - 1], b[index]);
}

function formatMetricAnchorEndpoint(val, neighbor) {
  let digits = 1;
  while (digits < 4) {
    const valStr = toCleanFixed(val, digits);
    const neighborStr = neighbor !== null ? toCleanFixed(neighbor, digits) : null;
    const collapsesToZero = (val !== 0 && Number(valStr) === 0)
      || (neighbor !== null && neighbor !== 0 && Number(neighborStr) === 0);
    const collidesNeighbor = neighbor !== null
      && val !== neighbor
      && Number(valStr) === Number(neighborStr);
    if (!collapsesToZero && !collidesNeighbor) break;
    digits += 1;
  }
  return toCleanFixed(val, digits);
}

export function formatMetricRange(index, anchors) {
  if (!Number.isInteger(index) || index < 0 || index > 5) return EM_DASH;
  if (!Array.isArray(anchors) || anchors.length !== 6) return EM_DASH;
  const a = anchors.map(valuationFinite);
  if (a.some((item) => item === null)) return EM_DASH;
  if (index === 0) return `≤ ${formatMetricAnchorEndpoint(a[1], a[2])}x`;
  if (index === 5) return `> ${formatMetricAnchorEndpoint(a[5], a[4])}x`;
  const lo = a[index];
  const hi = a[index + 1];
  let digits = 1;
  while (digits < 4) {
    const loStr = toCleanFixed(lo, digits);
    const hiStr = toCleanFixed(hi, digits);
    const collides = lo !== hi && Number(loStr) === Number(hiStr);
    const collapsesToZero = (lo !== 0 && Number(loStr) === 0) || (hi !== 0 && Number(hiStr) === 0);
    if (!collides && !collapsesToZero) break;
    digits += 1;
  }
  return `${toCleanFixed(lo, digits)}–${toCleanFixed(hi, digits)}x`;
}

export function formatMetricAnchorsList(anchors) {
  if (!Array.isArray(anchors) || anchors.length !== 6) return EM_DASH;
  const a = anchors.map(valuationFinite);
  if (a.some((item) => item === null)) return EM_DASH;
  return a
    .map((val, idx) => {
      const prev = idx > 0 ? a[idx - 1] : null;
      const next = idx < a.length - 1 ? a[idx + 1] : null;
      let digits = 1;
      while (digits < 4) {
        const valStr = toCleanFixed(val, digits);
        const prevStr = prev !== null ? toCleanFixed(prev, digits) : null;
        const nextStr = next !== null ? toCleanFixed(next, digits) : null;
        const collapsesToZero = (val !== 0 && Number(valStr) === 0)
          || (prev !== null && prev !== 0 && Number(prevStr) === 0)
          || (next !== null && next !== 0 && Number(nextStr) === 0);
        const collidesPrev = prev !== null && val !== prev && Number(valStr) === Number(prevStr);
        const collidesNext = next !== null && val !== next && Number(valStr) === Number(nextStr);
        if (!collapsesToZero && !collidesPrev && !collidesNext) break;
        digits += 1;
      }
      return `${toCleanFixed(val, digits)}x`;
    })
    .join(" / ");
}

export function formatFixed(value, digits = 2) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : toCleanFixed(n, digits, 2);
}

export function formatSignedFixed(value, digits = 2) {
  const n = valuationFinite(value);
  if (n === null) return EM_DASH;
  const fixed = toCleanFixed(n, digits, 2);
  const numericFixed = Number(fixed);
  if (numericFixed === 0) return fixed;
  return `${numericFixed > 0 ? "+" : ""}${fixed}`;
}

export function formatPe(value, digits = 1) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n, digits, 1)}x`;
}

export function formatPs(value, digits = 1) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n, digits, 1)}x P/S`;
}

export function formatPb(value, digits = 2) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n, digits, 2)}x`;
}

export function computeRowPs(row) {
  if (!isPlainObject(row)) return null;
  return positiveFinite(row.current_ps);
}

export function formatRowMultiple(row) {
  if (!isPlainObject(row)) return EM_DASH;
  if (isPsValuation(row)) {
    const ps = computeRowPs(row);
    return ps !== null ? formatPs(ps, 1) : "同業 P/S";
  }
  if (isPbValuation(row)) {
    const pb = positiveFinite(row.pb_ratio);
    return pb !== null ? `${formatPb(pb, 2)} P/B` : "P/B 估值";
  }
  return formatPe(computeRowPe(row), 1);
}

export function formatPercent(value, digits = 1) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n, digits, 1)}%`;
}

export function formatSignedPercent(value, digits = 1) {
  const n = valuationFinite(value);
  if (n === null) return EM_DASH;
  const fixed = toCleanFixed(n, digits, 1);
  const numericFixed = Number(fixed);
  if (numericFixed === 0) return `${fixed}%`;
  return `${numericFixed > 0 ? "+" : ""}${fixed}%`;
}

export function formatMarketCapBillion(value, digits = 1) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n, digits, 1)} 億`;
}

export function formatRawTwdBillion(value, digits = 1) {
  const n = valuationFinite(value);
  return n === null ? EM_DASH : `${toCleanFixed(n / 1e8, digits, 1)} 億`;
}

export function computeFairPrice(row) {
  if (!isPlainObject(row)) return null;
  const direct = positiveFinite(row.fair_price);
  if (direct !== null) return direct;
  const b2 = valuationFinite(row.price_b2);
  const b3 = valuationFinite(row.price_b3);
  if (b2 === null || b3 === null || b2 <= 0 || b3 <= 0 || b3 < b2) return null;
  const mid = (b2 + b3) / 2;
  return Number.isFinite(mid) && mid > 0 ? mid : null;
}

export function computeUpsidePct(row) {
  if (!isPlainObject(row)) return null;
  const direct = valuationFinite(row.upside_to_fair_pct);
  if (direct !== null) return direct === 0 ? 0 : direct;
  const fair = computeFairPrice(row);
  const close = valuationFinite(row.current_close);
  if (fair === null || close === null || close <= 0) return null;
  const pct = ((fair / close) - 1) * 100;
  if (!Number.isFinite(pct)) return null;
  return pct === 0 ? 0 : pct;
}

export function computeTtmVsForwardDeltaPct(rowOrEstimates) {
  if (!isPlainObject(rowOrEstimates)) return null;
  const ttm = valuationFinite(rowOrEstimates.ttm_eps) ?? valuationFinite(rowOrEstimates.ttm);
  const fwd = valuationFinite(rowOrEstimates.annual_eps_est)
    ?? valuationFinite(rowOrEstimates.forecast_eps)
    ?? valuationFinite(rowOrEstimates.eps);
  if (ttm === null || ttm <= 0 || fwd === null) return null;
  const delta = ((fwd - ttm) / Math.abs(ttm)) * 100;
  if (!Number.isFinite(delta)) return null;
  return delta === 0 ? 0 : delta;
}

export function computeMarkerPosition(price, bounds, options = {}) {
  const opts = isPlainObject(options) ? options : {};
  const p = valuationFinite(price);
  if (p === null || p <= 0 || !Array.isArray(bounds) || bounds.length !== 5) {
    return {
      valid: false,
      percent: null,
      segmentIndex: -1,
      tier: "未知",
      segmentPct: null,
      upsideToFairPct: null,
      summaryText: "",
    };
  }
  const b = bounds.map(valuationFinite);
  if (b.some((v) => v === null || v <= 0)) {
    return {
      valid: false,
      percent: null,
      segmentIndex: -1,
      tier: "未知",
      segmentPct: null,
      upsideToFairPct: null,
      summaryText: "",
    };
  }
  for (let i = 1; i < b.length; i += 1) {
    if (!(b[i] > b[i - 1])) {
      return {
        valid: false,
        percent: null,
        segmentIndex: -1,
        tier: "未知",
        segmentPct: null,
        upsideToFairPct: null,
        summaryText: "",
      };
    }
  }

  let segment = 0;
  let ratio = 0;

  if (p <= b[0]) {
    const rawAnchors = Array.isArray(opts.priceAnchors)
      ? opts.priceAnchors.map(valuationFinite)
      : [];
    const anchor0 = rawAnchors.length >= 6 && rawAnchors[0] !== null && rawAnchors[0] > 0 && rawAnchors[0] < b[0]
      ? rawAnchors[0]
      : null;
    const floor = anchor0 !== null
      ? anchor0
      : Math.max(0, b[0] - Math.max(b[1] - b[0], b[0] * 0.2, 1e-6));
    const span0 = Math.max(b[0] - floor, 1e-6);
    segment = 0;
    ratio = clamp((p - floor) / span0, 0, 1);
  } else if (p > b[4]) {
    const span5 = Math.max(b[4] - b[3], b[4] * 0.15, 1e-6);
    segment = 5;
    ratio = clamp((p - b[4]) / span5, 0, 1);
  } else {
    for (let i = 1; i < b.length; i += 1) {
      if (p <= b[i]) {
        segment = i;
        const span = Math.max(b[i] - b[i - 1], 1e-6);
        ratio = clamp((p - b[i - 1]) / span, 0, 1);
        break;
      }
    }
  }

  const rawPercent = ((segment + ratio) / 6) * 100;
  const percent = Number(clamp(rawPercent, 1.5, 98.5).toFixed(2));
  const tier = VALUATION_TIERS[segment];
  const segmentPct = Math.round(ratio * 100);
  const upside = valuationFinite(opts.upsideToFairPct)
    ?? computeUpsidePct({ current_close: p, price_b2: b[1], price_b3: b[2] });
  const upsidePart = upside !== null ? ` · 距合理價 ${formatSignedPercent(upside, 1)}` : "";
  const summaryText = `目前 ${formatDynamicPrice(p)} · 位於${tier}段 (${segmentPct}%)${upsidePart}`;

  return {
    valid: true,
    percent,
    segmentIndex: segment,
    tier,
    segmentPct,
    upsideToFairPct: upside,
    summaryText,
  };
}

export function computePriceMarkerLeft(price, bounds, options = {}) {
  return computeMarkerPosition(price, bounds, options).percent;
}

// ---------------------------------------------------------------------------
// V-UX-01: Pure SVG Geometry Builders (P/E River Chart & 12M Revenue Sparkline)
// ---------------------------------------------------------------------------

function extractStrictSixPeAnchors(detail, activeScenario) {
  const candidates = [
    parseMetricAnchors(activeScenario?.metric_anchors, null),
    parseMetricAnchors(detail?.primary_valuation?.metric_anchors, null),
    parseNumberList(detail?.snapshot?.anchor_values_json),
  ];
  for (const list of candidates) {
    if (list.length === 6 && list.every((v) => v > 0)) {
      let ascending = true;
      for (let i = 1; i < 6; i += 1) {
        if (!(list[i] > list[i - 1])) {
          ascending = false;
          break;
        }
      }
      if (ascending) return list;
    }
  }

  const quantileCandidates = [
    extractValidPeQuantiles(detail?.pe_quantiles),
    extractSnapshotPeQuantiles(detail?.snapshot),
  ];
  for (const rawQ of quantileCandidates) {
    const synthesized = synthesizeSixPeAnchorsFromQuantiles(rawQ);
    if (synthesized.length === 6) return synthesized;
  }
  return [];
}

function classifyPointTier(value, b1ToB5) {
  if (value <= b1ToB5[0]) return VALUATION_TIERS[0];
  if (value <= b1ToB5[1]) return VALUATION_TIERS[1];
  if (value <= b1ToB5[2]) return VALUATION_TIERS[2];
  if (value <= b1ToB5[3]) return VALUATION_TIERS[3];
  if (value <= b1ToB5[4]) return VALUATION_TIERS[4];
  return VALUATION_TIERS[5];
}

const VALID_YM_RE = /^\d{4}-(0[1-9]|1[0-2])$/;

function isValidYm(ym) {
  return typeof ym === "string" && VALID_YM_RE.test(ym);
}

function sanitizePositiveDimension(value, fallback) {
  const n = valuationFinite(value);
  return n !== null && n > 0 ? n : fallback;
}

function sanitizePadding(rawPad, defaults, width, height) {
  const padObj = isPlainObject(rawPad) ? rawPad : {};
  const nonNeg = (val, fb) => {
    const n = valuationFinite(val);
    return n !== null && n >= 0 ? n : fb;
  };
  let left = nonNeg(padObj.left, defaults.left);
  let right = nonNeg(padObj.right, defaults.right);
  let top = nonNeg(padObj.top, defaults.top);
  let bottom = nonNeg(padObj.bottom, defaults.bottom);
  if (left + right >= width) {
    const scale = Math.max(0, width - 1) / (left + right);
    left = Number((left * scale).toFixed(2));
    right = Number((right * scale).toFixed(2));
  }
  if (top + bottom >= height) {
    const scale = Math.max(0, height - 1) / (top + bottom);
    top = Number((top * scale).toFixed(2));
    bottom = Number((bottom * scale).toFixed(2));
  }
  return { left, right, top, bottom };
}

export function buildPeRiverChartModel(detail, options = {}) {
  const opts = isPlainObject(options) ? options : {};
  const width = sanitizePositiveDimension(opts.width, 640);
  const height = sanitizePositiveDimension(opts.height, 248);
  const pad = sanitizePadding(opts.pad, { left: 52, right: 14, top: 14, bottom: 28 }, width, height);
  const mode = opts.mode === "pe_trend" ? "pe_trend" : "river";
  const activeScenario = isPlainObject(opts.activeScenario) ? opts.activeScenario : null;

  const baseEmpty = {
    width,
    height,
    pad,
    mode,
    points: [],
    bands: [],
    pricePath: "",
    pePath: "",
    anchorLines: [],
    yTicks: [],
    xTicks: [],
    anchors: [],
    skippedCount: 0,
    validPointCount: 0,
  };

  if (
    isPsValuation(detail)
    || isPsValuation(detail?.snapshot)
    || isPsValuation(detail?.primary_valuation)
    || isPsValuation(activeScenario)
  ) {
    return {
      ...baseEmpty,
      status: "ps_mode",
      isPs: true,
      isPb: false,
      emptyTitle: "此標的採同業 P/S 替代估值",
      emptyReason: "因目前缺乏正 EPS，改以同業股價營收比（P/S）建立估值帶，不適用歷史本益比河流圖。",
    };
  }

  if (
    isPbValuation(detail)
    || isPbValuation(detail?.snapshot)
    || isPbValuation(detail?.primary_valuation)
    || isPbValuation(activeScenario)
  ) {
    return {
      ...baseEmpty,
      status: "pb_mode",
      isPs: false,
      isPb: true,
      emptyTitle: "此標的採 P/B 淨值主估值",
      emptyReason: "屬淨值循環產業或景氣循環極端盈餘區間，已改採股價淨值比（P/B）建立主估值帶，不適用歷史本益比河流圖。",
    };
  }

  const anchors = extractStrictSixPeAnchors(detail, activeScenario);
  const a6 = anchors.length === 6 ? anchors[5] + (anchors[5] - anchors[4]) : NaN;
  const bandEdges = anchors.length === 6 ? [...anchors, a6] : []; // 7 edges -> 6 bands
  if (
    anchors.length !== 6
    || !Number.isFinite(a6)
    || !(a6 > anchors[5])
    || !bandEdges.every((v) => Number.isFinite(v) && v > 0)
  ) {
    return {
      ...baseEmpty,
      status: "no_anchors",
      isPs: false,
      emptyTitle: "尚無有效的本益比估值錨點",
      emptyReason: "目前缺乏完整本益比估值倍數錨點，暫無法繪製歷史本益比河流圖。",
    };
  }

  const rawHistory = Array.isArray(detail?.pe_history) ? detail.pe_history : [];
  let skippedCount = 0;
  const byYm = new Map();

  for (const item of rawHistory) {
    if (!item || typeof item !== "object") {
      skippedCount += 1;
      continue;
    }
    const ym = safeString(item.ym).trim();
    if (!isValidYm(ym)) {
      skippedCount += 1;
      continue;
    }
    const closeAvg = valuationFinite(item.close_avg);
    const ttmEps = valuationFinite(item.ttm_eps);
    if (closeAvg === null || closeAvg <= 0 || ttmEps === null || ttmEps <= 0) {
      skippedCount += 1;
      continue;
    }
    const hasExplicitPe = item.pe !== null
      && item.pe !== undefined
      && !(typeof item.pe === "string" && !item.pe.trim());
    let pe = null;
    if (hasExplicitPe) {
      const rawPe = valuationFinite(item.pe);
      if (rawPe !== null && rawPe > 0 && rawPe < 200) {
        pe = rawPe;
      }
    } else {
      const derivedPe = closeAvg / ttmEps;
      if (Number.isFinite(derivedPe) && derivedPe > 0 && derivedPe < 200) {
        pe = derivedPe;
      }
    }
    if (pe === null) {
      skippedCount += 1;
      continue;
    }
    byYm.set(ym, { ym, close_avg: closeAvg, ttm_eps: ttmEps, pe });
  }

  const sortedCandidates = [...byYm.values()]
    .sort((a, b) => a.ym.localeCompare(b.ym))
    .slice(-60);

  const validRows = [];
  for (const row of sortedCandidates) {
    const priceEdges = bandEdges.map((m) => m * row.ttm_eps);
    const finitePriceEdges = priceEdges.every((v) => Number.isFinite(v) && v > 0);
    const rawFair = finitePriceEdges ? (priceEdges[2] + priceEdges[3]) / 2 : NaN;
    if (mode === "river" && (!finitePriceEdges || !Number.isFinite(rawFair))) {
      skippedCount += 1;
      continue;
    }
    validRows.push({
      ...row,
      priceEdges: finitePriceEdges ? priceEdges : null,
      fairPrice: Number.isFinite(rawFair) ? rawFair : null,
    });
  }

  if (validRows.length < 2) {
    return {
      ...baseEmpty,
      status: "insufficient_history",
      isPs: false,
      anchors,
      skippedCount,
      validPointCount: validRows.length,
      emptyTitle: "歷史有效月數不足",
      emptyReason: "需至少 2 個具備正 TTM EPS 與有效本益比的歷史月份，方可繪製本益比河流圖。",
    };
  }

  const plotWidth = Math.max(1, width - pad.left - pad.right);
  const plotHeight = Math.max(1, height - pad.top - pad.bottom);

  const pointRecords = validRows.map((row, index) => {
    const x = pad.left + (index / (validRows.length - 1)) * plotWidth;
    const b1ToB5 = row.priceEdges ? row.priceEdges.slice(1, 6) : [];
    const tier = b1ToB5.length === 5
      ? classifyPointTier(row.close_avg, b1ToB5)
      : classifyPointTier(row.pe, anchors.slice(1, 6));
    return {
      index,
      ym: row.ym,
      x: Number(x.toFixed(2)),
      close_avg: row.close_avg,
      ttm_eps: row.ttm_eps,
      pe: row.pe,
      tier,
      fairPrice: row.fairPrice,
      priceEdges: row.priceEdges,
      bandBoundaries: b1ToB5,
    };
  });

  let lo = Infinity;
  let hi = -Infinity;
  if (mode === "river") {
    for (const pt of pointRecords) {
      if (pt.close_avg < lo) lo = pt.close_avg;
      if (pt.close_avg > hi) hi = pt.close_avg;
      if (pt.priceEdges[0] < lo) lo = pt.priceEdges[0];
      if (pt.priceEdges[6] > hi) hi = pt.priceEdges[6];
    }
  } else {
    lo = anchors[0];
    hi = a6;
    for (const pt of pointRecords) {
      if (pt.pe < lo) lo = pt.pe;
      if (pt.pe > hi) hi = pt.pe;
    }
  }

  const rawDiff = hi - lo;
  const padSpan = mode === "river"
    ? Math.max(Number.isFinite(rawDiff) ? rawDiff * 0.06 : 0, hi * 0.02, 1e-3)
    : Math.max(Number.isFinite(rawDiff) ? rawDiff * 0.06 : 0, 0.5);
  const minY = Number.isFinite(lo - padSpan) ? Math.max(0, lo - padSpan) : Math.max(0, lo);
  const maxY = Number.isFinite(hi + padSpan) ? hi + padSpan : hi;
  const rawYSpan = maxY - minY;
  if (!Number.isFinite(minY) || !Number.isFinite(maxY) || !Number.isFinite(rawYSpan) || rawYSpan <= 0) {
    return {
      ...baseEmpty,
      status: "insufficient_history",
      isPs: false,
      anchors,
      skippedCount,
      validPointCount: 0,
      emptyTitle: "歷史數值超出繪圖範圍",
      emptyReason: "歷史價格或倍數超出有限數值範圍，暫無法繪製本益比河流圖。",
    };
  }

  const ySpan = Math.max(rawYSpan, 1e-6);
  const mapY = (val) => Number((pad.top + ((maxY - val) / ySpan) * plotHeight).toFixed(2));

  const points = pointRecords.map((pt) => ({
    index: pt.index,
    ym: pt.ym,
    x: pt.x,
    priceY: mode === "river" ? mapY(pt.close_avg) : null,
    peY: mode === "pe_trend" ? mapY(pt.pe) : null,
    y: mode === "river" ? mapY(pt.close_avg) : mapY(pt.pe),
    close_avg: pt.close_avg,
    ttm_eps: pt.ttm_eps,
    pe: pt.pe,
    tier: pt.tier,
    fairPrice: pt.fairPrice,
    bandBoundaries: pt.bandBoundaries,
  }));

  let bands = [];
  let pricePath = "";
  let pePath = "";
  let anchorLines = [];

  if (mode === "river") {
    bands = VALUATION_TIERS.map((tier, b) => {
      const upperPoints = pointRecords.map((pt) => `${pt.x},${mapY(pt.priceEdges[b + 1])}`);
      const lowerPoints = [...pointRecords].reverse().map((pt) => `${pt.x},${mapY(pt.priceEdges[b])}`);
      const fillPath = `M${upperPoints.join(" L")} L${lowerPoints.join(" L")} Z`;
      const upperLinePath = `M${upperPoints.join(" L")}`;
      return {
        index: b,
        tier,
        color: VALUATION_TIER_COLORS[b],
        anchorLow: bandEdges[b],
        anchorHigh: bandEdges[b + 1],
        fillPath,
        upperLinePath,
      };
    });
    pricePath = points
      .map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x},${pt.priceY}`)
      .join(" ");
  } else {
    bands = VALUATION_TIERS.map((tier, b) => {
      const yTop = mapY(bandEdges[b + 1]);
      const yBot = mapY(bandEdges[b]);
      return {
        index: b,
        tier,
        color: VALUATION_TIER_COLORS[b],
        anchorLow: bandEdges[b],
        anchorHigh: bandEdges[b + 1],
        y: yTop,
        height: Math.max(0, Number((yBot - yTop).toFixed(2))),
      };
    });
    anchorLines = anchors.slice(1).map((peVal, idx) => ({
      index: idx,
      pe: peVal,
      y: mapY(peVal),
      label: formatPe(peVal, 1),
      tier: VALUATION_TIERS[idx],
    }));
    pePath = points
      .map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x},${pt.peY}`)
      .join(" ");
  }

  const yTickCount = 4;
  const yTicks = [];
  const yStep = ySpan / yTickCount;
  for (let i = 0; i <= yTickCount; i += 1) {
    const val = minY + yStep * i;
    const roundedVal = Math.abs(val) < 1e15 ? Number(val.toFixed(4)) : val;
    yTicks.push({
      value: roundedVal === 0 ? 0 : roundedVal,
      y: mapY(val),
      label: mode === "river" ? formatDynamicPrice(val) : formatPe(val, 1),
    });
  }

  const rawXIndices = [...new Set([
    0,
    Math.floor((points.length - 1) * 0.25),
    Math.floor((points.length - 1) * 0.5),
    Math.floor((points.length - 1) * 0.75),
    points.length - 1,
  ])];
  const xTicks = rawXIndices.map((idx, pos) => ({
    index: idx,
    ym: points[idx].ym,
    label: points[idx].ym,
    x: points[idx].x,
    anchor: pos === 0 ? "start" : (pos === rawXIndices.length - 1 ? "end" : "middle"),
  }));

  return {
    status: "ready",
    isPs: false,
    width,
    height,
    pad,
    mode,
    anchors,
    bands,
    points,
    pricePath,
    pePath,
    anchorLines,
    yTicks,
    xTicks,
    skippedCount,
    validPointCount: points.length,
    emptyTitle: "",
    emptyReason: "",
  };
}

export function findNearestPointIndex(points, svgX) {
  if (!Array.isArray(points) || !points.length) return -1;
  const targetX = valuationFinite(svgX);
  if (targetX === null) return -1;
  let bestIdx = -1;
  let bestDist = Infinity;
  for (let i = 0; i < points.length; i += 1) {
    const pt = points[i];
    if (!pt || typeof pt !== "object") continue;
    const px = valuationFinite(pt.x);
    if (px === null) continue;
    const dist = Math.abs(px - targetX);
    if (dist < bestDist) {
      bestDist = dist;
      bestIdx = i;
    }
  }
  return bestIdx;
}

export function buildRevenueSparklineModel(revenueHistory, options = {}) {
  const opts = isPlainObject(options) ? options : {};
  const width = sanitizePositiveDimension(opts.width, 420);
  const height = sanitizePositiveDimension(opts.height, 96);
  const pad = sanitizePadding(opts.pad, { left: 42, right: 10, top: 12, bottom: 20 }, width, height);

  const rawList = Array.isArray(revenueHistory) ? revenueHistory : [];
  const byYm = new Map();
  for (const item of rawList) {
    if (!isPlainObject(item)) continue;
    const rawYm = safeString(item.ym).trim() || safeString(item.date).trim().slice(0, 7);
    if (!isValidYm(rawYm)) continue;
    const revenue = valuationFinite(item.revenue);
    const yoyPct = valuationFinite(item.yoy_pct);
    if (revenue === null && yoyPct === null) continue;
    byYm.set(rawYm, { ym: rawYm, revenue, yoy_pct: yoyPct });
  }

  const ordered = [...byYm.values()]
    .sort((a, b) => a.ym.localeCompare(b.ym))
    .slice(-12);

  const finiteYoYs = ordered
    .map((r) => r.yoy_pct)
    .filter((v) => v !== null);

  if (!finiteYoYs.length) {
    return {
      status: "empty",
      width,
      height,
      pad,
      bars: [],
      zeroY: null,
      yTicks: [],
      xTicks: [],
      latest: ordered.length ? ordered[ordered.length - 1] : null,
      avgYoy: null,
      emptyReason: "尚無近 12 個月營收 YoY 資料。",
    };
  }

  const plotWidth = Math.max(1, width - pad.left - pad.right);
  const plotHeight = Math.max(1, height - pad.top - pad.bottom);

  const rawMin = Math.min(0, ...finiteYoYs);
  const rawMax = Math.max(0, ...finiteYoYs);
  // Normalize by maxAbs so extreme YoY values (e.g., 1.6e308) never overflow domain/span math
  const scale = Math.max(Math.abs(rawMin), Math.abs(rawMax), 1);
  const normMin = rawMin / scale;
  const normMax = rawMax / scale;
  const normPad = 0.14;
  const normDomMin = rawMin < 0 ? normMin - normPad : -normPad * 0.35;
  const normDomMax = rawMax > 0 ? normMax + normPad : normPad * 0.35;
  const normDomSpan = Math.max(normDomMax - normDomMin, 1e-6);

  const mapNormY = (normVal) => Number((pad.top + ((normDomMax - normVal) / normDomSpan) * plotHeight).toFixed(2));
  const mapY = (val) => mapNormY(val / scale);
  const zeroY = mapNormY(0);

  const slotWidth = plotWidth / ordered.length;
  const barWidth = Math.min(24, Math.max(6, Number((slotWidth * 0.62).toFixed(2))));

  const bars = ordered.map((row, index) => {
    const centerX = Number((pad.left + slotWidth * (index + 0.5)).toFixed(2));
    const x = Number((centerX - barWidth / 2).toFixed(2));
    const hasYoy = row.yoy_pct !== null;
    let y = zeroY;
    let barHeight = 0;
    let tone = "neutral";
    if (hasYoy) {
      const targetY = mapY(row.yoy_pct);
      if (row.yoy_pct > 0) {
        barHeight = Math.max(2, Number((zeroY - targetY).toFixed(2)));
        y = Number((zeroY - barHeight).toFixed(2));
        tone = "positive";
      } else if (row.yoy_pct < 0) {
        y = zeroY;
        barHeight = Math.max(2, Number((targetY - zeroY).toFixed(2)));
        tone = "negative";
      } else {
        y = Number((zeroY - 1).toFixed(2));
        barHeight = 2;
        tone = "neutral";
      }
    }
    return {
      index,
      ym: row.ym,
      label: row.ym.slice(2).replace("-", "/"),
      revenue: row.revenue,
      yoy_pct: row.yoy_pct,
      hasYoy,
      x,
      width: barWidth,
      y,
      height: barHeight,
      centerX,
      tone,
    };
  });

  const roundTickValue = (val) => {
    const rounded = Math.abs(val) < 1e15 ? Number(val.toFixed(2)) : val;
    return rounded === 0 ? 0 : rounded;
  };
  const topVal = Number.isFinite(normDomMax * scale) ? normDomMax * scale : rawMax;
  const botVal = Number.isFinite(normDomMin * scale) ? normDomMin * scale : rawMin;
  const yTicks = [];
  if (rawMax > 0) {
    const topY = mapY(topVal);
    const topLabel = formatSignedPercent(topVal, 0);
    if (Math.abs(topY - zeroY) >= 12 && topLabel !== "0%") {
      yTicks.push({ value: roundTickValue(topVal), y: topY, label: topLabel });
    }
  }
  yTicks.push({ value: 0, y: zeroY, label: "0%" });
  if (rawMin < 0) {
    const botY = mapY(botVal);
    const botLabel = formatSignedPercent(botVal, 0);
    if (Math.abs(botY - zeroY) >= 12 && botLabel !== "0%") {
      yTicks.push({ value: roundTickValue(botVal), y: botY, label: botLabel });
    }
  }

  const xIndices = [...new Set([0, Math.floor((bars.length - 1) / 2), bars.length - 1])];
  const xTicks = xIndices.map((idx, pos) => ({
    index: idx,
    ym: bars[idx].ym,
    label: bars[idx].label,
    x: bars[idx].centerX,
    anchor: pos === 0 && bars.length > 1 ? "start" : (pos === xIndices.length - 1 && bars.length > 1 ? "end" : "middle"),
  }));

  const rawMean = finiteYoYs.reduce((acc, v) => acc + v / finiteYoYs.length, 0);
  const roundedMean = Math.abs(rawMean) < 1e15 ? Number(rawMean.toFixed(2)) : rawMean;
  const avgYoy = Number.isFinite(roundedMean) ? (roundedMean === 0 ? 0 : roundedMean) : null;
  const latestWithYoy = [...ordered].reverse().find((r) => r.yoy_pct !== null) || ordered[ordered.length - 1];

  return {
    status: "ready",
    width,
    height,
    pad,
    bars,
    zeroY,
    yTicks,
    xTicks,
    latest: latestWithYoy,
    avgYoy,
    emptyReason: "",
  };
}

// ---------------------------------------------------------------------------
// V-UX-06: Presets, Multi-Criteria Filters, Object.hasOwn Sort, Watchlist & URL
// ---------------------------------------------------------------------------

export function normalizePresetId(raw) {
  const key = safeString(raw).trim();
  if (!key || key === "ALL") return "ALL";
  return ownLabel(PRESET_ALIAS_MAP, key, "ALL");
}

const NORMALIZED_WATCHLIST_SYM = Symbol("normalizedWatchlist");

function buildNormalizedWatchlistSet(ctx) {
  const set = new Set();
  if (!isPlainObject(ctx)) return set;
  const rawSource = ctx.watchlistSet instanceof Set
    ? ctx.watchlistSet
    : (Array.isArray(ctx.watchlistIds) ? ctx.watchlistIds : []);
  for (const entry of rawSource) {
    const sid = normalizeWatchlistStockId(entry);
    if (sid) set.add(sid);
  }
  return set;
}

export function matchesValuationPreset(row, presetId, context = {}) {
  const normalized = normalizePresetId(presetId);
  if (normalized === "ALL") return true;
  if (!isPlainObject(row)) return false;
  const ctx = isPlainObject(context) ? context : {};
  const tier = safeString(row.tier) || "未知";
  const status = safeString(row.status);

  if (normalized === "high_eps_cheap") {
    return ["S", "AA", "A"].includes(safeString(row.eps_grade))
      && (tier === "特價" || tier === "便宜");
  }
  if (normalized === "deep_discount") {
    if (!status.startsWith("ok_")) return false;
    const upside = computeUpsidePct(row);
    return (upside !== null && upside >= 20) || tier === "特價";
  }
  if (normalized === "growth_cheap") {
    const revYoy = valuationFinite(row.revenue_avg_yoy);
    return revYoy !== null && revYoy >= 15 && (tier === "特價" || tier === "便宜");
  }
  if (normalized === "high_yield_value") {
    const divYield = valuationFinite(row.dividend_yield);
    return divYield !== null && divYield >= 4 && (tier === "特價" || tier === "便宜" || tier === "合理");
  }
  if (normalized === "consensus_covered") {
    return Boolean(row.has_consensus) || row.forecast_method === "analyst_consensus";
  }
  if (normalized === "my_watchlist") {
    const set = ctx[NORMALIZED_WATCHLIST_SYM] instanceof Set
      ? ctx[NORMALIZED_WATCHLIST_SYM]
      : buildNormalizedWatchlistSet(ctx);
    const rowSid = normalizeWatchlistStockId(row.stock_id);
    return Boolean(rowSid && set.has(rowSid));
  }
  return true;
}

export function filterValuationRows(rows, filters = {}, context = {}) {
  if (!Array.isArray(rows) || !rows.length) return [];
  const f = isPlainObject(filters) ? filters : {};
  const baseCtx = isPlainObject(context) ? context : {};
  const query = safeString(f.query).trim().toLowerCase();
  const preset = normalizePresetId(f.preset);
  const ctx = preset === "my_watchlist"
    ? { ...baseCtx, [NORMALIZED_WATCHLIST_SYM]: buildNormalizedWatchlistSet(baseCtx) }
    : baseCtx;
  const tierFilter = safeString(f.tier).trim() || "ALL";
  const industryFilter = safeString(f.industry).trim() || "ALL";
  const groupFilter = safeString(f.preciseGroup).trim() || "ALL";
  const gradeFilter = safeString(f.grade).trim() || "ALL";
  const statusFilter = safeString(f.status).trim() || "ALL";
  const methodFilter = safeString(f.forecastMethod).trim() || "ALL";
  const confFilter = safeString(f.confidence).trim() || "ALL";
  const peMin = valuationFinite(f.peMin);
  const peMax = valuationFinite(f.peMax);
  const upsideMin = valuationFinite(f.upsideMin);
  const upsideMax = valuationFinite(f.upsideMax);

  return rows.filter((r) => {
    if (!isPlainObject(r)) return false;
    if (preset !== "ALL" && !matchesValuationPreset(r, preset, ctx)) return false;

    const tier = safeString(r.tier) || "未知";
    if (tierFilter === "CHEAP_GROUP") {
      if (tier !== "特價" && tier !== "便宜") return false;
    } else if (tierFilter === "EXPENSIVE_GROUP") {
      if (tier !== "昂貴" && tier !== "瘋狂") return false;
    } else if (tierFilter !== "ALL" && tier !== tierFilter) {
      return false;
    }

    if (industryFilter !== "ALL" && safeString(r.industry).trim() !== industryFilter) return false;
    if (groupFilter !== "ALL" && safeString(r.precise_group).trim() !== groupFilter) return false;
    if (gradeFilter !== "ALL" && (safeString(r.eps_grade) || "無") !== gradeFilter) return false;
    if (statusFilter !== "ALL" && safeString(r.status) !== statusFilter) return false;
    if (methodFilter !== "ALL" && safeString(r.forecast_method) !== methodFilter) return false;
    if (confFilter !== "ALL" && safeString(r.forecast_confidence) !== confFilter) return false;

    if (peMin !== null || peMax !== null) {
      const pe = computeRowPe(r);
      if (pe === null) return false;
      if (peMin !== null && pe < peMin) return false;
      if (peMax !== null && pe > peMax) return false;
    }

    if (upsideMin !== null || upsideMax !== null) {
      const upside = computeUpsidePct(r);
      if (upside === null) return false;
      if (upsideMin !== null && upside < upsideMin) return false;
      if (upsideMax !== null && upside > upsideMax) return false;
    }

    if (query) {
      const haystack = typeof r._searchHaystack === "string"
        ? r._searchHaystack
        : [
            safeString(r.stock_id),
            safeString(r.name),
            safeString(r.industry),
            safeString(r.precise_group),
            ...(Array.isArray(r.hot_tags) ? r.hot_tags.map(safeString) : []),
          ].join(" ").toLowerCase();
      if (!haystack.includes(query)) return false;
    }
    return true;
  });
}

function extractRowStockId(row) {
  if (!isPlainObject(row)) return null;
  const raw = row.stock_id;
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed || null;
  }
  if (typeof raw === "number" && Number.isInteger(raw) && raw > 0) {
    return String(raw);
  }
  return null;
}

const VALUATION_SORT_ACCESSORS = Object.freeze({
  stock_id: (r) => extractRowStockId(r),
  current_close: (r) => valuationFinite(r?.current_close),
  tier_rank: (r) => {
    const rawRank = valuationFinite(r?.tier_rank);
    if (rawRank !== null && rawRank >= 0 && rawRank <= 5) return rawRank;
    if (typeof r?.tier === "string" && Object.hasOwn(VALUATION_TIER_RANK, r.tier)) {
      return VALUATION_TIER_RANK[r.tier];
    }
    return null;
  },
  upside_to_fair_pct: (r) => computeUpsidePct(r),
  fair_price: (r) => computeFairPrice(r),
  current_pe: (r) => computeRowPe(r),
  current_ps: (r) => computeRowPs(r),
  annual_eps_est: (r) => valuationFinite(r?.annual_eps_est) ?? valuationFinite(r?.forecast_eps),
  ttm_eps: (r) => valuationFinite(r?.ttm_eps),
  pe_percentile: (r) => (isPsValuation(r) || isPbValuation(r) ? null : valuationFinite(r?.pe_percentile)),
  peer_pe_percentile: (r) => (isPsValuation(r) || isPbValuation(r) ? null : valuationFinite(r?.peer_pe_percentile)),
  pb_ratio: (r) => valuationFinite(r?.pb_ratio),
  dividend_yield: (r) => valuationFinite(r?.dividend_yield),
  official_pe: (r) => valuationFinite(r?.official_pe),
  market_cap_billion: (r) => valuationFinite(r?.market_cap_billion),
  revenue_avg_yoy: (r) => valuationFinite(r?.revenue_avg_yoy),
  months_covered: (r) => valuationFinite(r?.months_covered),
});

const ASC_DEFAULT_SORT_KEYS = new Set([
  "stock_id",
  "tier_rank",
  "current_pe",
  "current_ps",
  "pe_percentile",
  "peer_pe_percentile",
  "pb_ratio",
]);

export function resolveSortKey(key) {
  return typeof key === "string" && Object.hasOwn(VALUATION_SORT_ACCESSORS, key)
    ? key
    : "tier_rank";
}

export function defaultSortDirection(key) {
  const safeKey = resolveSortKey(key);
  return ASC_DEFAULT_SORT_KEYS.has(safeKey) ? "asc" : "desc";
}

function compareStockIds(a, b) {
  const sa = extractRowStockId(a);
  const sb = extractRowStockId(b);
  if (sa === null && sb === null) return 0;
  if (sa === null) return 1;
  if (sb === null) return -1;
  return sa.localeCompare(sb, "en", { numeric: true });
}

export function compareValuationRows(a, b, sortKey = "tier_rank", sortDir = "asc") {
  const key = resolveSortKey(sortKey);
  const dir = sortDir === "desc" ? "desc" : "asc";

  if (key === "stock_id") {
    const sa = extractRowStockId(a);
    const sb = extractRowStockId(b);
    if (sa === null && sb === null) return 0;
    if (sa === null) return 1;
    if (sb === null) return -1;
    const cmp = sa.localeCompare(sb, "en", { numeric: true });
    return dir === "asc" ? cmp : -cmp;
  }

  const accessor = VALUATION_SORT_ACCESSORS[key];
  const av = accessor(a);
  const bv = accessor(b);
  const aBad = av === null || av === undefined || !Number.isFinite(av);
  const bBad = bv === null || bv === undefined || !Number.isFinite(bv);
  if (aBad && bBad) return compareStockIds(a, b);
  if (aBad) return 1;
  if (bBad) return -1;
  const delta = av - bv;
  if (delta !== 0) return dir === "asc" ? delta : -delta;
  return compareStockIds(a, b);
}

export function sortValuationRows(rows, sortKey = "tier_rank", sortDir = "asc") {
  if (!Array.isArray(rows)) return [];
  return rows.slice().sort((a, b) => compareValuationRows(a, b, sortKey, sortDir));
}

// ---------------------------------------------------------------------------
// Watchlist Storage Parity (`chip_strategy_watchlist_v1`)
// ---------------------------------------------------------------------------

const VALID_STOCK_ID_RE = /^[0-9A-Z]{2,10}$/;
const RESERVED_STOCK_ID_SENTINELS = new Set([
  "TRUE",
  "FALSE",
  "NULL",
  "UNDEFINED",
  "NAN",
  "INFINITY",
  "NONE",
]);

export function normalizeWatchlistStockId(value) {
  let raw;
  if (typeof value === "string") {
    raw = value.trim().toUpperCase();
  } else if (typeof value === "number" && Number.isInteger(value) && value > 0) {
    raw = String(value);
  } else {
    return "";
  }
  if (!VALID_STOCK_ID_RE.test(raw) || RESERVED_STOCK_ID_SENTINELS.has(raw)) {
    return "";
  }
  return raw;
}

export function parseWatchlistStorage(rawJson) {
  if (!rawJson) return [];
  let parsed = rawJson;
  if (typeof rawJson === "string") {
    try {
      parsed = JSON.parse(rawJson);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(parsed)) return [];
  const seen = new Set();
  const ids = [];
  for (const entry of parsed) {
    const raw = (typeof entry === "string" || typeof entry === "number")
      ? entry
      : (entry && typeof entry === "object" ? entry.stock_id : null);
    const sid = normalizeWatchlistStockId(raw);
    if (sid && !seen.has(sid)) {
      seen.add(sid);
      ids.push(sid);
    }
  }
  return ids;
}

export function serializeWatchlistStorage(ids) {
  const seen = new Set();
  const clean = [];
  for (const raw of Array.isArray(ids) ? ids : []) {
    const rawVal = (typeof raw === "string" || typeof raw === "number")
      ? raw
      : (raw && typeof raw === "object" ? raw.stock_id : null);
    const sid = normalizeWatchlistStockId(rawVal);
    if (sid && !seen.has(sid)) {
      seen.add(sid);
      clean.push({ stock_id: sid });
    }
  }
  return JSON.stringify(clean);
}

// ---------------------------------------------------------------------------
// Bidirectional URL Query Sync (loop-free, preserves foreign query params)
// ---------------------------------------------------------------------------

const VALID_TIER_FILTERS = new Set([
  "ALL",
  "CHEAP_GROUP",
  "EXPENSIVE_GROUP",
  "未知",
  ...VALUATION_TIERS,
]);
const VALID_GRADE_FILTERS = new Set(["ALL", "無", ...VALUATION_EPS_GRADES]);
const VALID_STATUS_FILTERS = new Set(["ALL", ...Object.keys(VALUATION_STATUS_LABELS)]);
const VALID_METHOD_FILTERS = new Set(["ALL", ...Object.keys(FORECAST_METHOD_LABELS)]);
const VALID_CONF_FILTERS = new Set(["ALL", ...Object.keys(FORECAST_CONFIDENCE_LABELS)]);
const FORBIDDEN_QUERY_KEYS = new Set(["__proto__", "constructor", "prototype"]);

export const VALUATION_MANAGED_QUERY_KEYS = Object.freeze([
  "stock_id",
  "q",
  "preset",
  "tier",
  "industry",
  "group",
  "grade",
  "status",
  "method",
  "confidence",
  "pe_min",
  "pe_max",
  "upside_min",
  "upside_max",
  "sort",
  "dir",
  "cols",
  "compare",
]);

function flattenNested(value, maxDepth = 8, out = [], seen = new Set()) {
  if (Array.isArray(value)) {
    if (maxDepth <= 0 || seen.has(value)) return out;
    seen.add(value);
    for (const item of value) {
      flattenNested(item, maxDepth - 1, out, seen);
    }
    return out;
  }
  out.push(value);
  return out;
}

function firstQueryValue(query, key) {
  if (!isPlainObject(query) || !Object.hasOwn(query, key)) return "";
  const items = flattenNested(query[key]);
  for (const entry of items) {
    if (typeof entry === "string") {
      const trimmed = entry.trim();
      if (trimmed) return trimmed;
    } else if (typeof entry === "number" && Number.isFinite(entry)) {
      return String(Object.is(entry, -0) || entry === 0 ? 0 : entry);
    }
  }
  return "";
}

function firstRawQueryScalar(query, key) {
  if (!isPlainObject(query) || !Object.hasOwn(query, key)) return null;
  const items = flattenNested(query[key]);
  for (const entry of items) {
    if (typeof entry === "string") {
      if (entry.trim()) return entry;
    } else if (typeof entry === "number" && Number.isFinite(entry)) {
      return entry;
    }
  }
  return null;
}

function parseOptionalNumberInput(raw) {
  const n = valuationFinite(raw);
  return n === null ? "" : String(n);
}

export function parseValuationRouteQuery(query = {}) {
  const qObj = isPlainObject(query) ? query : {};
  const stockId = normalizeWatchlistStockId(firstRawQueryScalar(qObj, "stock_id"));
  const q = firstQueryValue(qObj, "q");
  const preset = normalizePresetId(firstQueryValue(qObj, "preset"));

  const rawTier = firstQueryValue(qObj, "tier");
  const tier = VALID_TIER_FILTERS.has(rawTier) ? rawTier : "ALL";

  const rawIndustry = firstQueryValue(qObj, "industry");
  const industry = rawIndustry && rawIndustry !== "ALL" ? rawIndustry : "ALL";

  const rawGroup = firstQueryValue(qObj, "group");
  const preciseGroup = rawGroup && rawGroup !== "ALL" ? rawGroup : "ALL";

  const rawGrade = firstQueryValue(qObj, "grade");
  const grade = VALID_GRADE_FILTERS.has(rawGrade) ? rawGrade : "ALL";

  const rawStatus = firstQueryValue(qObj, "status");
  const status = VALID_STATUS_FILTERS.has(rawStatus) ? rawStatus : "ALL";

  const rawMethod = firstQueryValue(qObj, "method");
  const forecastMethod = VALID_METHOD_FILTERS.has(rawMethod) ? rawMethod : "ALL";

  const rawConf = firstQueryValue(qObj, "confidence") || firstQueryValue(qObj, "conf");
  const confidence = VALID_CONF_FILTERS.has(rawConf) ? rawConf : "ALL";

  const peMin = parseOptionalNumberInput(firstQueryValue(qObj, "pe_min"));
  const peMax = parseOptionalNumberInput(firstQueryValue(qObj, "pe_max"));
  const upsideMin = parseOptionalNumberInput(firstQueryValue(qObj, "upside_min"));
  const upsideMax = parseOptionalNumberInput(firstQueryValue(qObj, "upside_max"));

  const sort = resolveSortKey(firstQueryValue(qObj, "sort"));
  const rawDir = firstQueryValue(qObj, "dir");
  const dir = rawDir === "asc" || rawDir === "desc" ? rawDir : defaultSortDirection(sort);

  const rawCols = firstQueryValue(qObj, "cols");
  const cols = rawCols === "full" ? "full" : "compact";

  const rawCompareVal = Object.hasOwn(qObj, "compare") ? qObj.compare : undefined;
  const flatCompare = rawCompareVal === undefined ? [] : flattenNested(rawCompareVal);
  const compare = [];
  const seen = new Set();
  for (const entry of flatCompare) {
    if (compare.length >= MAX_COMPARE_STOCKS) break;
    if (typeof entry === "string") {
      for (const part of entry.split(",")) {
        const sid = normalizeWatchlistStockId(part);
        if (sid && !seen.has(sid) && compare.length < MAX_COMPARE_STOCKS) {
          seen.add(sid);
          compare.push(sid);
        }
      }
    } else if (typeof entry === "number") {
      const sid = normalizeWatchlistStockId(entry);
      if (sid && !seen.has(sid) && compare.length < MAX_COMPARE_STOCKS) {
        seen.add(sid);
        compare.push(sid);
      }
    }
  }

  return {
    stockId,
    q,
    preset,
    tier,
    industry,
    preciseGroup,
    grade,
    status,
    forecastMethod,
    confidence,
    peMin,
    peMax,
    upsideMin,
    upsideMax,
    sort,
    dir,
    cols,
    compare,
  };
}

export function buildValuationRouteQuery(state = {}, currentQuery = {}) {
  const st = isPlainObject(state) ? state : {};
  const cur = isPlainObject(currentQuery) ? currentQuery : {};
  const managedSet = new Set([...VALUATION_MANAGED_QUERY_KEYS, "conf"]);
  const next = {};

  for (const key of Object.keys(cur)) {
    if (!Object.hasOwn(cur, key)) continue;
    if (FORBIDDEN_QUERY_KEYS.has(key) || managedSet.has(key)) continue;
    const val = cur[key];
    if (val !== undefined && val !== null && val !== "") {
      next[key] = val;
    }
  }

  const sid = normalizeWatchlistStockId(st.stockId ?? st.stock_id);
  if (sid) next.stock_id = sid;

  const q = safeString(st.q ?? st.query).trim();
  if (q) next.q = q;

  const preset = normalizePresetId(st.preset);
  if (preset !== "ALL") next.preset = preset;

  const rawTier = safeString(st.tier).trim();
  const tier = VALID_TIER_FILTERS.has(rawTier) ? rawTier : "ALL";
  if (tier !== "ALL") next.tier = tier;

  const industry = safeString(st.industry || "ALL").trim();
  if (industry && industry !== "ALL") next.industry = industry;

  const group = safeString(st.preciseGroup ?? st.group ?? "ALL").trim();
  if (group && group !== "ALL") next.group = group;

  const rawGrade = safeString(st.grade).trim();
  const grade = VALID_GRADE_FILTERS.has(rawGrade) ? rawGrade : "ALL";
  if (grade !== "ALL") next.grade = grade;

  const rawStatus = safeString(st.status).trim();
  const status = VALID_STATUS_FILTERS.has(rawStatus) ? rawStatus : "ALL";
  if (status !== "ALL") next.status = status;

  const rawMethod = safeString(st.forecastMethod ?? st.method).trim();
  const method = VALID_METHOD_FILTERS.has(rawMethod) ? rawMethod : "ALL";
  if (method !== "ALL") next.method = method;

  const rawConf = safeString(st.confidence).trim();
  const conf = VALID_CONF_FILTERS.has(rawConf) ? rawConf : "ALL";
  if (conf !== "ALL") next.confidence = conf;

  const peMin = parseOptionalNumberInput(st.peMin);
  if (peMin !== "") next.pe_min = peMin;
  const peMax = parseOptionalNumberInput(st.peMax);
  if (peMax !== "") next.pe_max = peMax;
  const upsideMin = parseOptionalNumberInput(st.upsideMin);
  if (upsideMin !== "") next.upside_min = upsideMin;
  const upsideMax = parseOptionalNumberInput(st.upsideMax);
  if (upsideMax !== "") next.upside_max = upsideMax;

  const sort = resolveSortKey(st.sort);
  const dir = st.dir === "asc" || st.dir === "desc" ? st.dir : defaultSortDirection(sort);
  if (!(sort === "tier_rank" && dir === "asc")) {
    next.sort = sort;
    next.dir = dir;
  }

  if (st.cols === "full") next.cols = "full";

  const compareIds = [];
  const seenCompare = new Set();
  const rawCompareList = Array.isArray(st.compare) ? flattenNested(st.compare) : [];
  for (const raw of rawCompareList) {
    const cid = normalizeWatchlistStockId(raw);
    if (cid && !seenCompare.has(cid) && compareIds.length < MAX_COMPARE_STOCKS) {
      seenCompare.add(cid);
      compareIds.push(cid);
    }
  }
  if (compareIds.length) next.compare = compareIds.join(",");

  const sigPart = (val) => (typeof val === "boolean" ? String(val) : safeString(val));
  const signature = Object.keys(next)
    .sort()
    .map((k) => `${k}=${Array.isArray(next[k]) ? next[k].map(sigPart).join("|") : sigPart(next[k])}`)
    .join("&");

  return { query: next, signature };
}

// ---------------------------------------------------------------------------
// Freshness & Zero-CLS Detail Hydration / Safe Fallback Merge (V-UX-03, V-UX-04)
// ---------------------------------------------------------------------------

export function buildValuationFreshness(snapshotAsOf, manifest) {
  const normalizedSnapshot = normalizeIsoDate(snapshotAsOf);
  const manifestKlineDate = resolveManifestKlineDate(manifest);
  const hasKlineLag = Boolean(
    normalizedSnapshot
    && manifestKlineDate
    && manifestKlineDate > normalizedSnapshot,
  );
  const lagNotice = hasKlineLag
    ? `收盤 K 線已更新至 ${manifestKlineDate}，估值快照基準日為 ${normalizedSnapshot}（將於盤後完整重算排程同步更新）。`
    : "";
  return {
    snapshotAsOf: normalizedSnapshot,
    manifestKlineDate,
    hasKlineLag,
    lagNotice,
  };
}

function isExplicitPeIndicator(obj) {
  if (!isPlainObject(obj)) return false;
  return (
    obj.band_metric === "pe"
    || obj.valuation_method === "own_pe"
    || obj.valuation_method === "peer_pe"
    || obj.method === "own_pe"
    || obj.method === "peer_pe"
    || obj.status === "ok_own_pe"
    || obj.status === "ok_peer_pe"
  );
}

function scrubPsPeFields(snap) {
  snap.current_pe = null;
  snap.pe_percentile = null;
  snap.peer_pe_percentile = null;
  snap.pe_q1 = null;
  snap.pe_q2 = null;
  snap.pe_q3 = null;
  snap.pe_q4 = null;
  snap.pe_q5 = null;
  return snap;
}

const TOP_LEVEL_PE_KEYS = Object.freeze([
  "current_pe",
  "pe_percentile",
  "pe_q1",
  "pe_q2",
  "pe_q3",
  "pe_q4",
  "pe_q5",
]);

const TOP_LEVEL_MODE_KEYS = Object.freeze([
  "status",
  "band_metric",
  "valuation_method",
  "method",
]);

const PRIMARY_VALUATION_SNAP_KEYS = Object.freeze([
  "anchor_values_json",
  "price_anchors_json",
  "price_b1",
  "price_b2",
  "price_b3",
  "price_b4",
  "price_b5",
  "pe_q1",
  "pe_q2",
  "pe_q3",
  "pe_q4",
  "pe_q5",
  "status",
  "status_reason",
  "valuation_method",
  "method",
  "band_metric",
  "band_source",
  "tier",
  "forecast_method",
  "target_period",
  "peer_count",
]);

function buildPrimaryValuationFromSnapshot(snap, effectiveMetric, defaultOnMissing = false) {
  const s = isPlainObject(snap) ? snap : {};
  const rawStatus = typeof s.status === "string" ? s.status.trim() : "";
  const isNonOk = isNonOkStatus(rawStatus);
  const rawMethod = typeof s.valuation_method === "string" && s.valuation_method.trim()
    ? s.valuation_method.trim()
    : (typeof s.method === "string" && s.method.trim() ? s.method.trim() : "");
  const rawBandMetric = typeof s.band_metric === "string" ? s.band_metric.trim() : "";
  const effectiveIsPs = effectiveMetric === true || effectiveMetric === "ps";
  const effectiveIsPb = effectiveMetric === "pb";
  const effectiveIsNonPe = effectiveIsPs || effectiveIsPb;

  if (isNonOk) {
    return {
      status: rawStatus,
      reason: s.status_reason,
      method: rawMethod || null,
      band_metric: rawBandMetric || null,
      target_period: s.target_period,
      band_source: s.band_source ?? null,
      forecast_method: s.forecast_method || "",
      tier: s.tier || "未知",
      metric_anchors: [],
      price_anchors: [],
      price_boundaries: [],
      peer_count: valuationFinite(s.peer_count) ?? 0,
    };
  }

  let metricAnchors = parseNumberList(s.anchor_values_json);
  if (!effectiveIsNonPe && metricAnchors.length !== 6) {
    const synthesized = synthesizeSixPeAnchorsFromQuantiles(extractSnapshotPeQuantiles(s));
    if (synthesized.length === 6) {
      metricAnchors = synthesized;
    }
  }
  const priceAnchors = parseNumberList(s.price_anchors_json);
  const explicitBounds = extractValidPriceBounds([
    s.price_b1,
    s.price_b2,
    s.price_b3,
    s.price_b4,
    s.price_b5,
  ]);
  const priceBoundaries = priceAnchors.length >= 6
    ? priceAnchors.slice(1, 6)
    : explicitBounds;

  const isPeIndicated = !effectiveIsNonPe && (
    defaultOnMissing
    || rawStatus === "ok_own_pe"
    || rawStatus === "ok_peer_pe"
    || rawBandMetric === "pe"
    || rawMethod === "own_pe"
    || rawMethod === "peer_pe"
    || metricAnchors.length === 6
  );

  const bandMetric = effectiveIsPs
    ? "ps"
    : (effectiveIsPb
        ? "pb"
        : (rawBandMetric && rawBandMetric !== "ps" && rawBandMetric !== "pb"
            ? rawBandMetric
            : (isPeIndicated ? "pe" : null)));

  let method;
  if (effectiveIsPs) {
    method = rawMethod && !["own_pe", "peer_pe", "own_pb", "peer_pb"].includes(rawMethod)
      ? rawMethod
      : "peer_ps";
  } else if (effectiveIsPb) {
    if (rawMethod === "own_pb" || rawMethod === "peer_pb") {
      method = rawMethod;
    } else if (rawStatus === "ok_own_pb") {
      method = "own_pb";
    } else {
      method = "peer_pb";
    }
  } else if (rawMethod && !["peer_ps", "own_pb", "peer_pb"].includes(rawMethod)) {
    method = rawMethod;
  } else if (rawStatus === "ok_peer_pe") {
    method = "peer_pe";
  } else if (isPeIndicated) {
    method = "own_pe";
  } else {
    method = null;
  }

  let status;
  if (effectiveIsPs) {
    status = rawStatus && !["ok_own_pe", "ok_peer_pe", "ok_own_pb", "ok_peer_pb"].includes(rawStatus)
      ? rawStatus
      : "ok_peer_ps";
  } else if (effectiveIsPb) {
    if (rawStatus === "ok_own_pb" || rawStatus === "ok_peer_pb") {
      status = rawStatus;
    } else {
      status = method === "own_pb" ? "ok_own_pb" : "ok_peer_pb";
    }
  } else {
    status = rawStatus && !["ok_peer_ps", "ok_own_pb", "ok_peer_pb"].includes(rawStatus)
      ? rawStatus
      : (defaultOnMissing ? "ok_own_pe" : s.status);
  }

  return {
    status,
    reason: s.status_reason,
    method,
    band_metric: bandMetric,
    target_period: s.target_period,
    band_source: s.band_source,
    forecast_method: s.forecast_method || "",
    tier: s.tier || "未知",
    metric_anchors: metricAnchors,
    price_anchors: priceAnchors,
    price_boundaries: priceBoundaries,
    peer_count: valuationFinite(s.peer_count) ?? 0,
  };
}

function buildPeerBasisFromSnapshot(snap, effectiveMetric, opts = {}) {
  const s = isPlainObject(snap) ? snap : {};
  const o = isPlainObject(opts) ? opts : {};
  const isNonOk = isNonOkStatus(s.status);
  const rawBandMetric = typeof s.band_metric === "string" ? s.band_metric.trim() : "";
  const effectiveIsPs = effectiveMetric === true || effectiveMetric === "ps";
  const effectiveIsPb = effectiveMetric === "pb";
  if (isNonOk) {
    return {
      source: s.band_source || null,
      sample_count: valuationFinite(s.peer_count) ?? 0,
      metric: rawBandMetric || null,
      precise_group: o.precise_group ?? (s.precise_group || ""),
      industry: o.industry ?? (s.industry || ""),
    };
  }
  return {
    source: s.band_source || o.fallbackSource || "",
    sample_count: valuationFinite(s.peer_count) ?? (valuationFinite(o.fallbackSampleCount) ?? 0),
    metric: effectiveIsPs
      ? "ps"
      : (effectiveIsPb ? "pb" : (rawBandMetric && rawBandMetric !== "ps" && rawBandMetric !== "pb" ? rawBandMetric : "pe")),
    precise_group: o.precise_group ?? (s.precise_group || ""),
    industry: o.industry ?? (s.industry || ""),
  };
}

function withQuantileFallbackAnchors(primary, isNonPe, isNonOk, quantiles) {
  if (!isPlainObject(primary) || isNonPe || isNonOk) return primary;
  if (parseMetricAnchors(primary.metric_anchors, null).length === 6) return primary;
  const synthesized = synthesizeSixPeAnchorsFromQuantiles(quantiles);
  if (synthesized.length !== 6) return primary;
  return {
    ...primary,
    metric_anchors: synthesized,
  };
}

function resolveHasConsensus(safePayload, payloadSnap, fallback = false) {
  if (typeof safePayload.has_consensus === "boolean") return safePayload.has_consensus;
  if (typeof payloadSnap.has_consensus === "boolean") return payloadSnap.has_consensus;
  if (safePayload.consensus !== undefined) return hasMeaningfulConsensus(safePayload.consensus);
  return Boolean(fallback);
}

function filterPlainObjectList(value) {
  return Array.isArray(value) ? value.filter(isPlainObject) : [];
}

function resolveHasCatalyst(safePayload, payloadSnap, fallback = false) {
  if (typeof safePayload.has_catalyst === "boolean") return safePayload.has_catalyst;
  if (typeof payloadSnap.has_catalyst === "boolean") return payloadSnap.has_catalyst;
  if (Array.isArray(safePayload.catalyst_scenarios)) {
    return filterPlainObjectList(safePayload.catalyst_scenarios).length > 0;
  }
  return Boolean(fallback);
}

export function buildDetailFromRow(row, detailIndexEntry = null) {
  if (!isPlainObject(row)) return null;
  const recentQuarters = Array.isArray(detailIndexEntry?.recent_quarters)
    ? detailIndexEntry.recent_quarters
    : [];
  const latestQuarterEps = recentQuarters.length
    ? valuationFinite(recentQuarters[recentQuarters.length - 1]?.eps)
    : null;
  const isNonOk = isNonOkStatus(row.status);
  const isPs = !isNonOk && isPsValuation(row);
  const isPb = !isNonOk && !isPs && isPbValuation(row);
  const isNonPe = isPs || isPb;
  const priceAnchors = isNonOk ? [] : parseNumberList(row.price_anchors_json);
  let metricAnchors = isNonOk ? [] : parseNumberList(row.anchor_values_json);
  const rowPeQuantiles = (isNonPe || isNonOk) ? [] : extractSnapshotPeQuantiles(row);
  if (!isNonOk && !isNonPe && metricAnchors.length !== 6 && rowPeQuantiles.length === 5) {
    const synthesized = synthesizeSixPeAnchorsFromQuantiles(rowPeQuantiles);
    if (synthesized.length === 6) metricAnchors = synthesized;
  }
  const fairPrice = isNonOk ? null : computeFairPrice(row);
  const upsidePct = isNonOk ? null : computeUpsidePct(row);
  const currentPe = (isNonPe || isNonOk) ? null : computeRowPe(row);
  const currentPs = computeRowPs(row);
  const qualityFlags = Array.isArray(row.quality_flags) ? row.quality_flags : [];

  const snapshot = {
    ...row,
    current_pe: currentPe,
    current_ps: currentPs,
    fair_price: fairPrice,
    upside_to_fair_pct: upsidePct,
    quality_flags: qualityFlags,
  };
  if (isNonPe || isNonOk) scrubPsPeFields(snapshot);

  return {
    stock_id: row.stock_id,
    name: row.name || "",
    industry: row.industry || "",
    precise_group: row.precise_group || "",
    hot_tags: Array.isArray(row.hot_tags) ? row.hot_tags : [],
    as_of: row.as_of || "",
    tiers: [...VALUATION_TIERS],
    fair_price: fairPrice,
    upside_to_fair_pct: upsidePct,
    current_ps: currentPs,
    pb_ratio: valuationFinite(row.pb_ratio),
    dividend_yield: valuationFinite(row.dividend_yield),
    official_pe: valuationFinite(row.official_pe),
    market_cap_billion: valuationFinite(row.market_cap_billion),
    peer_pe_percentile: (isNonPe || isNonOk) ? null : valuationFinite(row.peer_pe_percentile),
    revenue_avg_yoy: valuationFinite(row.revenue_avg_yoy),
    latest_eps_quarter: row.latest_eps_quarter || null,
    eps_quarters_count: valuationFinite(row.eps_quarters_count) ?? 0,
    eps_source: row.eps_source || null,
    has_consensus: Boolean(row.has_consensus),
    has_catalyst: Boolean(row.has_catalyst),
    quality_flags: qualityFlags,
    pb_reference: row.pb_reference || null,
    snapshot,
    primary_valuation: {
      status: row.status,
      reason: row.status_reason,
      method: row.valuation_method,
      band_metric: row.band_metric,
      target_period: row.target_period,
      band_source: row.band_source,
      forecast_method: row.forecast_method || "",
      tier: row.tier || "未知",
      metric_anchors: metricAnchors,
      price_anchors: priceAnchors,
      price_boundaries: isNonOk
        ? []
        : (priceAnchors.length >= 6
            ? priceAnchors.slice(1, 6)
            : extractValidPriceBounds([row.price_b1, row.price_b2, row.price_b3, row.price_b4, row.price_b5])),
      peer_count: row.peer_count || 0,
    },
    peer_basis: {
      source: row.band_source || "",
      sample_count: row.peer_count || 0,
      metric: row.band_metric || "",
      precise_group: row.precise_group || "",
      industry: row.industry || "",
    },
    estimates: {
      forecast_method: row.forecast_method || "",
      forecast_eps: valuationFinite(row.forecast_eps) ?? valuationFinite(row.annual_eps_est),
      ttm: valuationFinite(row.ttm_eps),
      forecast_low_eps: valuationFinite(row.forecast_low_eps),
      forecast_high_eps: valuationFinite(row.forecast_high_eps),
      forecast_confidence: row.forecast_confidence || "",
      revenue_avg_yoy: valuationFinite(row.revenue_avg_yoy),
      latest_eps_quarter: row.latest_eps_quarter || null,
      eps_quarters_count: valuationFinite(row.eps_quarters_count) ?? 0,
      eps_source: row.eps_source || null,
      latest_quarter_eps: latestQuarterEps,
      recent_quarters: recentQuarters,
    },
    pe_quantiles: rowPeQuantiles,
    pe_history: [],
    revenue_history: [],
    scenario_valuations: [],
    consensus: null,
    capital: null,
    catalyst_scenarios: [],
  };
}

export function mergeValuationDetail(rowDetail, payload, detailIndexEntry = null) {
  const safeRowDetail = isPlainObject(rowDetail) ? rowDetail : null;
  const safePayload = isPlainObject(payload) ? payload : {};
  const payloadSnap = isPlainObject(safePayload.snapshot) ? safePayload.snapshot : {};
  const hasPayloadSnapshot = Object.keys(payloadSnap).length > 0;
  const payloadPrimary = isPlainObject(safePayload.primary_valuation)
    && Object.keys(safePayload.primary_valuation).length > 0
    ? safePayload.primary_valuation
    : null;
  const payloadPeerBasis = isPlainObject(safePayload.peer_basis)
    && Object.keys(safePayload.peer_basis).length > 0
    ? safePayload.peer_basis
    : null;

  if (!safeRowDetail) {
    if (!hasPayloadSnapshot && !safePayload.stock_id) return null;
    const snap = { ...payloadSnap };
    const snapDeclaresNonOk = isNonOkStatus(snap.status)
      || (!Object.hasOwn(snap, "status") && isNonOkStatus(payloadPrimary?.status))
      || (!hasPayloadSnapshot && !payloadPrimary && isNonOkStatus(safePayload.status));
    const snapOrPrimaryPs = !snapDeclaresNonOk && (isPsValuation(snap) || isPsValuation(payloadPrimary));
    const snapOrPrimaryPb = !snapDeclaresNonOk && !snapOrPrimaryPs && (
      isPbValuation(snap) || isPbValuation(payloadPrimary)
    );
    const snapOrPrimaryPe = !snapDeclaresNonOk && !snapOrPrimaryPs && !snapOrPrimaryPb && (
      isExplicitPeIndicator(snap) || isExplicitPeIndicator(payloadPrimary)
    );
    const isPs = snapDeclaresNonOk
      ? false
      : (snapOrPrimaryPs ? true : ((snapOrPrimaryPb || snapOrPrimaryPe) ? false : isPsValuation(safePayload)));
    const isPb = (snapDeclaresNonOk || isPs)
      ? false
      : (snapOrPrimaryPb ? true : (snapOrPrimaryPe ? false : isPbValuation(safePayload)));
    const isNonPe = isPs || isPb;
    const effectiveMetric = isPs ? "ps" : (isPb ? "pb" : "pe");

    if (isNonPe || snapDeclaresNonOk) {
      scrubPsPeFields(snap);
    } else {
      snap.current_pe = computeRowPe(snap);
    }
    const resolvedCurrentPs = positiveFinite(safePayload.current_ps) ?? computeRowPs(snap);
    snap.current_ps = resolvedCurrentPs;

    const topFair = positiveFinite(safePayload.fair_price);
    const snapFair = computeFairPrice(snap);
    const resolvedFair = snapDeclaresNonOk ? null : (topFair ?? snapFair);
    snap.fair_price = resolvedFair;
    if (
      topFair !== null
      && valuationFinite(safePayload.upside_to_fair_pct) === null
      && snapFair !== null
      && snapFair !== topFair
    ) {
      delete snap.upside_to_fair_pct;
    }
    const resolvedUpside = snapDeclaresNonOk
      ? null
      : (valuationFinite(safePayload.upside_to_fair_pct) ?? computeUpsidePct(snap));
    snap.upside_to_fair_pct = resolvedUpside;

    let resolvedPeQuantiles = [];
    if (!isNonPe && !snapDeclaresNonOk) {
      const fromPayload = extractValidPeQuantiles(safePayload.pe_quantiles);
      resolvedPeQuantiles = fromPayload.length === 5 ? fromPayload : extractSnapshotPeQuantiles(snap);
    }

    const basePrimary = payloadPrimary
      || (hasPayloadSnapshot ? buildPrimaryValuationFromSnapshot(snap, effectiveMetric) : null);
    const resolvedPrimary = withQuantileFallbackAnchors(
      basePrimary,
      isNonPe,
      snapDeclaresNonOk,
      resolvedPeQuantiles,
    );
    const resolvedPeerBasis = payloadPeerBasis
      || (hasPayloadSnapshot
        ? buildPeerBasisFromSnapshot(snap, effectiveMetric, {
            precise_group: safeString(safePayload.precise_group).trim() || safeString(snap.precise_group).trim(),
            industry: safeString(safePayload.industry).trim() || safeString(snap.industry).trim(),
          })
        : null);
    const resolvedConsensus = hasMeaningfulConsensus(safePayload.consensus)
      ? safePayload.consensus
      : null;
    const resolvedQualityFlags = Array.isArray(safePayload.quality_flags)
      ? safePayload.quality_flags
      : (Array.isArray(snap.quality_flags) ? snap.quality_flags : []);
    snap.quality_flags = resolvedQualityFlags;

    const result = {
      ...safePayload,
      fair_price: resolvedFair,
      upside_to_fair_pct: resolvedUpside,
      current_ps: resolvedCurrentPs,
      peer_pe_percentile: (isNonPe || snapDeclaresNonOk)
        ? null
        : (valuationFinite(safePayload.peer_pe_percentile) ?? valuationFinite(snap.peer_pe_percentile)),
      has_consensus: resolveHasConsensus(safePayload, payloadSnap, false),
      has_catalyst: resolveHasCatalyst(safePayload, payloadSnap, false),
      consensus: resolvedConsensus,
      snapshot: snap,
      primary_valuation: resolvedPrimary,
      peer_basis: resolvedPeerBasis,
      pe_quantiles: resolvedPeQuantiles,
      pe_history: Array.isArray(safePayload.pe_history) ? safePayload.pe_history : [],
      revenue_history: Array.isArray(safePayload.revenue_history) ? safePayload.revenue_history : [],
      scenario_valuations: filterPlainObjectList(safePayload.scenario_valuations),
      catalyst_scenarios: filterPlainObjectList(safePayload.catalyst_scenarios),
      quality_flags: resolvedQualityFlags,
    };

    if (isNonPe || snapDeclaresNonOk) {
      for (const k of TOP_LEVEL_PE_KEYS) {
        if (Object.hasOwn(result, k)) result[k] = null;
      }
    }
    if (!isPs) {
      if (result.band_metric === "ps") result.band_metric = snapDeclaresNonOk ? (snap.band_metric ?? null) : (snap.band_metric || effectiveMetric);
      if (result.status === "ok_peer_ps") result.status = snap.status ?? null;
      if (result.valuation_method === "peer_ps") result.valuation_method = snap.valuation_method ?? null;
      if (result.method === "peer_ps") result.method = snap.valuation_method ?? null;
    }
    if (!isPb) {
      if (result.band_metric === "pb") result.band_metric = snapDeclaresNonOk ? (snap.band_metric ?? null) : (snap.band_metric || effectiveMetric);
      if (result.status === "ok_own_pb" || result.status === "ok_peer_pb") result.status = snap.status ?? null;
      if (result.valuation_method === "own_pb" || result.valuation_method === "peer_pb") result.valuation_method = snap.valuation_method ?? null;
      if (result.method === "own_pb" || result.method === "peer_pb") result.method = snap.valuation_method ?? null;
    }
    if (snapDeclaresNonOk) {
      for (const k of TOP_LEVEL_MODE_KEYS) {
        if (Object.hasOwn(result, k)) {
          if (k === "status") result[k] = snap.status ?? payloadPrimary?.status ?? result[k];
          else if (k === "band_metric") result[k] = snap.band_metric ?? null;
          else if (k === "valuation_method") result[k] = snap.valuation_method ?? null;
          else result[k] = snap.method ?? snap.valuation_method ?? null;
        }
      }
    }
    return result;
  }

  // Protect against empty static fallback (`snapshot: {}`) wiping hydrated row metrics
  if (!hasPayloadSnapshot) {
    const rawFallbackConsensus = safePayload.consensus !== undefined
      ? safePayload.consensus
      : safeRowDetail.consensus;
    const resolvedFallbackConsensus = hasMeaningfulConsensus(rawFallbackConsensus)
      ? rawFallbackConsensus
      : null;
    const payloadFallbackCatalysts = filterPlainObjectList(safePayload.catalyst_scenarios);
    const resolvedFallbackCatalysts = payloadFallbackCatalysts.length
      ? payloadFallbackCatalysts
      : filterPlainObjectList(safeRowDetail.catalyst_scenarios);
    const payloadFallbackScenarios = filterPlainObjectList(safePayload.scenario_valuations);
    const resolvedFallbackScenarios = payloadFallbackScenarios.length
      ? payloadFallbackScenarios
      : filterPlainObjectList(safeRowDetail.scenario_valuations);
    return {
      ...safeRowDetail,
      pe_history: Array.isArray(safePayload.pe_history) && safePayload.pe_history.length
        ? safePayload.pe_history
        : safeRowDetail.pe_history,
      revenue_history: Array.isArray(safePayload.revenue_history) && safePayload.revenue_history.length
        ? safePayload.revenue_history
        : safeRowDetail.revenue_history,
      consensus: resolvedFallbackConsensus,
      capital: isPlainObject(safePayload.capital) ? safePayload.capital : safeRowDetail.capital,
      scenario_valuations: resolvedFallbackScenarios,
      catalyst_scenarios: resolvedFallbackCatalysts,
      has_consensus: resolveHasConsensus(
        safePayload,
        payloadSnap,
        resolvedFallbackConsensus !== null || Boolean(safeRowDetail.has_consensus),
      ),
      has_catalyst: resolveHasCatalyst(
        safePayload,
        payloadSnap,
        resolvedFallbackCatalysts.length > 0 || Boolean(safeRowDetail.has_catalyst),
      ),
    };
  }

  const baseSnap = isPlainObject(safeRowDetail.snapshot) ? { ...safeRowDetail.snapshot } : {};
  const wasNonOk = isNonOkStatus(baseSnap.status) || isNonOkStatus(safeRowDetail.primary_valuation?.status);
  const wasPs = !wasNonOk && (
    isPsValuation(baseSnap)
    || isPsValuation(safeRowDetail.primary_valuation)
    || isPsValuation(safeRowDetail)
  );
  const wasPb = !wasNonOk && !wasPs && (
    isPbValuation(baseSnap)
    || isPbValuation(safeRowDetail.primary_valuation)
    || isPbValuation(safeRowDetail)
  );
  const payloadDeclaresNonOk = isNonOkStatus(payloadSnap.status)
    || (!Object.hasOwn(payloadSnap, "status") && isNonOkStatus(payloadPrimary?.status));
  const snapOrPrimaryDeclaresPs = !payloadDeclaresNonOk && (
    isPsValuation(payloadSnap) || isPsValuation(payloadPrimary)
  );
  const snapOrPrimaryDeclaresPb = !payloadDeclaresNonOk && !snapOrPrimaryDeclaresPs && (
    isPbValuation(payloadSnap) || isPbValuation(payloadPrimary)
  );
  const snapOrPrimaryDeclaresPe = !payloadDeclaresNonOk && !snapOrPrimaryDeclaresPs && !snapOrPrimaryDeclaresPb && (
    isExplicitPeIndicator(payloadSnap) || isExplicitPeIndicator(payloadPrimary)
  );
  const payloadDeclaresPs = !payloadDeclaresNonOk && (
    snapOrPrimaryDeclaresPs || (!(snapOrPrimaryDeclaresPb || snapOrPrimaryDeclaresPe) && isPsValuation(safePayload))
  );
  const payloadDeclaresPb = !payloadDeclaresNonOk && !payloadDeclaresPs && (
    snapOrPrimaryDeclaresPb || (!snapOrPrimaryDeclaresPe && isPbValuation(safePayload))
  );
  const payloadDeclaresPe = !payloadDeclaresNonOk && !payloadDeclaresPs && !payloadDeclaresPb && (
    snapOrPrimaryDeclaresPe || isExplicitPeIndicator(safePayload)
  );
  const effectiveIsPs = payloadDeclaresNonOk
    ? false
    : (payloadDeclaresPs ? true : ((payloadDeclaresPb || payloadDeclaresPe) ? false : wasPs));
  const effectiveIsPb = (payloadDeclaresNonOk || effectiveIsPs)
    ? false
    : (payloadDeclaresPb ? true : (payloadDeclaresPe ? false : wasPb));
  const effectiveIsNonPe = effectiveIsPs || effectiveIsPb;
  const effectiveMetric = effectiveIsPs ? "ps" : (effectiveIsPb ? "pb" : "pe");
  const effectiveIsNonOk = payloadDeclaresNonOk
    || (!payloadDeclaresPs && !payloadDeclaresPb && !payloadDeclaresPe && !Object.hasOwn(payloadSnap, "status") && wasNonOk);
  const modeTransitioned = (wasPs !== effectiveIsPs)
    || (wasPb !== effectiveIsPb)
    || (payloadDeclaresNonOk && !wasNonOk)
    || (wasNonOk && (payloadDeclaresPs || payloadDeclaresPb || payloadDeclaresPe));

  if (modeTransitioned) {
    const staleModeKeys = [
      "status",
      "status_reason",
      "valuation_method",
      "method",
      "band_metric",
      "band_source",
      "peer_count",
      "forecast_method",
      "tier",
      "tier_rank",
      "anchor_values_json",
      "price_anchors_json",
      "price_b1",
      "price_b2",
      "price_b3",
      "price_b4",
      "price_b5",
      "fair_price",
      "upside_to_fair_pct",
      "current_pe",
      "pe_percentile",
      "peer_pe_percentile",
      "pe_q1",
      "pe_q2",
      "pe_q3",
      "pe_q4",
      "pe_q5",
    ];
    for (const k of staleModeKeys) {
      delete baseSnap[k];
    }
  } else if (
    Object.hasOwn(payloadSnap, "status")
    && payloadSnap.status !== baseSnap.status
    && !Object.hasOwn(payloadSnap, "valuation_method")
    && !Object.hasOwn(payloadSnap, "method")
  ) {
    delete baseSnap.valuation_method;
    delete baseSnap.method;
  }

  const payloadUpdatedPriceBounds = ["price_b1", "price_b2", "price_b3", "price_b4", "price_b5"]
    .some((k) => Object.hasOwn(payloadSnap, k));
  if (!modeTransitioned && payloadUpdatedPriceBounds && !Object.hasOwn(payloadSnap, "price_anchors_json")) {
    delete baseSnap.price_anchors_json;
  }

  const mergedSnap = {
    ...baseSnap,
    ...payloadSnap,
  };
  if (modeTransitioned) {
    if (effectiveIsNonOk) {
      if (!mergedSnap.status && payloadPrimary?.status) {
        mergedSnap.status = payloadPrimary.status;
      }
    } else if (effectiveIsPs) {
      mergedSnap.band_metric = "ps";
      if (!mergedSnap.valuation_method) mergedSnap.valuation_method = "peer_ps";
      if (!mergedSnap.status) mergedSnap.status = "ok_peer_ps";
    } else if (effectiveIsPb) {
      mergedSnap.band_metric = "pb";
      if (!mergedSnap.valuation_method) {
        mergedSnap.valuation_method = mergedSnap.status === "ok_own_pb" ? "own_pb" : "peer_pb";
      }
      if (!mergedSnap.status) {
        mergedSnap.status = mergedSnap.valuation_method === "own_pb" ? "ok_own_pb" : "ok_peer_pb";
      }
    } else {
      mergedSnap.band_metric = mergedSnap.band_metric && mergedSnap.band_metric !== "ps" && mergedSnap.band_metric !== "pb"
        ? mergedSnap.band_metric
        : "pe";
      if (!mergedSnap.valuation_method) {
        mergedSnap.valuation_method = mergedSnap.status === "ok_peer_pe" ? "peer_pe" : "own_pe";
      }
      if (!mergedSnap.status) mergedSnap.status = "ok_own_pe";
    }
  }

  const topFairPrice = positiveFinite(safePayload.fair_price);
  const snapFairInput = positiveFinite(payloadSnap.fair_price);
  const payloadUpdatedBandMidInputs = Object.hasOwn(payloadSnap, "price_b2")
    || Object.hasOwn(payloadSnap, "price_b3");
  const payloadHasExplicitFair = topFairPrice !== null || snapFairInput !== null;
  const payloadUpdatedFair = payloadUpdatedBandMidInputs
    || Object.hasOwn(payloadSnap, "fair_price")
    || topFairPrice !== null;
  const payloadHasExplicitUpside = valuationFinite(safePayload.upside_to_fair_pct) !== null
    || valuationFinite(payloadSnap.upside_to_fair_pct) !== null;
  const payloadUpdatedUpsideInputs = payloadUpdatedFair
    || Object.hasOwn(payloadSnap, "current_close");

  if (!payloadHasExplicitFair && (payloadUpdatedBandMidInputs || modeTransitioned)) {
    delete mergedSnap.fair_price;
  }
  if (!effectiveIsNonOk && topFairPrice !== null) {
    mergedSnap.fair_price = topFairPrice;
    if (
      valuationFinite(safePayload.upside_to_fair_pct) === null
      && snapFairInput !== null
      && snapFairInput !== topFairPrice
    ) {
      delete mergedSnap.upside_to_fair_pct;
    }
  }
  if (!payloadHasExplicitUpside && (payloadUpdatedUpsideInputs || modeTransitioned)) {
    delete mergedSnap.upside_to_fair_pct;
  }

  if (effectiveIsNonOk) {
    scrubPsPeFields(mergedSnap);
    mergedSnap.fair_price = null;
    mergedSnap.upside_to_fair_pct = null;
  } else if (effectiveIsNonPe) {
    scrubPsPeFields(mergedSnap);
  } else {
    const payloadUpdatedPeInputs = Object.hasOwn(payloadSnap, "current_close")
      || Object.hasOwn(payloadSnap, "annual_eps_est")
      || Object.hasOwn(payloadSnap, "forecast_eps");
    if (!Object.hasOwn(payloadSnap, "current_pe") && (payloadUpdatedPeInputs || modeTransitioned)) {
      delete mergedSnap.current_pe;
    }
    mergedSnap.current_pe = computeRowPe(mergedSnap);
  }

  const topCurrentPs = positiveFinite(safePayload.current_ps);
  const snapCurrentPs = computeRowPs(mergedSnap);
  const resolvedCurrentPs = topCurrentPs
    ?? snapCurrentPs
    ?? ((Object.hasOwn(payloadSnap, "current_ps") || Object.hasOwn(safePayload, "current_ps"))
      ? null
      : positiveFinite(safeRowDetail.current_ps));
  mergedSnap.current_ps = resolvedCurrentPs;

  if (!effectiveIsNonOk) {
    mergedSnap.fair_price = computeFairPrice(mergedSnap);
    mergedSnap.upside_to_fair_pct = computeUpsidePct(mergedSnap);
  }

  const payloadEst = isPlainObject(safePayload.estimates) ? safePayload.estimates : {};
  const fallbackQuarters = Array.isArray(detailIndexEntry?.recent_quarters)
    ? detailIndexEntry.recent_quarters
    : (safeRowDetail.estimates?.recent_quarters || []);
  const mergedEstimates = {
    ...(isPlainObject(safeRowDetail.estimates) ? safeRowDetail.estimates : {}),
    ...payloadEst,
    recent_quarters: Array.isArray(payloadEst.recent_quarters) && payloadEst.recent_quarters.length
      ? payloadEst.recent_quarters
      : fallbackQuarters,
  };

  const mergedQualityFlags = Array.isArray(safePayload.quality_flags)
    ? safePayload.quality_flags
    : (Object.hasOwn(payloadSnap, "quality_flags") && Array.isArray(payloadSnap.quality_flags)
        ? payloadSnap.quality_flags
        : (Array.isArray(safeRowDetail.quality_flags) ? safeRowDetail.quality_flags : []));
  mergedSnap.quality_flags = mergedQualityFlags;

  const rawSeededConsensus = safePayload.consensus !== undefined
    ? safePayload.consensus
    : safeRowDetail.consensus;
  const resolvedSeededConsensus = hasMeaningfulConsensus(rawSeededConsensus)
    ? rawSeededConsensus
    : null;
  const resolvedHasConsensus = resolveHasConsensus(safePayload, payloadSnap, safeRowDetail.has_consensus);
  const resolvedHasCatalyst = resolveHasCatalyst(safePayload, payloadSnap, safeRowDetail.has_catalyst);

  const payloadExplicitNullQuantiles = Array.isArray(safePayload.pe_quantiles)
    && safePayload.pe_quantiles.length === 5
    && safePayload.pe_quantiles.every((v) => v === null || v === undefined);
  const payloadDeclaresPeQuantiles = ["pe_q1", "pe_q2", "pe_q3", "pe_q4", "pe_q5"]
    .some((k) => Object.hasOwn(payloadSnap, k))
    || payloadExplicitNullQuantiles;
  let resolvedPeQuantiles = [];
  if (!effectiveIsNonPe && !effectiveIsNonOk) {
    const fromPayload = extractValidPeQuantiles(safePayload.pe_quantiles);
    if (fromPayload.length === 5) {
      resolvedPeQuantiles = fromPayload;
    } else if (payloadExplicitNullQuantiles && extractSnapshotPeQuantiles(payloadSnap).length !== 5) {
      mergedSnap.pe_q1 = null;
      mergedSnap.pe_q2 = null;
      mergedSnap.pe_q3 = null;
      mergedSnap.pe_q4 = null;
      mergedSnap.pe_q5 = null;
    } else {
      const fromSnap = extractSnapshotPeQuantiles(mergedSnap);
      if (fromSnap.length === 5) {
        resolvedPeQuantiles = fromSnap;
      } else if (!modeTransitioned && !payloadDeclaresPeQuantiles) {
        resolvedPeQuantiles = extractValidPeQuantiles(safeRowDetail.pe_quantiles);
      }
    }
  }

  const payloadUpdatedPrimaryFields = PRIMARY_VALUATION_SNAP_KEYS.some((k) => Object.hasOwn(payloadSnap, k));
  let resolvedPrimaryValuation;
  if (payloadPrimary) {
    resolvedPrimaryValuation = withQuantileFallbackAnchors(
      payloadPrimary,
      effectiveIsNonPe,
      effectiveIsNonOk,
      resolvedPeQuantiles,
    );
  } else if (modeTransitioned || payloadUpdatedPrimaryFields || !isPlainObject(safeRowDetail.primary_valuation)) {
    const rebuilt = buildPrimaryValuationFromSnapshot(
      mergedSnap,
      effectiveMetric,
      modeTransitioned && !effectiveIsNonOk,
    );
    if (!modeTransitioned && !effectiveIsNonOk && isPlainObject(safeRowDetail.primary_valuation)) {
      if (
        !Object.hasOwn(payloadSnap, "anchor_values_json")
        && !rebuilt.metric_anchors.length
        && Array.isArray(safeRowDetail.primary_valuation.metric_anchors)
      ) {
        rebuilt.metric_anchors = safeRowDetail.primary_valuation.metric_anchors;
      }
      if (
        !payloadUpdatedPriceBounds
        && !Object.hasOwn(payloadSnap, "price_anchors_json")
        && !rebuilt.price_anchors.length
        && Array.isArray(safeRowDetail.primary_valuation.price_anchors)
      ) {
        rebuilt.price_anchors = safeRowDetail.primary_valuation.price_anchors;
      }
      if (
        !payloadUpdatedPriceBounds
        && !Object.hasOwn(payloadSnap, "price_anchors_json")
        && !rebuilt.price_boundaries.length
        && Array.isArray(safeRowDetail.primary_valuation.price_boundaries)
      ) {
        rebuilt.price_boundaries = safeRowDetail.primary_valuation.price_boundaries;
      }
    }
    resolvedPrimaryValuation = withQuantileFallbackAnchors(
      rebuilt,
      effectiveIsNonPe,
      effectiveIsNonOk,
      resolvedPeQuantiles,
    );
  } else {
    resolvedPrimaryValuation = withQuantileFallbackAnchors(
      safeRowDetail.primary_valuation,
      effectiveIsNonPe,
      effectiveIsNonOk,
      resolvedPeQuantiles,
    );
  }

  const resolvedPreciseGroup = safeString(safePayload.precise_group).trim()
    || safeString(mergedSnap.precise_group).trim()
    || safeString(safeRowDetail.precise_group).trim();
  const resolvedIndustry = safeString(safePayload.industry).trim()
    || safeString(mergedSnap.industry).trim()
    || safeString(safeRowDetail.industry).trim();

  const resolvedPeerBasis = payloadPeerBasis || buildPeerBasisFromSnapshot(mergedSnap, effectiveMetric, {
    precise_group: resolvedPreciseGroup,
    industry: resolvedIndustry,
    fallbackSource: (modeTransitioned || effectiveIsNonOk) ? "" : safeString(safeRowDetail.peer_basis?.source),
    fallbackSampleCount: (modeTransitioned || effectiveIsNonOk) ? 0 : (valuationFinite(safeRowDetail.peer_basis?.sample_count) ?? 0),
  });

  const resolvedFairPrice = effectiveIsNonOk
    ? null
    : (topFairPrice
      ?? mergedSnap.fair_price
      ?? ((payloadUpdatedFair || modeTransitioned) ? null : positiveFinite(safeRowDetail.fair_price)));
  const resolvedUpsidePct = effectiveIsNonOk
    ? null
    : (valuationFinite(safePayload.upside_to_fair_pct)
      ?? mergedSnap.upside_to_fair_pct
      ?? ((payloadUpdatedUpsideInputs || modeTransitioned) ? null : valuationFinite(safeRowDetail.upside_to_fair_pct)));

  const payloadDeclaresPeerPePct = Object.hasOwn(safePayload, "peer_pe_percentile")
    || Object.hasOwn(payloadSnap, "peer_pe_percentile");
  const resolvedPeerPePercentile = (effectiveIsNonPe || effectiveIsNonOk)
    ? null
    : (payloadDeclaresPeerPePct
      ? (valuationFinite(safePayload.peer_pe_percentile) ?? valuationFinite(payloadSnap.peer_pe_percentile))
      : (valuationFinite(mergedSnap.peer_pe_percentile)
        ?? (modeTransitioned ? null : valuationFinite(safeRowDetail.peer_pe_percentile))));
  mergedSnap.peer_pe_percentile = resolvedPeerPePercentile;

  const cleanedRowDetail = { ...safeRowDetail };
  if (modeTransitioned || effectiveIsNonOk) {
    for (const k of TOP_LEVEL_MODE_KEYS) {
      delete cleanedRowDetail[k];
    }
  }

  const merged = {
    ...cleanedRowDetail,
    ...safePayload,
    as_of: safePayload.as_of || mergedSnap.as_of || safeRowDetail.as_of || "",
    precise_group: resolvedPreciseGroup,
    industry: resolvedIndustry,
    hot_tags: Array.isArray(safePayload.hot_tags) && safePayload.hot_tags.length
      ? safePayload.hot_tags
      : safeRowDetail.hot_tags,
    fair_price: resolvedFairPrice,
    upside_to_fair_pct: resolvedUpsidePct,
    current_ps: resolvedCurrentPs,
    pb_ratio: valuationFinite(safePayload.pb_ratio) ?? valuationFinite(mergedSnap.pb_ratio) ?? safeRowDetail.pb_ratio,
    dividend_yield: valuationFinite(safePayload.dividend_yield) ?? valuationFinite(mergedSnap.dividend_yield) ?? safeRowDetail.dividend_yield,
    official_pe: valuationFinite(safePayload.official_pe) ?? valuationFinite(mergedSnap.official_pe) ?? safeRowDetail.official_pe,
    market_cap_billion: valuationFinite(safePayload.market_cap_billion) ?? valuationFinite(mergedSnap.market_cap_billion) ?? safeRowDetail.market_cap_billion,
    peer_pe_percentile: resolvedPeerPePercentile,
    revenue_avg_yoy: valuationFinite(safePayload.revenue_avg_yoy) ?? valuationFinite(mergedEstimates.revenue_avg_yoy) ?? safeRowDetail.revenue_avg_yoy,
    latest_eps_quarter: safePayload.latest_eps_quarter || mergedSnap.latest_eps_quarter || safeRowDetail.latest_eps_quarter,
    eps_quarters_count: valuationFinite(safePayload.eps_quarters_count) ?? valuationFinite(mergedSnap.eps_quarters_count) ?? safeRowDetail.eps_quarters_count,
    eps_source: safePayload.eps_source || mergedSnap.eps_source || safeRowDetail.eps_source,
    has_consensus: resolvedHasConsensus,
    has_catalyst: resolvedHasCatalyst,
    consensus: resolvedSeededConsensus,
    quality_flags: mergedQualityFlags,
    pb_reference: safePayload.pb_reference ?? mergedSnap.pb_reference ?? safeRowDetail.pb_reference ?? null,
    snapshot: mergedSnap,
    primary_valuation: resolvedPrimaryValuation,
    peer_basis: resolvedPeerBasis,
    estimates: mergedEstimates,
    pe_quantiles: resolvedPeQuantiles,
    pe_history: Array.isArray(safePayload.pe_history) ? safePayload.pe_history : [],
    revenue_history: Array.isArray(safePayload.revenue_history) ? safePayload.revenue_history : [],
    scenario_valuations: filterPlainObjectList(safePayload.scenario_valuations),
    catalyst_scenarios: filterPlainObjectList(safePayload.catalyst_scenarios),
  };

  if (effectiveIsNonPe || effectiveIsNonOk) {
    for (const k of TOP_LEVEL_PE_KEYS) {
      if (Object.hasOwn(merged, k)) merged[k] = null;
    }
  }
  if (!effectiveIsPs) {
    if (merged.band_metric === "ps") merged.band_metric = effectiveIsNonOk ? (mergedSnap.band_metric ?? null) : (mergedSnap.band_metric || effectiveMetric);
    if (merged.status === "ok_peer_ps") merged.status = mergedSnap.status ?? null;
    if (merged.valuation_method === "peer_ps") merged.valuation_method = mergedSnap.valuation_method ?? null;
    if (merged.method === "peer_ps") merged.method = mergedSnap.valuation_method ?? null;
  }
  if (!effectiveIsPb) {
    if (merged.band_metric === "pb") merged.band_metric = effectiveIsNonOk ? (mergedSnap.band_metric ?? null) : (mergedSnap.band_metric || effectiveMetric);
    if (merged.status === "ok_own_pb" || merged.status === "ok_peer_pb") merged.status = mergedSnap.status ?? null;
    if (merged.valuation_method === "own_pb" || merged.valuation_method === "peer_pb") merged.valuation_method = mergedSnap.valuation_method ?? null;
    if (merged.method === "own_pb" || merged.method === "peer_pb") merged.method = mergedSnap.valuation_method ?? null;
  }
  if (effectiveIsNonOk) {
    for (const k of TOP_LEVEL_MODE_KEYS) {
      if (Object.hasOwn(merged, k)) {
        if (k === "status") merged[k] = mergedSnap.status ?? null;
        else if (k === "band_metric") merged[k] = mergedSnap.band_metric ?? null;
        else if (k === "valuation_method") merged[k] = mergedSnap.valuation_method ?? null;
        else merged[k] = mergedSnap.method ?? mergedSnap.valuation_method ?? null;
      }
    }
  }
  return merged;
}

// ---------------------------------------------------------------------------
// V-UX-07: Compare Tray, UTF-8 BOM RFC-4180 CSV & Review Queue Safety
// ---------------------------------------------------------------------------

export function toggleCompareStock(currentIds, stockId, maxItems = MAX_COMPARE_STOCKS) {
  const rawCap = valuationFinite(maxItems);
  const cap = rawCap !== null && Number.isInteger(rawCap) && rawCap > 0
    ? rawCap
    : MAX_COMPARE_STOCKS;
  const sid = normalizeWatchlistStockId(stockId);
  const existing = [];
  const seen = new Set();
  for (const raw of Array.isArray(currentIds) ? currentIds : []) {
    const id = normalizeWatchlistStockId(raw);
    if (id && !seen.has(id)) {
      seen.add(id);
      existing.push(id);
    }
  }
  if (!sid) {
    return { ids: existing.slice(0, cap), added: false, removed: false, limitReached: false };
  }
  if (seen.has(sid)) {
    return {
      ids: existing.filter((id) => id !== sid).slice(0, cap),
      added: false,
      removed: true,
      limitReached: false,
    };
  }
  if (existing.length >= cap) {
    return {
      ids: existing.slice(0, cap),
      added: false,
      removed: false,
      limitReached: true,
    };
  }
  return {
    ids: [...existing, sid],
    added: true,
    removed: false,
    limitReached: false,
  };
}

export function buildValuationCompareItems(rows, compareIds) {
  const byId = new Map();
  for (const r of Array.isArray(rows) ? rows : []) {
    if (!isPlainObject(r)) continue;
    const sid = normalizeWatchlistStockId(r.stock_id);
    if (sid) byId.set(sid, r);
  }
  const items = [];
  const seen = new Set();
  for (const raw of Array.isArray(compareIds) ? compareIds : []) {
    if (items.length >= MAX_COMPARE_STOCKS) break;
    const sid = normalizeWatchlistStockId(raw);
    if (!sid || seen.has(sid) || !byId.has(sid)) continue;
    seen.add(sid);
    const r = byId.get(sid);
    const isPs = isPsValuation(r);
    const isPb = !isPs && isPbValuation(r);
    const isNonPe = isPs || isPb;
    items.push({
      stock_id: sid,
      name: safeString(r.name) || EM_DASH,
      industry: safeString(r.industry),
      precise_group: safeString(r.precise_group),
      isPs,
      isPb,
      current_close: valuationFinite(r.current_close),
      tier: safeString(r.tier) || "未知",
      fair_price: computeFairPrice(r),
      fair_range: formatRowFairRange(r),
      upside_to_fair_pct: computeUpsidePct(r),
      current_pe: isNonPe ? null : computeRowPe(r),
      current_ps: computeRowPs(r),
      multiple_label: formatRowMultiple(r),
      pb_ratio: valuationFinite(r.pb_ratio),
      dividend_yield: valuationFinite(r.dividend_yield),
      forecast_eps: valuationFinite(r.annual_eps_est) ?? valuationFinite(r.forecast_eps),
      ttm_eps: valuationFinite(r.ttm_eps),
      pe_percentile: isNonPe ? null : valuationFinite(r.pe_percentile),
      revenue_avg_yoy: valuationFinite(r.revenue_avg_yoy),
      market_cap_billion: valuationFinite(r.market_cap_billion),
      status: safeString(r.status),
      status_label: valuationStatusLabel(r.status),
      forecast_method_label: forecastMethodLabel(r.forecast_method),
    });
  }

  const highlights = {
    bestUpsideId: null,
    lowestPeId: null,
    highestYieldId: null,
    highestRevYoyId: null,
  };
  if (items.length >= 2) {
    let bestUpside = -Infinity;
    let lowestPe = Infinity;
    let highestYield = -Infinity;
    let highestRev = -Infinity;
    for (const item of items) {
      if (item.upside_to_fair_pct !== null && item.upside_to_fair_pct > bestUpside) {
        bestUpside = item.upside_to_fair_pct;
        highlights.bestUpsideId = item.stock_id;
      }
      if (!item.isPs && !item.isPb && item.current_pe !== null && item.current_pe > 0 && item.current_pe < lowestPe) {
        lowestPe = item.current_pe;
        highlights.lowestPeId = item.stock_id;
      }
      if (item.dividend_yield !== null && item.dividend_yield > highestYield) {
        highestYield = item.dividend_yield;
        highlights.highestYieldId = item.stock_id;
      }
      if (item.revenue_avg_yoy !== null && item.revenue_avg_yoy > highestRev) {
        highestRev = item.revenue_avg_yoy;
        highlights.highestRevYoyId = item.stock_id;
      }
    }
  }

  return { items, highlights };
}

const CSV_FORMULA_PREFIX_RE = /^(?:[=+\-@\t\r]|[\s\u0000-\u001F]+[=+\-@])/;
const CSV_NUMERIC_TAG = Symbol("csvNumeric");

function escapeCsvCell(value, { numeric = false } = {}) {
  if (value === null || value === undefined) return "";
  let str = safeString(value);
  if (!numeric && str && CSV_FORMULA_PREFIX_RE.test(str)) {
    str = `'${str}`;
  }
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`;
  }
  return str;
}

function csvNumeric(value, digits = 2) {
  const n = valuationFinite(value);
  return { [CSV_NUMERIC_TAG]: true, value: n === null ? "" : toCleanFixed(n, digits) };
}

function formatCsvCell(cell) {
  if (
    cell
    && typeof cell === "object"
    && Object.hasOwn(cell, CSV_NUMERIC_TAG)
    && cell[CSV_NUMERIC_TAG] === true
  ) {
    return escapeCsvCell(cell.value, { numeric: true });
  }
  return escapeCsvCell(cell, { numeric: false });
}

const CSV_HEADERS = Object.freeze([
  "代碼",
  "名稱",
  "產業",
  "可比族群",
  "收盤價",
  "估值帶",
  "合理價中位",
  "合理價空間(%)",
  "合理價區間",
  "本益比(PE)",
  "股價營收比(P/S)",
  "股價淨值比(P/B)",
  "殖利率(%)",
  "預估EPS",
  "TTM EPS",
  "EPS分級",
  "近月營收YoY(%)",
  "PE百分位(%)",
  "市值(億)",
  "估值模型",
  "EPS方法",
  "信心度",
  "最新財報季",
  "資料品質標記",
  "快照基準日",
]);

export function buildValuationCsv(rows) {
  const lines = [CSV_HEADERS.map((h) => escapeCsvCell(h)).join(",")];
  for (const r of Array.isArray(rows) ? rows : []) {
    if (!isPlainObject(r)) continue;
    const isPs = isPsValuation(r);
    const isPb = !isPs && isPbValuation(r);
    const isNonPe = isPs || isPb;
    const fairPrice = computeFairPrice(r);
    const upsidePct = computeUpsidePct(r);
    const fairRange = formatRowFairRange(r);
    const pe = isNonPe ? null : computeRowPe(r);
    const ps = computeRowPs(r);
    const flags = describeQualityFlags(r.quality_flags).map((f) => f.shortLabel).join(";");

    const cells = [
      safeString(r.stock_id),
      safeString(r.name),
      safeString(r.industry),
      safeString(r.precise_group),
      csvNumeric(r.current_close, 2),
      safeString(r.tier),
      csvNumeric(fairPrice, fairPrice !== null ? priceDecimals(fairPrice) : 2),
      csvNumeric(upsidePct, 2),
      fairRange === EM_DASH ? "" : fairRange,
      csvNumeric(pe, 2),
      csvNumeric(ps, 2),
      csvNumeric(r.pb_ratio, 2),
      csvNumeric(r.dividend_yield, 2),
      csvNumeric(valuationFinite(r.annual_eps_est) ?? valuationFinite(r.forecast_eps), 2),
      csvNumeric(r.ttm_eps, 2),
      safeString(r.eps_grade),
      csvNumeric(r.revenue_avg_yoy, 2),
      isNonPe ? "" : csvNumeric(r.pe_percentile, 1),
      csvNumeric(r.market_cap_billion, 2),
      valuationStatusLabel(r.status),
      r.forecast_method ? forecastMethodLabel(r.forecast_method) : "",
      r.forecast_confidence ? forecastConfidenceLabel(r.forecast_confidence) : "",
      safeString(r.latest_eps_quarter),
      flags,
      safeString(r.as_of),
    ];
    lines.push(cells.map(formatCsvCell).join(","));
  }
  return `\uFEFF${lines.join("\r\n")}\r\n`;
}

export function isSafeHttpUrl(raw) {
  if (typeof raw !== "string") return false;
  if (/[\u0000-\u001F\u007F]/.test(raw)) return false;
  const trimmed = raw.trim();
  if (!trimmed) return false;
  if (!/^https?:\/\//i.test(trimmed)) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function normalizeReviewQueuePayload(payload) {
  if (!isPlainObject(payload)) {
    return { generatedAt: "", count: 0, items: [] };
  }
  const rawItems = Array.isArray(payload.items) ? payload.items : [];
  const items = [];
  for (const raw of rawItems) {
    if (!isPlainObject(raw)) continue;
    const stockId = normalizeWatchlistStockId(raw.stock_id);
    if (!stockId) continue;
    const safeUrl = isSafeHttpUrl(raw.source_url) ? raw.source_url.trim() : null;
    items.push({
      estimateId: safeString(raw.estimate_id) || `${stockId}-${safeString(raw.target_year)}-${items.length}`,
      stockId,
      targetYear: valuationFinite(raw.target_year),
      eps: valuationFinite(raw.eps),
      institution: safeString(raw.institution).trim() || EM_DASH,
      sourceTitle: safeString(raw.source_title).trim() || "來源連結",
      sourceUrl: safeUrl,
      publishedAt: safeString(raw.published_at).trim() || EM_DASH,
      discoveredAt: safeString(raw.discovered_at).trim() || EM_DASH,
      notes: safeString(raw.notes).trim(),
    });
  }
  return {
    generatedAt: safeString(payload.generated_at).trim(),
    count: items.length,
    items,
  };
}
