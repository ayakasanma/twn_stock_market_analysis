import { shiftIsoDate, taipeiDate } from "../../utils/intradayBoard.js";

const DAY_MS = 86_400_000;
const CONTRIBUTION_PERIODS = { monthly: 12, quarterly: 4, annual: 1 };
const PERFORMANCE_PALETTE = ["#0071e3", "#1d9a44", "#d97706", "#9333ea", "#e0271c"];

const finiteNumber = (value, fallback = null) => {
  if (typeof value === "number") return Number.isFinite(value) ? value : fallback;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return fallback;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : fallback;
  }
  return fallback;
};

const clamp = (value, minimum, maximum) => Math.min(maximum, Math.max(minimum, value));

function parseValidIsoDate(raw) {
  const iso = String(raw || "").trim().slice(0, 10);
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const utc = Date.UTC(year, month - 1, day);
  const check = new Date(utc);
  if (
    check.getUTCFullYear() !== year
    || check.getUTCMonth() !== month - 1
    || check.getUTCDate() !== day
  ) {
    return null;
  }
  return { iso, year, month, day, utc };
}

function daysBetweenIsoDates(fromIso, toIso) {
  const from = parseValidIsoDate(fromIso);
  const to = parseValidIsoDate(toIso);
  if (!from || !to) return null;
  return Math.round((to.utc - from.utc) / DAY_MS);
}

function subtractCalendarMonths(isoDate, monthsBack) {
  const parsed = parseValidIsoDate(isoDate);
  if (!parsed) return null;
  const totalMonths = parsed.year * 12 + (parsed.month - 1) - monthsBack;
  const targetYear = Math.floor(totalMonths / 12);
  const targetMonth = (totalMonths % 12 + 12) % 12 + 1;
  const maxDay = new Date(Date.UTC(targetYear, targetMonth, 0)).getUTCDate();
  const targetDay = Math.min(parsed.day, maxDay);
  return `${String(targetYear).padStart(4, "0")}-${String(targetMonth).padStart(2, "0")}-${String(targetDay).padStart(2, "0")}`;
}

function resolveTaipeiToday(now, today) {
  const direct = parseValidIsoDate(today);
  if (direct) return direct;
  let targetDate;
  if (now === undefined) {
    targetDate = new Date();
  } else if (now instanceof Date) {
    if (Number.isNaN(now.getTime())) return null;
    targetDate = now;
  } else if (typeof now === "number" && Number.isFinite(now)) {
    targetDate = new Date(now);
    if (Number.isNaN(targetDate.getTime())) return null;
  } else {
    return null;
  }
  try {
    return parseValidIsoDate(taipeiDate(targetDate));
  } catch {
    return null;
  }
}

export function canAutoFillRetirementReturn(item = {}) {
  if (!item || typeof item !== "object") return false;
  if (typeof item.auto_fill_return === "boolean") return item.auto_fill_return;
  if (typeof item.suggestion_auto_fill === "boolean") return item.suggestion_auto_fill;
  const historyYears = finiteNumber(item.history_years ?? item.available_history_years);
  const historyDays = finiteNumber(item.history_days ?? item.available_history_days);
  return (historyYears !== null && historyYears >= 3)
    || (historyDays !== null && historyDays >= 1095);
}

export function formatLots(value, options = {}) {
  const { signed = false, emptyText = "—" } = options && typeof options === "object" ? options : {};
  const parsed = finiteNumber(value);
  if (parsed === null) return emptyText;
  const rawLots = parsed / 1_000;
  const maxDigits = Math.abs(rawLots) > 0 && Math.abs(rawLots) < 1 ? 3 : 1;
  const factor = 10 ** maxDigits;
  let rounded = Math.round(rawLots * factor) / factor;
  if (Object.is(rounded, -0) || rounded === 0) rounded = 0;
  const prefix = signed && rounded > 0 ? "+" : "";
  return `${prefix}${rounded.toLocaleString("zh-TW", { maximumFractionDigits: maxDigits })} 張`;
}

export function formatExactSharesTooltip(value, options = {}) {
  const { signed = false } = options && typeof options === "object" ? options : {};
  const parsed = finiteNumber(value);
  if (parsed === null) return "";
  const rawRounded = Math.round(parsed);
  const rounded = Object.is(rawRounded, -0) || rawRounded === 0 ? 0 : rawRounded;
  const prefix = signed && rounded > 0 ? "+" : "";
  return `${prefix}${rounded.toLocaleString("zh-TW")} 股`;
}

export const STOCK_TREND_WINDOWS = ["1d", "5d", "10d", "20d"];

const STOCK_TREND_WINDOW_META = {
  "1d": { days: 1, label: "最新 1 期", shortLabel: "1 期" },
  "5d": { days: 5, label: "近 5 期", shortLabel: "5 期" },
  "10d": { days: 10, label: "近 10 期", shortLabel: "10 期" },
  "20d": { days: 20, label: "近 20 期", shortLabel: "20 期" },
};

export function stockTrendWindowMeta(windowKey = "1d") {
  const key = STOCK_TREND_WINDOWS.includes(windowKey) ? windowKey : "1d";
  return { key, ...STOCK_TREND_WINDOW_META[key] };
}

export function resolveStockTrendWindow(lookup = {}, requestedWindow = null) {
  if (typeof requestedWindow === "string" && STOCK_TREND_WINDOWS.includes(requestedWindow)) {
    return requestedWindow;
  }
  const preferred = String(lookup?.trend?.default_window || "").trim();
  if (STOCK_TREND_WINDOWS.includes(preferred)) return preferred;
  const win5 = lookup?.trend?.windows?.["5d"];
  if (win5 && finiteNumber(win5.comparable_etf_count, 0) > 0) return "5d";
  return "1d";
}

function resolveItemWindowMetrics(item, lookup, windowKey) {
  const etfId = String(item?.etf_id || "").trim();
  const byEtf = lookup?.trend?.by_etf && typeof lookup.trend.by_etf === "object"
    ? lookup.trend.by_etf[etfId]
    : null;
  const change1d = finiteNumber(byEtf?.change_1d ?? item?.change_shares);
  const change5d = finiteNumber(byEtf?.change_5d);
  const change10d = finiteNumber(byEtf?.change_10d);
  const change20d = finiteNumber(byEtf?.change_20d);
  const changeMap = { "1d": change1d, "5d": change5d, "10d": change10d, "20d": change20d };
  const weightMap = {
    "1d": finiteNumber(byEtf?.weight_change_1d),
    "5d": finiteNumber(byEtf?.weight_change_5d),
    "10d": finiteNumber(byEtf?.weight_change_10d),
    "20d": finiteNumber(byEtf?.weight_change_20d),
  };
  const windowChange = changeMap[windowKey] ?? null;
  const rawStatus = byEtf?.[`status_${windowKey}`];
  let windowStatus = typeof rawStatus === "string" && rawStatus ? rawStatus : null;
  if (!windowStatus) {
    if (windowChange === null) windowStatus = "insufficient_history";
    else if (windowChange > 0) windowStatus = "added";
    else if (windowChange < 0) windowStatus = "reduced";
    else windowStatus = "unchanged";
  }
  const streakRaw = finiteNumber(byEtf?.streak_days, 0);
  return {
    change_1d: change1d,
    change_5d: change5d,
    change_10d: change10d,
    change_20d: change20d,
    window: windowKey,
    window_change_shares: windowChange,
    window_weight_change_pct: weightMap[windowKey] ?? null,
    window_status: windowStatus,
    streak_days: Number.isFinite(streakRaw) ? Math.trunc(streakRaw) : 0,
    buy_days_20d: Math.max(0, Math.trunc(finiteNumber(byEtf?.buy_days_20d, 0))),
    sell_days_20d: Math.max(0, Math.trunc(finiteNumber(byEtf?.sell_days_20d, 0))),
    comparable_days_20d: Math.max(0, Math.trunc(finiteNumber(byEtf?.comparable_days_20d, 0))),
    snapshots_count: Math.max(0, Math.trunc(finiteNumber(byEtf?.snapshots_count, 0))),
  };
}

