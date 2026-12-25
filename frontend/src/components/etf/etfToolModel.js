import { shiftIsoDate, taipeiDate } from "../../utils/intradayBoard.js";

const finiteNumber = (value, fallback = null) => {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return fallback;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const clamp = (value, minimum, maximum) => Math.min(maximum, Math.max(minimum, value));

export function canAutoFillRetirementReturn(item = {}) {
  if (typeof item.auto_fill_return === "boolean") return item.auto_fill_return;
  if (typeof item.suggestion_auto_fill === "boolean") return item.suggestion_auto_fill;
  const historyYears = finiteNumber(item.history_years ?? item.available_history_years);
  const historyDays = finiteNumber(item.history_days ?? item.available_history_days);
  return (historyYears !== null && historyYears >= 3)
    || (historyDays !== null && historyDays >= 1095);
}

export function buildStockEtfIntersection(lookups = []) {
  const normalized = (Array.isArray(lookups) ? lookups : [])
    .filter((lookup) => String(lookup?.stock_id || "").trim() && Array.isArray(lookup?.items));
  if (!normalized.length) return [];

  const stockOrder = normalized.map((lookup) => String(lookup.stock_id).trim());
  const byEtf = new Map();
  for (const [lookupIndex, lookup] of normalized.entries()) {
    const stockId = stockOrder[lookupIndex];
    const seen = new Set();
    for (const item of lookup.items) {
      const etfId = String(item?.etf_id || "").trim();
      if (!etfId || seen.has(etfId)) continue;
      seen.add(etfId);
      const current = byEtf.get(etfId) || {
        etf_id: etfId,
        etf_name: item?.etf_name || "名稱待補",
        is_active: Boolean(item?.is_active),
        holdings: [],
      };
      current.etf_name = item?.etf_name || current.etf_name;
      current.is_active = Boolean(item?.is_active ?? current.is_active);
      current.holdings.push({
        stock_id: stockId,
        as_of: item?.as_of || null,
        weight_pct: finiteNumber(item?.weight_pct),
        shares: finiteNumber(item?.shares),
        change_shares: finiteNumber(item?.change_shares),
      });
      byEtf.set(etfId, current);
    }
  }

  return [...byEtf.values()]
    .filter((row) => row.holdings.length === normalized.length)
    .map((row) => ({
      ...row,
      holdings: stockOrder.map((stockId) => row.holdings.find((item) => item.stock_id === stockId)),
      latest_as_of: row.holdings.map((item) => String(item?.as_of || "")).sort().slice(-1)[0] || null,
      combined_weight_pct: row.holdings.reduce(
        (sum, item) => sum + (finiteNumber(item?.weight_pct, 0) || 0),
        0,
      ),
    }))
    .sort((left, right) => (
      right.combined_weight_pct - left.combined_weight_pct
      || left.etf_id.localeCompare(right.etf_id, "zh-Hant", { numeric: true })
    ));
}

export function buildStockEtfFlowRows(lookup = {}) {
  const rows = Array.isArray(lookup?.items) ? lookup.items : [];
  return rows
    .map((item) => ({
      etf_id: String(item?.etf_id || "").trim(),
      etf_name: item?.etf_name || "名稱待補",
      is_active: Boolean(item?.is_active),
      as_of: item?.as_of || null,
      weight_pct: finiteNumber(item?.weight_pct),
      shares: finiteNumber(item?.shares),
      change_shares: finiteNumber(item?.change_shares),
    }))
    .filter((item) => item.etf_id)
    .sort((left, right) => (
      Math.abs(right.change_shares || 0) - Math.abs(left.change_shares || 0)
      || (right.shares || 0) - (left.shares || 0)
      || (right.weight_pct || 0) - (left.weight_pct || 0)
      || left.etf_id.localeCompare(right.etf_id, "zh-Hant", { numeric: true })
    ));
}

export function isSameEtfPair(pair = {}, selectedLeft, selectedRight) {
  const left = String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || "");
  const right = String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || "");
  const selectedA = String(selectedLeft || "");
  const selectedB = String(selectedRight || "");
  if (!left || !right || !selectedA || !selectedB || selectedA === selectedB) return false;
  return (left === selectedA && right === selectedB) || (left === selectedB && right === selectedA);
}

export function resolveNormalizedHoldingWeight({ normalized, weight, raw, coverage } = {}) {
  const directNormalized = finiteNumber(normalized);
  if (directNormalized !== null) return directNormalized;
  // Per contract, top_common_holdings.left/right_weight_pct are already normalized within each ETF.
  const alreadyNormalized = finiteNumber(weight);
  if (alreadyNormalized !== null) return alreadyNormalized;
  const rawValue = finiteNumber(raw);
  if (rawValue === null) return null;
  const coverageValue = finiteNumber(coverage);
  return coverageValue !== null && coverageValue > 0 ? rawValue / coverageValue * 100 : rawValue;
}

export function filterAndSortDividends(items = [], { query = "", range = "upcoming", now = new Date(), today } = {}) {
  const todayIso = /^\d{4}-\d{2}-\d{2}$/.test(String(today || "")) ? String(today) : taipeiDate(now);
  const recentStartIso = shiftIsoDate(todayIso, -90);
  const normalizedQuery = String(query || "").trim().toLocaleLowerCase("zh-Hant");
  const filtered = (Array.isArray(items) ? items : [])
    .filter((item) => !normalizedQuery || [item?.etf_id, item?.etf_name, item?.name]
      .some((value) => String(value || "").toLocaleLowerCase("zh-Hant").includes(normalizedQuery)))
    .filter((item) => {
      const exDate = String(item?.ex_date || "").slice(0, 10);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(exDate)) return false;
      if (range === "all") return true;
      if (range === "upcoming") return exDate >= todayIso;
      return exDate >= recentStartIso && exDate < todayIso;
    });
  return filtered.sort((a, b) => (
    range === "upcoming"
      ? String(a.ex_date).localeCompare(String(b.ex_date))
      : String(b.ex_date).localeCompare(String(a.ex_date))
  ) || String(a.etf_id || "").localeCompare(String(b.etf_id || ""), "zh-Hant", { numeric: true }));
}

export function calculateRetirementProjection(input = {}) {
  const initialCapital = Math.max(0, finiteNumber(input.initialCapital, 0));
  const monthlyContribution = Math.max(0, finiteNumber(input.monthlyContribution, 0));
  const years = Math.round(clamp(finiteNumber(input.years, 20), 1, 60));
  const annualReturnPct = clamp(finiteNumber(input.annualReturnPct, 6), -95, 100);
  const annualFeePct = clamp(finiteNumber(input.annualFeePct, 0.3), 0, 10);
  const inflationPct = clamp(finiteNumber(input.inflationPct, 2), -5, 20);
  const withdrawalRatePct = clamp(finiteNumber(input.withdrawalRatePct, 4), 0, 20);
  const netAnnualRate = clamp((annualReturnPct - annualFeePct) / 100, -0.95, 10);
  const monthlyRate = Math.pow(1 + netAnnualRate, 1 / 12) - 1;
  const months = years * 12;

  let balance = initialCapital;
  let contributed = initialCapital;
  const yearly = [{ year: 0, balance, contributed }];
  for (let month = 1; month <= months; month += 1) {
    balance = balance * (1 + monthlyRate) + monthlyContribution;
    contributed += monthlyContribution;
    if (month % 12 === 0) yearly.push({ year: month / 12, balance, contributed });
  }

  const inflationFactor = Math.pow(1 + inflationPct / 100, years);
  const realValue = inflationFactor > 0 ? balance / inflationFactor : balance;
  return {
    initialCapital,
    monthlyContribution,
    years,
    annualReturnPct,
    annualFeePct,
    inflationPct,
    withdrawalRatePct,
    netAnnualReturnPct: netAnnualRate * 100,
    totalContribution: contributed,
    projectedValue: balance,
    projectedGain: balance - contributed,
    realValue,
    monthlyWithdrawal: balance * (withdrawalRatePct / 100) / 12,
    yearly,
  };
}

function holdingRows(diff) {
  const rows = Array.isArray(diff?.items) ? diff.items : [];
  const merged = new Map();
  for (const row of rows) {
    const stockId = String(row?.stock_id ?? "").trim();
    const weight = finiteNumber(row?.cur_weight_pct ?? row?.weight_pct, 0);
    if (!stockId || weight <= 0) continue;
    const current = merged.get(stockId) || { stockId, stockName: row?.stock_name || stockId, weight: 0 };
    current.weight += weight;
    if (row?.stock_name) current.stockName = row.stock_name;
    merged.set(stockId, current);
  }
  const total = [...merged.values()].reduce((sum, row) => sum + row.weight, 0);
  if (total <= 0) return { rows: new Map(), totalWeightPct: 0 };
  return {
    rows: new Map([...merged.entries()].map(([id, row]) => [id, { ...row, normalizedWeight: row.weight / total }])),
    totalWeightPct: total,
  };
}