export function buildStockEtfIntersection(lookups = [], options = {}) {
  const requestedWindow = options && typeof options === "object" ? options.window : "1d";
  const windowKey = STOCK_TREND_WINDOWS.includes(requestedWindow) ? requestedWindow : "1d";
  const seenStocks = new Set();
  const normalized = [];
  for (const lookup of Array.isArray(lookups) ? lookups : []) {
    const stockId = String(lookup?.stock_id || "").trim();
    if (!stockId || !Array.isArray(lookup?.items) || seenStocks.has(stockId)) continue;
    seenStocks.add(stockId);
    normalized.push({ ...lookup, stock_id: stockId });
  }
  if (!normalized.length) return [];

  const stockOrder = normalized.map((lookup) => lookup.stock_id);
  const byEtf = new Map();
  for (const [lookupIndex, lookup] of normalized.entries()) {
    const stockId = stockOrder[lookupIndex];
    const seen = new Set();
    for (const item of lookup.items) {
      const etfId = String(item?.etf_id || "").trim();
      if (!etfId || seen.has(etfId)) continue;
      seen.add(etfId);
      const metrics = resolveItemWindowMetrics(item, lookup, windowKey);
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
        window_change_shares: metrics.window_change_shares,
        window_status: metrics.window_status,
        streak_days: metrics.streak_days,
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

export function buildStockEtfFlowRows(lookup = {}, options = {}) {
  const requestedWindow = options && typeof options === "object" ? options.window : "1d";
  const windowKey = STOCK_TREND_WINDOWS.includes(requestedWindow) ? requestedWindow : "1d";
  const rows = Array.isArray(lookup?.items) ? lookup.items : [];
  return rows
    .map((item) => {
      const metrics = resolveItemWindowMetrics(item, lookup, windowKey);
      return {
        etf_id: String(item?.etf_id || "").trim(),
        etf_name: item?.etf_name || "名稱待補",
        is_active: Boolean(item?.is_active),
        as_of: item?.as_of || null,
        weight_pct: finiteNumber(item?.weight_pct),
        shares: finiteNumber(item?.shares),
        change_shares: finiteNumber(item?.change_shares),
        ...metrics,
      };
    })
    .filter((item) => item.etf_id)
    .sort((left, right) => (
      Math.abs(right.window_change_shares || 0) - Math.abs(left.window_change_shares || 0)
      || Math.abs(right.change_shares || 0) - Math.abs(left.change_shares || 0)
      || (right.shares || 0) - (left.shares || 0)
      || (right.weight_pct || 0) - (left.weight_pct || 0)
      || left.etf_id.localeCompare(right.etf_id, "zh-Hant", { numeric: true })
    ));
}

export function buildStockEtfExitRows(lookup = {}, options = {}) {
  const requestedWindow = options && typeof options === "object" ? options.window : "1d";
  const windowKey = STOCK_TREND_WINDOWS.includes(requestedWindow) ? requestedWindow : "1d";
  const winExits = lookup?.trend?.windows?.[windowKey]?.exits;
  const rows = windowKey === "1d"
    ? (Array.isArray(lookup?.recent_exits) ? lookup.recent_exits : (Array.isArray(winExits) ? winExits : []))
    : (Array.isArray(winExits) ? winExits : []);
  return rows
    .map((item) => ({
      etf_id: String(item?.etf_id || "").trim(),
      etf_name: item?.etf_name || "名稱待補",
      is_active: Boolean(item?.is_active),
      prev_date: item?.prev_date || null,
      cur_date: item?.cur_date || null,
      last_held_date: item?.last_held_date || item?.prev_date || null,
      prev_weight_pct: finiteNumber(item?.prev_weight_pct),
      prev_shares: finiteNumber(item?.prev_shares),
      change_shares: finiteNumber(item?.change_shares),
      change_weight_pct: finiteNumber(item?.change_weight_pct),
    }))
    .filter((item) => item.etf_id)
    .sort((left, right) => (
      Math.abs(right.change_shares || 0) - Math.abs(left.change_shares || 0)
      || (right.prev_weight_pct || 0) - (left.prev_weight_pct || 0)
      || left.etf_id.localeCompare(right.etf_id, "zh-Hant", { numeric: true })
    ));
}

export function getStockTrendWindowSummary(lookup = {}, windowKey = "1d", options = {}) {
  const { typeFilter = "all" } = options && typeof options === "object" ? options : {};
  const meta = stockTrendWindowMeta(windowKey);
  const rawWin = lookup?.trend?.windows?.[meta.key] || null;
  const items = Array.isArray(lookup?.items) ? lookup.items : [];
  const exits = buildStockEtfExitRows(lookup, { window: meta.key });

  if (typeFilter === "active" || typeFilter === "passive") {
    const wantActive = typeFilter === "active";
    const flowRows = buildStockEtfFlowRows(lookup, { window: meta.key })
      .filter((row) => row.is_active === wantActive);
    const filteredExits = exits.filter((row) => row.is_active === wantActive);
    const comparableFlow = flowRows.filter((row) => row.window_change_shares !== null);
    const comparableExits = filteredExits.filter((row) => row.change_shares !== null);
    const comparableCount = comparableFlow.length + comparableExits.length;
    const buyingCount = comparableFlow.filter((row) => row.window_change_shares > 0).length;
    const sellingCount = comparableFlow.filter((row) => row.window_change_shares < 0).length
      + comparableExits.filter((row) => row.change_shares < 0).length;
    const newEntryCount = comparableFlow.filter((row) => row.window_status === "new_entry").length;
    let netChange = null;
    let signal = "none";
    if (comparableCount === 0) {
      const hasAny = flowRows.length > 0 || filteredExits.length > 0;
      signal = hasAny ? "insufficient_history" : "none";
      netChange = hasAny ? null : 0;
    } else {
      const sum = comparableFlow.reduce((acc, r) => acc + r.window_change_shares, 0)
        + comparableExits.reduce((acc, r) => acc + r.change_shares, 0);
      netChange = Number.isFinite(sum) ? Math.round(sum) : null;
      if (buyingCount > 0 && netChange !== null && netChange > 0 && buyingCount >= sellingCount) {
        signal = "net_inflow";
      } else if (sellingCount > 0 && netChange !== null && netChange < 0 && sellingCount >= buyingCount) {
        signal = "net_outflow";
      } else {
        signal = "mixed";
      }
    }
    return {
      window: meta.key,
      days: meta.days,
      label: meta.label,
      shortLabel: meta.shortLabel,
      start_date: rawWin?.start_date || null,
      end_date: rawWin?.end_date || null,
      comparable_etf_count: comparableCount,
      net_change_shares: netChange,
      buying_etf_count: buyingCount,
      selling_etf_count: sellingCount,
      new_entry_count: newEntryCount,
      exited_etf_count: filteredExits.length,
      signal,
      available: comparableCount > 0,
    };
  }

  if (rawWin && typeof rawWin === "object") {
    const comparableCount = Math.max(0, Math.trunc(finiteNumber(rawWin.comparable_etf_count, 0)));
    const signal = String(rawWin.signal || (comparableCount > 0 ? "mixed" : "none"));
    const parsedNet = finiteNumber(rawWin.net_change_shares);
    return {
      window: meta.key,
      days: meta.days,
      label: meta.label,
      shortLabel: meta.shortLabel,
      start_date: rawWin.start_date || null,
      end_date: rawWin.end_date || null,
      comparable_etf_count: comparableCount,
      net_change_shares: signal === "insufficient_history" ? null : (parsedNet ?? (signal === "none" ? 0 : null)),
      buying_etf_count: Math.max(0, Math.trunc(finiteNumber(rawWin.buying_etf_count, 0))),
      selling_etf_count: Math.max(0, Math.trunc(finiteNumber(rawWin.selling_etf_count, 0))),
      new_entry_count: Math.max(0, Math.trunc(finiteNumber(rawWin.new_entry_count, 0))),
      exited_etf_count: Math.max(0, Math.trunc(finiteNumber(rawWin.exited_etf_count, exits.length))),
      signal,
      available: comparableCount > 0,
    };
  }

  // Backward-compatible fallback when static payload predates `.trend`
  if (meta.key === "1d") {
    const comparable = items.filter((it) => finiteNumber(it?.change_shares) !== null);
    const comparableExits = exits.filter((it) => finiteNumber(it?.change_shares) !== null);
    const comparableCount = comparable.length + comparableExits.length;
    const signal = String(lookup?.signal || (comparableCount > 0 ? "mixed" : (items.length || exits.length ? "insufficient_history" : "none")));
    const parsedNet = finiteNumber(lookup?.net_change_shares);
    const computedNet = comparableCount > 0
      ? Math.round(
        comparable.reduce((s, r) => s + finiteNumber(r.change_shares, 0), 0)
        + comparableExits.reduce((s, r) => s + finiteNumber(r.change_shares, 0), 0),
      )
      : (signal === "none" ? 0 : null);
    return {
      window: "1d",
      days: 1,
      label: meta.label,
      shortLabel: meta.shortLabel,
      start_date: null,
      end_date: null,
      comparable_etf_count: comparableCount,
      net_change_shares: signal === "insufficient_history" ? null : (parsedNet ?? computedNet),
      buying_etf_count: Math.max(0, Math.trunc(finiteNumber(lookup?.buying_etf_count, comparable.filter((r) => finiteNumber(r.change_shares, 0) > 0).length))),
      selling_etf_count: Math.max(0, Math.trunc(finiteNumber(lookup?.selling_etf_count, comparable.filter((r) => finiteNumber(r.change_shares, 0) < 0).length + comparableExits.filter((r) => finiteNumber(r.change_shares, 0) < 0).length))),
      new_entry_count: 0,
      exited_etf_count: Math.max(0, Math.trunc(finiteNumber(lookup?.exited_etf_count, exits.length))),
      signal,
      available: comparableCount > 0,
    };
  }

  const hasActivity = items.length > 0 || exits.length > 0;
  return {
    window: meta.key,
    days: meta.days,
    label: meta.label,
    shortLabel: meta.shortLabel,
    start_date: null,
    end_date: null,
    comparable_etf_count: 0,
    net_change_shares: hasActivity ? null : 0,
    buying_etf_count: 0,
    selling_etf_count: 0,
    new_entry_count: 0,
    exited_etf_count: 0,
    signal: hasActivity ? "insufficient_history" : "none",
    available: false,
  };
}

export function summarizeStockTrendBadge(lookup = {}, options = {}) {
  const { window: requestedWindow = null, typeFilter = "all" } = options && typeof options === "object" ? options : {};
  const winKey = resolveStockTrendWindow(lookup, requestedWindow);
  const summary = getStockTrendWindowSummary(lookup, winKey, { typeFilter });
  const prefix = summary.label;

  if (summary.signal === "net_inflow") {
    return {
      label: `${prefix}偏多加碼`,
      tone: "positive",
      window: summary.window,
    };
  }
  if (summary.signal === "net_outflow") {
    return {
      label: `${prefix}偏空減碼`,
      tone: "negative",
      window: summary.window,
    };
  }
  if (summary.signal === "insufficient_history") {
    return {
      label: `${prefix}歷史不足`,
      tone: "muted",
      window: summary.window,
    };
  }
  if (summary.signal === "none") {
    return {
      label: "無追蹤異動",
      tone: "muted",
      window: summary.window,
    };
  }
  if (summary.buying_etf_count === 0 && summary.selling_etf_count === 0) {
    return {
      label: `${prefix}持股持平`,
      tone: "neutral",
      window: summary.window,
    };
  }
  return {
    label: `${prefix}多空換手`,
    tone: "warn",
    window: summary.window,
  };
}

export function buildStockTrendSeries(lookup = {}, options = {}) {
  const { typeFilter = "all" } = options && typeof options === "object" ? options : {};
  const rawHistory = Array.isArray(lookup?.trend?.history) ? lookup.trend.history : [];
  const points = [];

  for (const row of rawHistory) {
    const dateStr = String(row?.date || "").trim();
    if (!dateStr) continue;
    let shares;
    let weightPct;
    let holderCount;
    let netChangeShares;
    if (typeFilter === "active") {
      shares = finiteNumber(row?.active_shares);
      weightPct = finiteNumber(row?.active_weight_pct);
      holderCount = Math.max(0, Math.trunc(finiteNumber(row?.active_holder_count, 0)));
      netChangeShares = finiteNumber(row?.active_net_change_shares);
    } else if (typeFilter === "passive") {
      shares = finiteNumber(row?.passive_shares);
      weightPct = finiteNumber(row?.passive_weight_pct);
      holderCount = Math.max(0, Math.trunc(finiteNumber(row?.passive_holder_count, 0)));
      netChangeShares = finiteNumber(row?.passive_net_change_shares);
    } else {
      shares = finiteNumber(row?.total_shares);
      weightPct = finiteNumber(row?.total_weight_pct);
      holderCount = Math.max(0, Math.trunc(finiteNumber(row?.holder_count, 0)));
      netChangeShares = finiteNumber(row?.net_change_shares);
    }
    points.push({
      date: dateStr,
      shortDate: dateStr.length >= 10 ? `${dateStr.slice(5, 7)}/${dateStr.slice(8, 10)}` : dateStr,
      shares,
      weightPct,
      holderCount,
      netChangeShares,
    });
  }

  const validShares = points.map((pt) => pt.shares).filter((v) => v !== null);
  const validDeltas = points.map((pt) => pt.netChangeShares).filter((v) => v !== null);
  const rawMinShares = validShares.length ? Math.min(...validShares) : 0;
  const rawMaxShares = validShares.length ? Math.max(...validShares) : 0;
  const sharesSpan = rawMaxShares - rawMinShares;
  const minShares = sharesSpan > 0 ? Math.max(0, rawMinShares - sharesSpan * 0.12) : Math.max(0, rawMinShares * 0.9);
  const maxShares = sharesSpan > 0 ? rawMaxShares + sharesSpan * 0.12 : (rawMaxShares > 0 ? rawMaxShares * 1.1 : 1000);
  const maxAbsDelta = validDeltas.length ? Math.max(...validDeltas.map((v) => Math.abs(v))) : 0;

  let buySessions = 0;
  let sellSessions = 0;
  let flatSessions = 0;
  for (const val of validDeltas) {
    if (val > 0) buySessions += 1;
    else if (val < 0) sellSessions += 1;
    else flatSessions += 1;
  }

  const firstShares = validShares.length ? validShares[0] : null;
  const lastShares = validShares.length ? validShares[validShares.length - 1] : null;
  const periodNetChange = firstShares !== null && lastShares !== null && Number.isFinite(lastShares - firstShares)
    ? Math.round(lastShares - firstShares)
    : null;

  return {
    typeFilter,
    points,
    hasEnoughPoints: points.length >= 2 && validShares.length >= 2,
    firstDate: points[0]?.date || null,
    lastDate: points[points.length - 1]?.date || null,
    minShares,
    maxShares,
    rawMinShares,
    rawMaxShares,
    maxAbsDelta,
    periodNetChange,
    buySessions,
    sellSessions,
    flatSessions,
  };
}

export function isSameEtfPair(pair = {}, selectedLeft, selectedRight) {
  if (!pair || typeof pair !== "object") return false;
  const left = String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || "").trim();
  const right = String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || "").trim();
  const selectedA = String(selectedLeft || "").trim();
  const selectedB = String(selectedRight || "").trim();
  if (!left || !right || !selectedA || !selectedB || selectedA === selectedB) return false;
  return (left === selectedA && right === selectedB) || (left === selectedB && right === selectedA);
}

export function alignSimilarityPair(pair, leftId, rightId) {
  if (!pair || typeof pair !== "object" || Array.isArray(pair)) return null;
  const pairLeft = String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || "").trim();
  const pairRight = String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || "").trim();
  const targetLeft = String(leftId || "").trim();
  const targetRight = String(rightId || "").trim();
  if (!pairLeft || !pairRight || !targetLeft || !targetRight || targetLeft === targetRight) {
    return null;
  }

  const sameOrder = pairLeft === targetLeft && pairRight === targetRight;
  const swapped = pairLeft === targetRight && pairRight === targetLeft;
  if (!sameOrder && !swapped) return null;

  const rawHoldings = Array.isArray(pair.top_common_holdings)
    ? pair.top_common_holdings.filter((row) => row && typeof row === "object" && !Array.isArray(row))
    : [];
  if (!swapped) {
    return {
      ...pair,
      left_etf_id: pairLeft,
      right_etf_id: pairRight,
      top_common_holdings: rawHoldings.map((row) => ({ ...row })),
    };
  }

  const aligned = {
    ...pair,
    left_etf_id: pairRight,
    right_etf_id: pairLeft,
    left_weight_coverage_pct: pair.right_weight_coverage_pct,
    right_weight_coverage_pct: pair.left_weight_coverage_pct,
  };
  if ("left_holding_date" in pair || "right_holding_date" in pair) {
    aligned.left_holding_date = pair.right_holding_date;
    aligned.right_holding_date = pair.left_holding_date;
  }
  if ("left_as_of" in pair || "right_as_of" in pair) {
    aligned.left_as_of = pair.right_as_of;
    aligned.right_as_of = pair.left_as_of;
  }
  if ("etf_id_a" in pair || "etf_id_b" in pair) {
    aligned.etf_id_a = pair.etf_id_b;
    aligned.etf_id_b = pair.etf_id_a;
  }
  if ("etf_a" in pair || "etf_b" in pair) {
    aligned.etf_a = pair.etf_b;
    aligned.etf_b = pair.etf_a;
  }

  aligned.top_common_holdings = rawHoldings.map((row) => {
    const next = { ...row };
    if ("left_weight_pct" in row || "right_weight_pct" in row) {
      next.left_weight_pct = row.right_weight_pct;
      next.right_weight_pct = row.left_weight_pct;
    }
    if ("left_normalized_weight_pct" in row || "right_normalized_weight_pct" in row) {
      next.left_normalized_weight_pct = row.right_normalized_weight_pct;
      next.right_normalized_weight_pct = row.left_normalized_weight_pct;
    }
    if ("raw_left_weight_pct" in row || "raw_right_weight_pct" in row) {
      next.raw_left_weight_pct = row.raw_right_weight_pct;
      next.raw_right_weight_pct = row.raw_left_weight_pct;
    }
    if ("weight_a_pct" in row || "weight_b_pct" in row) {
      next.weight_a_pct = row.weight_b_pct;
      next.weight_b_pct = row.weight_a_pct;
    }
    return next;
  });

  return aligned;
}