export function calculateHoldingSimilarity(leftDiff, rightDiff, { minWeightCoveragePct = 60 } = {}) {
  const unavailable = {
    available: false,
    weightedOverlapPct: null,
    cosineSimilarityPct: null,
    holdingJaccardPct: null,
    commonHoldingCount: 0,
    topCommonHoldings: [],
  };
  const leftDate = String(leftDiff?.as_of || leftDiff?.latest_date || "").trim();
  const rightDate = String(rightDiff?.as_of || rightDiff?.latest_date || "").trim();
  if (leftDate && rightDate && leftDate !== rightDate) {
    return unavailable;
  }

  const leftParsed = holdingRows(leftDiff);
  const rightParsed = holdingRows(rightDiff);
  const left = leftParsed.rows;
  const right = rightParsed.rows;
  if (!left.size || !right.size
      || leftParsed.totalWeightPct < minWeightCoveragePct
      || rightParsed.totalWeightPct < minWeightCoveragePct) {
    return unavailable;
  }

  const union = new Set([...left.keys(), ...right.keys()]);
  const commonIds = [...left.keys()].filter((id) => right.has(id));
  let weightedOverlap = 0;
  let dot = 0;
  let leftSquares = 0;
  let rightSquares = 0;
  for (const id of union) {
    const leftWeight = left.get(id)?.normalizedWeight || 0;
    const rightWeight = right.get(id)?.normalizedWeight || 0;
    weightedOverlap += Math.min(leftWeight, rightWeight);
    dot += leftWeight * rightWeight;
    leftSquares += leftWeight ** 2;
    rightSquares += rightWeight ** 2;
  }

  const topCommonHoldings = commonIds
    .map((id) => {
      const leftRow = left.get(id);
      const rightRow = right.get(id);
      return {
        stock_id: id,
        stock_name: leftRow.stockName || rightRow.stockName || id,
        left_weight_pct: leftRow.normalizedWeight * 100,
        right_weight_pct: rightRow.normalizedWeight * 100,
        shared_weight_pct: Math.min(leftRow.normalizedWeight, rightRow.normalizedWeight) * 100,
      };
    })
    .sort((a, b) => b.shared_weight_pct - a.shared_weight_pct);

  const cosine = leftSquares > 0 && rightSquares > 0 ? dot / Math.sqrt(leftSquares * rightSquares) : null;
  return {
    available: true,
    weightedOverlapPct: weightedOverlap * 100,
    cosineSimilarityPct: cosine === null ? null : cosine * 100,
    holdingJaccardPct: union.size ? (commonIds.length / union.size) * 100 : null,
    commonHoldingCount: commonIds.length,
    topCommonHoldings,
  };
}

export function performanceValue(item, horizon = "1y", basis = "total_return") {
  const bucket = item?.returns?.[horizon];
  if (!bucket) return null;
  const preferred = basis === "price" ? bucket.price_pct : bucket.total_return_pct;
  return finiteNumber(preferred);
}

function hasPerformanceReturn(item = {}) {
  return Object.values(item?.returns || {}).some((bucket) => (
    finiteNumber(bucket?.price_pct) !== null || finiteNumber(bucket?.total_return_pct) !== null
  ));
}

function validWeeklySeriesCount(item = {}) {
  if (!Array.isArray(item?.weekly_series)) return 0;
  return item.weekly_series.filter((point) => (
    Array.isArray(point) && point.length >= 2 && finiteNumber(point[1]) !== null
  )).length;
}

export function defaultPerformanceSelectionIds(items = [], limit = 3) {
  const maximum = Math.max(0, Math.floor(finiteNumber(limit, 3)));
  if (!Array.isArray(items) || !maximum) return [];

  const seen = new Set();
  const candidates = items.filter((item) => {
    const etfId = String(item?.etf_id || "").trim();
    if (!etfId || seen.has(etfId)) return false;
    seen.add(etfId);
    return true;
  });
  const comparable = candidates.filter((item) => (
    item?.status === "ready"
    && (hasPerformanceReturn(item) || validWeeklySeriesCount(item) >= 2)
  ));
  const comparableIds = new Set(comparable.map((item) => String(item.etf_id).trim()));
  const availableFallbacks = candidates.filter((item) => {
    if (comparableIds.has(String(item.etf_id).trim())) return false;
    const status = String(item?.status || "");
    const latestClose = finiteNumber(item?.latest_close);
    return !["stale", "unavailable"].includes(status)
      && ((latestClose !== null && latestClose > 0) || hasPerformanceReturn(item) || validWeeklySeriesCount(item) > 0);
  });

  return [...comparable, ...availableFallbacks]
    .slice(0, maximum)
    .map((item) => String(item.etf_id).trim());
}

export function formatMoney(value, { compact = false } = {}) {
  const parsed = finiteNumber(value);
  if (parsed === null) return "—";
  if (compact && Math.abs(parsed) >= 100_000_000) return `${(parsed / 100_000_000).toFixed(1)} 億`;
  if (compact && Math.abs(parsed) >= 10_000) return `${(parsed / 10_000).toFixed(1)} 萬`;
  return Math.round(parsed).toLocaleString("zh-TW");
}

export function formatMetricPercent(value, digits = 1) {
  const parsed = finiteNumber(value);
  if (parsed === null) return "—";
  return `${parsed > 0 ? "+" : ""}${parsed.toFixed(digits)}%`;
}

export function normalizedBarWidth(value, values = []) {
  const parsed = finiteNumber(value);
  if (parsed === null) return 0;
  const maximum = Math.max(1, ...values.map((candidate) => Math.abs(finiteNumber(candidate, 0))));
  return Math.max(2, Math.abs(parsed) / maximum * 100);
}