export function resolveNormalizedHoldingWeight(input = {}) {
  const { normalized, weight, raw, coverage } = input && typeof input === "object" ? input : {};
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

export function daysUntilExDate(exDate, now = new Date(), today) {
  const parsedEx = parseValidIsoDate(exDate);
  if (!parsedEx) return null;
  const parsedToday = resolveTaipeiToday(now, today);
  if (!parsedToday) return null;
  return Math.round((parsedEx.utc - parsedToday.utc) / DAY_MS);
}

export function dividendCountdownStatus(exDate, options = {}) {
  const { now = new Date(), today } = options && typeof options === "object" ? options : {};
  const days = daysUntilExDate(exDate, now, today);
  if (days === null) return { days: null, label: "日期待確認", tone: "is-warn" };
  if (days < 0) return { days, label: "已除息", tone: "is-muted" };
  if (days === 0) return { days: 0, label: "今日除息", tone: "is-warn" };
  return { days, label: `${days} 天後`, tone: "is-ok" };
}

export function classifyDividendStatus(item = {}) {
  const status = String(item?.dividend_data_status || "").trim();
  const events = finiteNumber(item?.distribution_events_365d);
  const trailingCash = finiteNumber(item?.trailing_cash_distribution_twd);
  const trailingYield = finiteNumber(item?.trailing_cash_distribution_yield_pct ?? item?.ttm_dividend_yield_pct);
  const hasTrailing = item?.has_trailing_distribution;

  if (status === "ready") {
    const isVerifiedZero = hasTrailing === false
      || (events !== null && events === 0)
      || (trailingCash !== null && trailingCash === 0);
    if (isVerifiedZero) {
      return {
        state: "zero",
        label: "近 12 月無現金配息",
        tone: "is-muted",
        yieldPct: trailingYield ?? 0,
        cashTwd: trailingCash ?? 0,
      };
    }
    const hasPayingEvidence = hasTrailing === true
      || (events !== null && events > 0)
      || (trailingCash !== null && trailingCash > 0)
      || (trailingYield !== null && trailingYield > 0);
    if (hasPayingEvidence) {
      return {
        state: "paying",
        label: trailingYield !== null
          ? `${trailingYield.toFixed(2)}%`
          : (trailingCash !== null ? `${trailingCash.toFixed(4)} 元` : "已配息"),
        tone: "is-ok",
        yieldPct: trailingYield,
        cashTwd: trailingCash,
      };
    }
    return {
      state: "missing",
      label: "配息資料待補",
      tone: "is-warn",
      yieldPct: null,
      cashTwd: null,
    };
  }

  if (hasTrailing === false && (trailingCash === 0 || events === 0)) {
    return {
      state: "zero",
      label: "近 12 月無現金配息",
      tone: "is-muted",
      yieldPct: trailingYield ?? 0,
      cashTwd: trailingCash ?? 0,
    };
  }

  if (trailingYield !== null && trailingYield > 0) {
    return {
      state: "paying",
      label: `${trailingYield.toFixed(2)}%`,
      tone: "is-ok",
      yieldPct: trailingYield,
      cashTwd: trailingCash,
    };
  }

  return {
    state: "missing",
    label: "配息資料待補",
    tone: "is-warn",
    yieldPct: null,
    cashTwd: null,
  };
}

export function formatDistributionFrequency(freq, item = null) {
  const map = {
    monthly: "月配",
    quarterly: "季配",
    semiannual: "半年配",
    annual: "年配",
    bimonthly_or_irregular: "雙月／不定期",
    irregular: "不定期",
  };
  const key = String(freq || "").trim();
  if (key && Object.hasOwn(map, key)) return map[key];
  if (item && classifyDividendStatus(item).state === "zero") return "無配息";
  return "—";
}

export function filterAndSortDividends(items = [], options = {}) {
  const {
    query = "",
    range = "upcoming",
    type = "all",
    frequency = "all",
    frequencyByEtf = null,
    activeByEtf = null,
    now = new Date(),
    today,
  } = options && typeof options === "object" ? options : {};
  const parsedToday = resolveTaipeiToday(now, today);
  const todayIso = parsedToday ? parsedToday.iso : null;
  if (!todayIso && range !== "all") return [];
  const recentStartIso = todayIso ? shiftIsoDate(todayIso, -90) : null;
  const yearStartIso = todayIso ? shiftIsoDate(todayIso, -365) : null;
  const normalizedQuery = String(query || "").trim().toLocaleLowerCase("zh-Hant");

  const resolveActive = (item) => {
    if (typeof item?.is_active === "boolean") return item.is_active;
    const etfId = String(item?.etf_id || "").trim();
    if (activeByEtf && typeof activeByEtf.get === "function" && activeByEtf.has(etfId)) {
      return Boolean(activeByEtf.get(etfId));
    }
    return null;
  };
  const resolveFrequency = (item) => {
    const direct = String(item?.distribution_frequency || "").trim();
    if (direct) return direct;
    const etfId = String(item?.etf_id || "").trim();
    if (frequencyByEtf && typeof frequencyByEtf.get === "function") {
      return String(frequencyByEtf.get(etfId) || "").trim();
    }
    return "";
  };

  const filtered = (Array.isArray(items) ? items : [])
    .filter((item) => !normalizedQuery || [item?.etf_id, item?.etf_name, item?.name]
      .some((value) => String(value || "").toLocaleLowerCase("zh-Hant").includes(normalizedQuery)))
    .filter((item) => {
      if (type === "all") return true;
      const isActive = resolveActive(item);
      if (isActive === null) return false;
      return type === "active" ? isActive === true : isActive === false;
    })
    .filter((item) => {
      if (frequency === "all") return true;
      const itemFreq = resolveFrequency(item);
      if (frequency === "irregular") {
        return itemFreq === "irregular" || itemFreq === "bimonthly_or_irregular";
      }
      return itemFreq === frequency;
    })
    .map((item) => ({ item, exDateIso: parseValidIsoDate(item?.ex_date)?.iso || null }))
    .filter(({ exDateIso }) => {
      if (!exDateIso) return false;
      if (range === "all") return true;
      if (range === "upcoming") return exDateIso >= todayIso;
      if (range === "year") return exDateIso >= yearStartIso && exDateIso < todayIso;
      return exDateIso >= recentStartIso && exDateIso < todayIso;
    });

  return filtered
    .sort((a, b) => (
      range === "upcoming"
        ? a.exDateIso.localeCompare(b.exDateIso)
        : b.exDateIso.localeCompare(a.exDateIso)
    ) || String(a.item?.etf_id || "").trim().localeCompare(String(b.item?.etf_id || "").trim(), "zh-Hant", { numeric: true }))
    .map(({ item }) => item);
}

export function calculateRetirementProjection(input = {}) {
  const safeInput = input && typeof input === "object" ? input : {};
  const initialCapital = Math.max(0, finiteNumber(safeInput.initialCapital, 0));
  const contributionFrequency = Object.hasOwn(CONTRIBUTION_PERIODS, safeInput.contributionFrequency)
    ? safeInput.contributionFrequency
    : "monthly";
  const periodsPerYear = CONTRIBUTION_PERIODS[contributionFrequency];
  const periodicContribution = Math.max(
    0,
    finiteNumber(safeInput.periodicContribution ?? safeInput.monthlyContribution, 0),
  );
  const years = Math.round(clamp(finiteNumber(safeInput.years, 20), 1, 60));
  const annualReturnPct = clamp(finiteNumber(safeInput.annualReturnPct, 6), -95, 100);
  const annualFeePct = clamp(finiteNumber(safeInput.annualFeePct, 0.3), 0, 10);
  const inflationPct = clamp(finiteNumber(safeInput.inflationPct, 2), -5, 20);
  const withdrawalRatePct = clamp(finiteNumber(safeInput.withdrawalRatePct, 4), 0, 20);
  const netAnnualRate = clamp((annualReturnPct - annualFeePct) / 100, -0.95, 10);
  const periodRate = Math.pow(1 + netAnnualRate, 1 / periodsPerYear) - 1;
  const totalPeriods = years * periodsPerYear;

  let balance = initialCapital;
  let contributed = initialCapital;
  const yearly = [{ year: 0, balance, contributed, gain: 0, realBalance: initialCapital }];
  for (let period = 1; period <= totalPeriods; period += 1) {
    balance = balance * (1 + periodRate) + periodicContribution;
    contributed += periodicContribution;
    if (period % periodsPerYear === 0) {
      const yr = period / periodsPerYear;
      const yrInflation = Math.pow(1 + inflationPct / 100, yr);
      yearly.push({
        year: yr,
        balance,
        contributed,
        gain: balance - contributed,
        realBalance: yrInflation > 0 ? balance / yrInflation : balance,
      });
    }
  }

  const inflationFactor = Math.pow(1 + inflationPct / 100, years);
  const realValue = inflationFactor > 0 ? balance / inflationFactor : balance;
  const annualContribution = periodicContribution * periodsPerYear;
  const monthlyWithdrawal = balance * (withdrawalRatePct / 100) / 12;
  const realMonthlyWithdrawal = realValue * (withdrawalRatePct / 100) / 12;

  return {
    initialCapital,
    monthlyContribution: contributionFrequency === "monthly" ? periodicContribution : annualContribution / 12,
    periodicContribution,
    contributionFrequency,
    periodsPerYear,
    annualContribution,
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
    monthlyWithdrawal,
    realMonthlyWithdrawal,
    yearly,
  };
}

export function calculateRetirementSensitivity(input = {}, deltaPct = 2) {
  const safeInput = input && typeof input === "object" ? input : {};
  const delta = Math.abs(finiteNumber(deltaPct, 2));
  const negDelta = delta === 0 ? 0 : -delta;
  const baseReturn = clamp(finiteNumber(safeInput.annualReturnPct, 6), -95, 100);
  const specs = [
    { key: "conservative", label: `保守 (-${delta}%)`, deltaPct: negDelta, annualReturnPct: clamp(baseReturn - delta, -95, 100) },
    { key: "base", label: "基準", deltaPct: 0, annualReturnPct: baseReturn },
    { key: "optimistic", label: `樂觀 (+${delta}%)`, deltaPct: delta, annualReturnPct: clamp(baseReturn + delta, -95, 100) },
  ];
  return specs.map((spec) => ({
    key: spec.key,
    label: spec.label,
    deltaPct: spec.deltaPct,
    ...calculateRetirementProjection({ ...safeInput, annualReturnPct: spec.annualReturnPct }),
  }));
}

export function retirementBarSegments(point = {}, maxBalance = 1) {
  const scaleMax = Math.max(1, finiteNumber(maxBalance, 1));
  const balance = Math.max(0, finiteNumber(point?.balance, 0));
  const contributed = Math.max(0, finiteNumber(point?.contributed, 0));
  const gain = finiteNumber(point?.gain, balance - contributed);
  const totalPct = balance > 0 ? clamp((balance / scaleMax) * 100, 3, 100) : 0;
  if (gain >= 0 && balance > 0) {
    const principalPct = totalPct * clamp(contributed / balance, 0, 1);
    const gainPct = Math.max(0, totalPct - principalPct);
    return { totalPct, principalPct, gainPct, isLoss: false };
  }
  return { totalPct, principalPct: totalPct, gainPct: 0, isLoss: gain < 0 };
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

export function calculateHoldingSimilarity(
  leftDiff,
  rightDiff,
  options = {},
) {
  const { minWeightCoveragePct = 60, allowDateMismatch = false } = options && typeof options === "object" ? options : {};
  const leftDate = String(leftDiff?.as_of || leftDiff?.latest_date || "").trim() || null;
  const rightDate = String(rightDiff?.as_of || rightDiff?.latest_date || "").trim() || null;
  const leftParsed = holdingRows(leftDiff);
  const rightParsed = holdingRows(rightDiff);
  const left = leftParsed.rows;
  const right = rightParsed.rows;

  const makeUnavailable = (unavailableReason) => ({
    available: false,
    unavailableReason,
    weightedOverlapPct: null,
    cosineSimilarityPct: null,
    holdingJaccardPct: null,
    commonHoldingCount: 0,
    topCommonHoldings: [],
    leftOnlyHoldings: [],
    rightOnlyHoldings: [],
    leftOnlyCount: 0,
    rightOnlyCount: 0,
    leftDate,
    rightDate,
    leftCoveragePct: leftParsed.totalWeightPct,
    rightCoveragePct: rightParsed.totalWeightPct,
    crossDateWarning: false,
  });

  if (!left.size || !right.size) {
    return makeUnavailable("missing_holdings");
  }
  if (leftParsed.totalWeightPct < minWeightCoveragePct || rightParsed.totalWeightPct < minWeightCoveragePct) {
    return makeUnavailable("low_coverage");
  }
  const dateMismatch = Boolean(leftDate && rightDate && leftDate !== rightDate);
  if (dateMismatch && !allowDateMismatch) {
    return makeUnavailable("date_mismatch");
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
    .sort((a, b) => (
      b.shared_weight_pct - a.shared_weight_pct
      || a.stock_id.localeCompare(b.stock_id, "zh-Hant", { numeric: true })
    ));

  const leftOnlyHoldings = [...left.entries()]
    .filter(([id]) => !right.has(id))
    .map(([id, row]) => ({
      stock_id: id,
      stock_name: row.stockName || id,
      weight_pct: row.normalizedWeight * 100,
      raw_weight_pct: row.weight,
    }))
    .sort((a, b) => (
      b.weight_pct - a.weight_pct
      || a.stock_id.localeCompare(b.stock_id, "zh-Hant", { numeric: true })
    ));

  const rightOnlyHoldings = [...right.entries()]
    .filter(([id]) => !left.has(id))
    .map(([id, row]) => ({
      stock_id: id,
      stock_name: row.stockName || id,
      weight_pct: row.normalizedWeight * 100,
      raw_weight_pct: row.weight,
    }))
    .sort((a, b) => (
      b.weight_pct - a.weight_pct
      || a.stock_id.localeCompare(b.stock_id, "zh-Hant", { numeric: true })
    ));

  const cosine = leftSquares > 0 && rightSquares > 0 ? dot / Math.sqrt(leftSquares * rightSquares) : null;
  return {
    available: true,
    unavailableReason: null,
    weightedOverlapPct: weightedOverlap * 100,
    cosineSimilarityPct: cosine === null ? null : cosine * 100,
    holdingJaccardPct: union.size ? (commonIds.length / union.size) * 100 : null,
    commonHoldingCount: commonIds.length,
    topCommonHoldings,
    leftOnlyHoldings,
    rightOnlyHoldings,
    leftOnlyCount: leftOnlyHoldings.length,
    rightOnlyCount: rightOnlyHoldings.length,
    leftDate,
    rightDate,
    leftCoveragePct: leftParsed.totalWeightPct,
    rightCoveragePct: rightParsed.totalWeightPct,
    crossDateWarning: dateMismatch,
  };
}

export function diagnoseSimilarityPair(
  alignedPair = null,
  diffResult = null,
  options = {},
) {
  const { minWeightCoveragePct = 60, allowDateMismatch = false } = options && typeof options === "object" ? options : {};
  const leftDate = String(
    alignedPair?.left_holding_date ?? alignedPair?.left_as_of ?? diffResult?.leftDate ?? "",
  ).trim() || null;
  const rightDate = String(
    alignedPair?.right_holding_date ?? alignedPair?.right_as_of ?? diffResult?.rightDate ?? "",
  ).trim() || null;
  const leftCoverage = finiteNumber(alignedPair?.left_weight_coverage_pct ?? diffResult?.leftCoveragePct);
  const rightCoverage = finiteNumber(alignedPair?.right_weight_coverage_pct ?? diffResult?.rightCoveragePct);
  const rawLag = leftDate && rightDate ? daysBetweenIsoDates(leftDate, rightDate) : null;
  const dateLagDays = rawLag === null ? null : Math.abs(rawLag);

  if (!alignedPair && (!diffResult || diffResult.unavailableReason === "missing_holdings")) {
    return {
      status: "missing_holdings",
      leftDate,
      rightDate,
      leftCoverage,
      rightCoverage,
      dateLagDays,
      canPreviewCrossDate: false,
    };
  }

  const pairQualityBad = Boolean(alignedPair?.quality && alignedPair.quality !== "ready");
  if (
    pairQualityBad
    || leftCoverage === null
    || rightCoverage === null
    || leftCoverage < minWeightCoveragePct
    || rightCoverage < minWeightCoveragePct
  ) {
    return {
      status: "low_coverage",
      leftDate,
      rightDate,
      leftCoverage,
      rightCoverage,
      dateLagDays,
      canPreviewCrossDate: false,
    };
  }

  if (leftDate && rightDate && leftDate !== rightDate) {
    return {
      status: allowDateMismatch ? "cross_date_preview" : "date_mismatch",
      leftDate,
      rightDate,
      leftCoverage,
      rightCoverage,
      dateLagDays,
      canPreviewCrossDate: true,
    };
  }

  return {
    status: "ready",
    leftDate,
    rightDate,
    leftCoverage,
    rightCoverage,
    dateLagDays,
    canPreviewCrossDate: false,
  };
}

export function isToolkitPairReady(pair, minWeightCoveragePct = 60) {
  if (!pair || typeof pair !== "object") return false;
  if (pair.quality && pair.quality !== "ready") return false;
  const leftCov = finiteNumber(pair.left_weight_coverage_pct);
  const rightCov = finiteNumber(pair.right_weight_coverage_pct);
  if (
    (leftCov !== null && leftCov < minWeightCoveragePct)
    || (rightCov !== null && rightCov < minWeightCoveragePct)
  ) {
    return false;
  }
  return true;
}

export function isToolkitPairSameDate(pair) {
  if (!pair || typeof pair !== "object") return false;
  const leftDate = String(pair.left_holding_date ?? pair.left_as_of ?? "").trim();
  const rightDate = String(pair.right_holding_date ?? pair.right_as_of ?? "").trim();
  return Boolean(leftDate && rightDate && leftDate === rightDate);
}

export function similarityPairRank(pair, minWeightCoveragePct = 60) {
  if (!pair || typeof pair !== "object") return 0;
  if (!isToolkitPairReady(pair, minWeightCoveragePct)) return 1;
  return isToolkitPairSameDate(pair) ? 3 : 2;
}

export function performanceValue(item, horizon = "1y", basis = "total_return") {
  const returns = item?.returns;
  const bucket = returns && typeof returns === "object" && Object.hasOwn(returns, horizon) ? returns[horizon] : null;
  if (!bucket) return null;
  const preferred = basis === "price" ? bucket.price_pct : bucket.total_return_pct;
  return finiteNumber(preferred);
}

export function buildPerformanceSeries(items = [], options = {}) {
  const { horizon = "1y", basis = "total_return" } = options && typeof options === "object" ? options : {};
  const safeBasis = basis === "price" ? "price" : "total_return";
  const safeItems = Array.isArray(items) ? items : [];
  const excluded = [];
  const extracted = [];
  const seenEtfIds = new Set();
  let colorIndex = 0;

  for (const item of safeItems) {
    const etfId = String(item?.etf_id || "").trim();
    if (!etfId || seenEtfIds.has(etfId)) continue;
    seenEtfIds.add(etfId);
    const color = PERFORMANCE_PALETTE[colorIndex % PERFORMANCE_PALETTE.length];
    colorIndex += 1;
    const rawSeries = Array.isArray(item?.weekly_series) ? item.weekly_series : [];
    const dedup = new Map();
    const validPriceDates = new Set();
    for (const point of rawSeries) {
      if (!Array.isArray(point) || point.length < 2) continue;
      const parsedDate = parseValidIsoDate(point[0]);
      if (!parsedDate) continue;
      const priceVal = finiteNumber(point[1]);
      if (priceVal !== null && priceVal > 0) validPriceDates.add(parsedDate.iso);
      const value = safeBasis === "price" ? priceVal : finiteNumber(point[2]);
      if (value === null || value <= 0) continue;
      dedup.set(parsedDate.iso, { date: parsedDate.iso, utc: parsedDate.utc, value });
    }
    const points = [...dedup.values()].sort((a, b) => a.utc - b.utc);
    if (points.length < 2) {
      excluded.push({
        etf_id: etfId,
        name: item?.name || "",
        reason: safeBasis === "total_return" && validPriceDates.size >= 2
          ? "missing_total_return"
          : "insufficient_points",
      });
      continue;
    }
    extracted.push({
      etf_id: etfId,
      name: item?.name || "",
      color,
      points,
    });
  }

  if (!extracted.length) {
    return {
      basis: safeBasis,
      horizon,
      commonStartDate: null,
      endDate: null,
      trimmedByOverlap: false,
      limitingEtfIds: [],
      allDates: [],
      minPct: -5,
      maxPct: 5,
      series: [],
      excluded,
    };
  }

  const globalEndDate = extracted
    .map((entry) => entry.points[entry.points.length - 1].date)
    .sort()
    .slice(-1)[0];

  const horizonMonths = { "1m": 1, "3m": 3, "6m": 6, "1y": 12, "3y": 36, "5y": 60 };
  let horizonFloorDate = null;
  if (horizon === "ytd") {
    horizonFloorDate = `${globalEndDate.slice(0, 4)}-01-01`;
  } else if (Object.hasOwn(horizonMonths, horizon)) {
    horizonFloorDate = subtractCalendarMonths(globalEndDate, horizonMonths[horizon]);
  }

  const targetYear = horizon === "ytd" ? Number(globalEndDate.slice(0, 4)) : null;
  const windowed = [];
  for (const entry of extracted) {
    let windowPoints = entry.points;
    if (horizon === "ytd" && horizonFloorDate) {
      let anchor = null;
      const inYear = [];
      for (const pt of entry.points) {
        if (pt.date < horizonFloorDate) {
          const ptYear = Number(pt.date.slice(0, 4));
          const lag = daysBetweenIsoDates(pt.date, horizonFloorDate);
          if (ptYear === targetYear - 1 && lag !== null && lag <= 14) {
            anchor = pt;
          }
        } else {
          inYear.push(pt);
        }
      }
      windowPoints = anchor ? [anchor, ...inYear] : inYear;
    } else if (horizonFloorDate) {
      let anchor = null;
      const inRange = [];
      for (const pt of entry.points) {
        if (pt.date <= horizonFloorDate) {
          const lag = daysBetweenIsoDates(pt.date, horizonFloorDate);
          if (lag !== null && lag <= 14) anchor = pt;
        } else {
          inRange.push(pt);
        }
      }
      windowPoints = anchor ? [anchor, ...inRange] : inRange;
    }
    if (windowPoints.length < 2) {
      excluded.push({ etf_id: entry.etf_id, name: entry.name, reason: "insufficient_horizon_points" });
      continue;
    }
    windowed.push({ ...entry, windowPoints });
  }

  if (!windowed.length) {
    return {
      basis: safeBasis,
      horizon,
      commonStartDate: null,
      endDate: globalEndDate,
      trimmedByOverlap: false,
      limitingEtfIds: [],
      allDates: [],
      minPct: -5,
      maxPct: 5,
      series: [],
      excluded,
    };
  }

  let active = [...windowed];
  let commonStartDate = null;
  let plotted = [];

  while (active.length) {
    const startDates = active.map((entry) => entry.windowPoints[0].date).sort();
    commonStartDate = startDates[startDates.length - 1];
    const overflowExcluded = [];
    const surviving = [];
    const candidatePlotted = [];
    const noOverlapExcluded = [];

    for (const entry of active) {
      const overlapped = entry.windowPoints.filter((pt) => pt.date >= commonStartDate);
      if (overlapped.length < 2) {
        noOverlapExcluded.push({ etf_id: entry.etf_id, name: entry.name, reason: "no_overlap" });
        surviving.push(entry);
        continue;
      }
      const base = overlapped[0].value;
      const rebased = overlapped.map((pt) => ({
        date: pt.date,
        utc: pt.utc,
        rawValue: pt.value,
        indexedValue: (pt.value / base) * 100,
        returnPct: ((pt.value / base) - 1) * 100,
      }));
      const hasOverflow = rebased.some((pt) => (
        !Number.isFinite(pt.indexedValue)
        || !Number.isFinite(pt.returnPct)
        || Math.abs(pt.returnPct) > 1e300
      ));
      if (hasOverflow) {
        overflowExcluded.push({ etf_id: entry.etf_id, name: entry.name, reason: "numeric_overflow" });
        continue;
      }
      surviving.push(entry);
      candidatePlotted.push({
        etf_id: entry.etf_id,
        name: entry.name,
        color: entry.color,
        startDate: rebased[0].date,
        endDate: rebased[rebased.length - 1].date,
        latestReturnPct: rebased[rebased.length - 1].returnPct,
        points: rebased,
        windowStartDate: entry.windowPoints[0].date,
      });
    }

    if (overflowExcluded.length) {
      excluded.push(...overflowExcluded);
      active = surviving;
      plotted = [];
      continue;
    }

    excluded.push(...noOverlapExcluded);
    plotted = candidatePlotted;
    break;
  }

  if (!plotted.length) {
    return {
      basis: safeBasis,
      horizon,
      commonStartDate: null,
      endDate: globalEndDate,
      trimmedByOverlap: false,
      limitingEtfIds: [],
      allDates: [],
      minPct: -5,
      maxPct: 5,
      series: [],
      excluded,
    };
  }

  const allDates = [...new Set(plotted.flatMap((entry) => entry.points.map((pt) => pt.date)))].sort();
  const endDate = allDates[allDates.length - 1] || globalEndDate;
  const allReturns = plotted.flatMap((entry) => entry.points.map((pt) => pt.returnPct));
  const rawMin = Math.min(0, ...allReturns);
  const rawMax = Math.max(0, ...allReturns);
  const span = Math.max(4, rawMax - rawMin);
  const pad = span * 0.1;
  const minPct = rawMin - pad;
  const maxPct = rawMax + pad;

  const earliestPlottedStart = plotted
    .map((entry) => entry.windowStartDate)
    .sort()[0];
  const missingYtdAnchor = Boolean(horizon === "ytd" && horizonFloorDate && commonStartDate >= horizonFloorDate);
  const isTrimmed = (plotted.length > 1 && commonStartDate > earliestPlottedStart)
    || missingYtdAnchor
    || Boolean(horizonFloorDate && commonStartDate > horizonFloorDate && daysBetweenIsoDates(horizonFloorDate, commonStartDate) > 14);
  const limitingEtfIds = isTrimmed
    ? plotted.filter((entry) => entry.windowStartDate === commonStartDate).map((entry) => entry.etf_id)
    : [];

  return {
    basis: safeBasis,
    horizon,
    commonStartDate,
    endDate,
    trimmedByOverlap: limitingEtfIds.length > 0,
    limitingEtfIds,
    allDates,
    minPct,
    maxPct,
    series: plotted.map(({ windowStartDate, ...rest }) => rest),
    excluded,
  };
}

export function divergingBarLayout(value, values = []) {
  const parsed = finiteNumber(value);
  if (parsed === null) return { direction: "none", leftPct: 50, widthPct: 0 };
  if (parsed === 0) return { direction: "zero", leftPct: 50, widthPct: 0 };
  const safeValues = Array.isArray(values) ? values : [];
  const maxAbs = Math.max(1, ...safeValues.map((candidate) => Math.abs(finiteNumber(candidate, 0))));
  const halfWidth = clamp((Math.abs(parsed) / maxAbs) * 50, 1.5, 50);
  if (parsed > 0) {
    return { direction: "positive", leftPct: 50, widthPct: halfWidth };
  }
  return { direction: "negative", leftPct: 50 - halfWidth, widthPct: halfWidth };
}

export function computeReturnVolRatio(annualizedReturnPct, volatilityPct) {
  const ret = finiteNumber(annualizedReturnPct);
  const vol = finiteNumber(volatilityPct);
  if (ret === null || vol === null || vol <= 0) return null;
  const ratio = ret / vol;
  return Number.isFinite(ratio) ? ratio : null;
}

export function computeCalmarRatio(annualizedReturnPct, maxDrawdownPct) {
  const ret = finiteNumber(annualizedReturnPct);
  const dd = finiteNumber(maxDrawdownPct);
  if (ret === null || dd === null || dd >= 0) return null;
  const ratio = ret / Math.abs(dd);
  return Number.isFinite(ratio) ? ratio : null;
}

export function resolvePerformancePreset(presetKey, performanceItems = [], recommendationItems = []) {
  const seenReady = new Set();
  const ready = [];
  for (const item of Array.isArray(performanceItems) ? performanceItems : []) {
    const etfId = String(item?.etf_id || "").trim();
    if (!etfId || item?.status !== "ready" || seenReady.has(etfId)) continue;
    seenReady.add(etfId);
    ready.push({ ...item, etf_id: etfId });
  }
  if (!ready.length) return [];

  const recById = new Map(
    (Array.isArray(recommendationItems) ? recommendationItems : [])
      .filter((item) => String(item?.etf_id || "").trim())
      .map((item) => [String(item.etf_id).trim(), item]),
  );
  const readyById = new Map(ready.map((item) => [item.etf_id, item]));
  const scoreOf = (id) => finiteNumber(recById.get(id)?.score, Number.NEGATIVE_INFINITY);
  const scaleOf = (item) => finiteNumber(item?.estimated_units_market_value_twd, Number.NEGATIVE_INFINITY);
  const themeOf = (id) => String(recById.get(id)?.theme || "");

  const pickUnique = (ids, limit) => [...new Set(ids.filter((id) => readyById.has(id)))].slice(0, limit);

  if (presetKey === "top_score") {
    return [...ready]
      .sort((a, b) => scoreOf(b.etf_id) - scoreOf(a.etf_id) || scaleOf(b) - scaleOf(a))
      .slice(0, 3)
      .map((item) => item.etf_id);
  }

  if (presetKey === "high_dividend") {
    const preferred = ["0056", "00878", "00919", "00713", "00929"];
    const themeMatches = ready
      .filter((item) => themeOf(item.etf_id).includes("高股息"))
      .sort((a, b) => scaleOf(b) - scaleOf(a))
      .map((item) => String(item.etf_id).trim());
    return pickUnique([...preferred, ...themeMatches], 4);
  }

  if (presetKey === "market_cap") {
    const preferred = ["0050", "006208", "0052", "00881"];
    const themeMatches = ready
      .filter((item) => {
        const theme = themeOf(item.etf_id);
        return theme.includes("權值") || theme.includes("市值") || theme.includes("科技") || theme.includes("半導體");
      })
      .sort((a, b) => scaleOf(b) - scaleOf(a))
      .map((item) => String(item.etf_id).trim());
    return pickUnique([...preferred, ...themeMatches], 4);
  }

  if (presetKey === "active_top") {
    return ready
      .filter((item) => Boolean(item?.is_active ?? recById.get(item.etf_id)?.is_active))
      .sort((a, b) => scoreOf(b.etf_id) - scoreOf(a.etf_id) || scaleOf(b) - scaleOf(a))
      .slice(0, 3)
      .map((item) => String(item.etf_id).trim());
  }

  return [];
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

export function formatMoney(value, options = {}) {
  const { compact = false } = options && typeof options === "object" ? options : {};
  const parsed = finiteNumber(value);
  if (parsed === null) return "—";
  if (compact && Math.abs(parsed) >= 100_000_000) return `${(parsed / 100_000_000).toFixed(1)} 億`;
  if (compact && Math.abs(parsed) >= 10_000) return `${(parsed / 10_000).toFixed(1)} 萬`;
  const rounded = Math.round(parsed);
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return normalized.toLocaleString("zh-TW");
}

export function formatMetricPercent(value, digits = 1) {
  const parsed = finiteNumber(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(digits);
  if (Number(fixed) === 0) return `${(0).toFixed(digits)}%`;
  return `${parsed > 0 ? "+" : ""}${fixed}%`;
}

export function normalizedBarWidth(value, values = []) {
  const parsed = finiteNumber(value);
  if (parsed === null) return 0;
  const safeValues = Array.isArray(values) ? values : [];
  const maximum = Math.max(1, ...safeValues.map((candidate) => Math.abs(finiteNumber(candidate, 0))));
  return Math.max(2, Math.abs(parsed) / maximum * 100);
}

