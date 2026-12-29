import { assessStrategyDecisionDate, latestIsoDate, normalizeIsoDate } from "../models/chartModel.js";

const TAIPEI_DATE = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
});
const TAIPEI_TIME = new Intl.DateTimeFormat("zh-TW", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const TAIPEI_CLOCK = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Taipei", hour: "2-digit", minute: "2-digit", second: "2-digit",
  weekday: "short", hourCycle: "h23",
});

// Empirical Taiwan equity session cumulative volume profile (minutes from 09:00 -> cumulative share of day volume).
const TW_VOLUME_CURVE = [
  [0, 0.0],
  [5, 0.06],
  [15, 0.14],
  [30, 0.22],
  [60, 0.35],
  [90, 0.45],
  [120, 0.54],
  [150, 0.62],
  [180, 0.71],
  [210, 0.79],
  [240, 0.87],
  [265, 0.94],
  [270, 1.0],
];

function finiteNum(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function taipeiClockParts(now = new Date()) {
  const parts = TAIPEI_CLOCK.formatToParts(now);
  const pick = (type) => parts.find((part) => part.type === type)?.value;
  return {
    weekday: pick("weekday"),
    hour: Number(pick("hour")),
    minute: Number(pick("minute")),
    second: Number(pick("second")),
  };
}

export function stockMarket(items, stockId) {
  const id = String(stockId || "").trim();
  if (!/^\d{4}$/.test(id) || !Array.isArray(items)) return "";
  const market = items.find((item) => String(item?.stock_id) === id)?.market;
  return market === "twse" || market === "tpex" ? market : "";
}

export function normalizeIntradayStockId(raw) {
  const value = String(raw || "").trim();
  if (value === "t00" || value === "o00") return value;
  const upper = value.toUpperCase();
  if (/^[0-9]{4,6}[A-Z]?$/.test(upper)) return upper;
  return "";
}

export function stockSymbolKey(items, stockId, fallbackMarket = "") {
  const id = normalizeIntradayStockId(stockId);
  if (!id) return "";
  if (id === "t00") return "tse_t00";
  if (id === "o00") return "otc_o00";
  let market = "";
  if (Array.isArray(items)) {
    const found = items.find((item) => String(item?.stock_id || "").trim().toUpperCase() === id)?.market;
    if (found === "twse" || found === "tpex") market = found;
  }
  if (!market && (fallbackMarket === "twse" || fallbackMarket === "tpex")) {
    market = fallbackMarket;
  }
  if (!market) return "";
  return `${market === "twse" ? "tse" : "otc"}_${id}`;
}

export function taipeiDate(now = new Date()) {
  return TAIPEI_DATE.format(now);
}

export function formatTaipeiClock(now = new Date()) {
  const { hour, minute, second } = taipeiClockParts(now);
  if (![hour, minute, second].every(Number.isFinite)) return "—";
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}:${String(second).padStart(2, "0")}`;
}

export function taipeiMarketPhase(now = new Date()) {
  const { weekday, hour, minute } = taipeiClockParts(now);
  if (weekday === "Sat" || weekday === "Sun") {
    return { code: "weekend", label: "休市（週末）", isTrading: false, shouldAutoPoll: false, pollMs: 0 };
  }
  const clock = hour * 60 + minute;
  if (clock < 8 * 60 + 30) {
    return { code: "closed", label: "盤前準備", isTrading: false, shouldAutoPoll: false, pollMs: 0 };
  }
  if (clock < 9 * 60) {
    return { code: "preopen", label: "盤前試撮", isTrading: true, shouldAutoPoll: true, pollMs: 30_000 };
  }
  if (clock < 13 * 60 + 25) {
    return { code: "open", label: "盤中交易", isTrading: true, shouldAutoPoll: true, pollMs: 30_000 };
  }
  if (clock <= 13 * 60 + 30) {
    return { code: "closing_auction", label: "尾盤撮合", isTrading: true, shouldAutoPoll: true, pollMs: 30_000 };
  }
  if (clock <= 14 * 60 + 30) {
    return { code: "after_hours", label: "盤後定價", isTrading: false, shouldAutoPoll: false, pollMs: 0 };
  }
  return { code: "closed", label: "已收盤", isTrading: false, shouldAutoPoll: false, pollMs: 0 };
}

export function shiftIsoDate(isoDate, deltaDays) {
  const raw = String(isoDate || "");
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
  if (!match) return "";
  if (typeof deltaDays === "boolean" || deltaDays === null || deltaDays === undefined) return "";
  if (typeof deltaDays === "string" && !deltaDays.trim()) return "";
  const delta = Number(deltaDays);
  if (!Number.isFinite(delta)) return "";
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const baseMs = Date.UTC(year, month - 1, day);
  if (!Number.isFinite(baseMs)) return "";
  const baseDate = new Date(baseMs);
  if (
    baseDate.getUTCFullYear() !== year
    || baseDate.getUTCMonth() + 1 !== month
    || baseDate.getUTCDate() !== day
  ) {
    return "";
  }
  const shiftedMs = baseMs + delta * 86_400_000;
  if (!Number.isFinite(shiftedMs)) return "";
  const shifted = new Date(shiftedMs);
  if (!Number.isFinite(shifted.getTime())) return "";
  return shifted.toISOString().slice(0, 10);
}

export function taipeiCalendarAgeDays(isoDate, now = new Date()) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(isoDate || ""))) return null;
  const targetMs = Date.parse(`${isoDate}T00:00:00.000Z`);
  const todayMs = Date.parse(`${taipeiDate(now)}T00:00:00.000Z`);
  if (!Number.isFinite(targetMs) || !Number.isFinite(todayMs)) return null;
  return Math.floor((todayMs - targetMs) / 86_400_000);
}

export function snapshotState(asOf, now = new Date()) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(asOf || ""))) return "unavailable";
  if (asOf !== taipeiDate(now)) return "historical";
  const { hour, minute } = taipeiClockParts(now);
  const clock = hour * 60 + minute;
  return clock >= 9 * 60 && clock <= 13 * 60 + 30 ? "session" : "today";
}

export function estimateIntradayVolume(volumeLots, now = new Date(), tradeDate = null) {
  const lots = finiteNum(volumeLots);
  if (lots === null || lots < 0) {
    return { estimatedLots: null, progressPct: null, isEstimated: false };
  }
  if (tradeDate && tradeDate !== taipeiDate(now)) {
    return { estimatedLots: Math.round(lots), progressPct: 100, isEstimated: false };
  }
  const { weekday, hour, minute } = taipeiClockParts(now);
  if (weekday === "Sat" || weekday === "Sun") {
    return { estimatedLots: Math.round(lots), progressPct: 100, isEstimated: false };
  }
  const elapsed = (hour * 60 + minute) - (9 * 60);
  if (elapsed < 1 || elapsed >= 270) {
    return { estimatedLots: Math.round(lots), progressPct: elapsed >= 270 ? 100 : 0, isEstimated: false };
  }
  let fraction = 1;
  for (let i = 1; i < TW_VOLUME_CURVE.length; i += 1) {
    const [m0, f0] = TW_VOLUME_CURVE[i - 1];
    const [m1, f1] = TW_VOLUME_CURVE[i];
    if (elapsed <= m1) {
      const ratio = (elapsed - m0) / (m1 - m0);
      fraction = f0 + ratio * (f1 - f0);
      break;
    }
  }
  const safeFraction = Math.max(fraction, 0.03);
  return {
    estimatedLots: Math.round(lots / safeFraction),
    progressPct: Math.round(fraction * 100),
    isEstimated: true,
  };
}

export function computeIntradayRangePosition(price, low, high) {
  const p = finiteNum(price);
  const lo = finiteNum(low);
  const hi = finiteNum(high);
  if (p === null || lo === null || hi === null || lo <= 0 || hi <= 0) return null;
  if (hi <= lo) return Math.abs(p - hi) < 1e-6 ? 50 : null;
  const pct = ((p - lo) / (hi - lo)) * 100;
  return Math.max(0, Math.min(100, Math.round(pct * 10) / 10));
}

export function evaluateStrategyPriceStatus(price, signal, dateContext = null) {
  const p = finiteNum(price);
  if (!signal || typeof signal !== "object") {
    return {
      state: "none",
      label: "無盤後策略資料",
      tone: "flat",
      buyRange: null,
      riskStop: null,
      targets: [],
      isHistorical: false,
      strategyDate: null,
      latestKlineDate: null,
    };
  }
  const opts = dateContext && typeof dateContext === "object"
    ? dateContext
    : (typeof dateContext === "string" ? { latestKlineDate: dateContext } : {});
  const mergedContext = {
    ...opts,
    rowAsOf: opts.rowAsOf ?? signal.as_of,
  };
  const fallbackRefKlineDate = latestIsoDate(
    opts.latestKlineDate,
    opts.marketKlineDate,
    opts.manifestKlineDate,
    opts.payloadAsOf,
    signal.as_of,
  );
  const validation = signal.strategy_validation;
  if (!validation || typeof validation !== "object") {
    return {
      state: "not_executable",
      label: "無可執行進場計畫",
      tone: "flat",
      detail: "目前僅列觀察，無觸發之可執行進場區間",
      buyRange: null,
      riskStop: null,
      targets: [],
      isHistorical: false,
      strategyDate: normalizeIsoDate(signal.as_of) || normalizeIsoDate(opts.payloadAsOf),
      latestKlineDate: fallbackRefKlineDate,
    };
  }
  const dateStatus = assessStrategyDecisionDate(validation, mergedContext);
  const dateMeta = {
    isHistorical: dateStatus.isHistorical,
    strategyDate: dateStatus.strategyDate,
    latestKlineDate: dateStatus.latestKlineDate,
  };

  if (dateStatus.isHistorical) {
    if (validation.exit_alert?.triggered === true) {
      return {
        state: "historical",
        label: "歷史訊號（曾觸發出場警戒）",
        tone: "warn",
        detail: `${dateStatus.detail}；先前盤後曾觸發出場警戒，請待完整盤後分析更新`,
        buyRange: null,
        riskStop: null,
        targets: [],
        ...dateMeta,
      };
    }
    if (validation.is_active_signal === false) {
      return {
        state: "not_executable",
        label: "策略待更新",
        tone: "flat",
        detail: `盤後策略基準日 ${dateStatus.strategyDate}（K 線已更新至 ${dateStatus.latestKlineDate}），當日未觸發可執行訊號，等待完整盤後分析更新`,
        buyRange: null,
        riskStop: null,
        targets: [],
        ...dateMeta,
      };
    }
    return {
      state: "historical",
      label: "歷史訊號",
      tone: "warn",
      detail: `${dateStatus.detail}；盤後策略尚未更新，不疊加可執行買點價位`,
      buyRange: null,
      riskStop: null,
      targets: [],
      ...dateMeta,
    };
  }

  if (!dateStatus.isConsistent) {
    return {
      state: "not_executable",
      label: dateStatus.label || "日期未對齊",
      tone: "flat",
      detail: dateStatus.detail || "盤後策略日期與最新 K 線日期未對齊，不提供可執行價位",
      buyRange: null,
      riskStop: null,
      targets: [],
      ...dateMeta,
    };
  }

  if (validation?.exit_alert?.triggered === true) {
    return {
      state: "exit_alert",
      label: "出場警戒",
      tone: "down",
      detail: validation.exit_alert.reason || "盤後策略已觸發出場警戒條件",
      buyRange: null,
      riskStop: finiteNum(signal.exit_plan?.stop ?? signal.entry_plan?.risk_stop ?? signal.suggest_stop_loss),
      targets: [],
      ...dateMeta,
    };
  }
  const decision = validation?.final_decision || validation?.decision;
  const rawRange = signal.suggest_buy_range || signal.entry_plan?.buy_range;
  const buyLow = Array.isArray(rawRange) && rawRange.length === 2 ? finiteNum(rawRange[0]) : null;
  const buyHigh = Array.isArray(rawRange) && rawRange.length === 2 ? finiteNum(rawRange[1]) : null;
  const isExecutable = Boolean(
    validation
    && validation.is_active_signal !== false
    && validation.evidence_gate?.actionable === true
    && ["buy_on_confirmation", "wait_pullback"].includes(decision)
    && buyLow !== null
    && buyHigh !== null
    && buyLow > 0
    && buyHigh >= buyLow,
  );
  if (!isExecutable) {
    return {
      state: "not_executable",
      label: "無可執行進場計畫",
      tone: "flat",
      detail: validation?.evidence_gate?.actionable === false
        ? "盤後策略未通過樣本外實證門檻，不提供可執行價位"
        : "目前僅列觀察，無觸發之可執行進場區間",
      buyRange: null,
      riskStop: null,
      targets: [],
      ...dateMeta,
    };
  }
  const riskStop = finiteNum(signal.suggest_stop_loss ?? signal.entry_plan?.risk_stop ?? signal.exit_plan?.stop);
  const targets = Array.isArray(signal.exit_plan?.targets)
    ? signal.exit_plan.targets.map(finiteNum).filter((v) => v !== null && v > 0)
    : [];
  const buyRange = [buyLow, buyHigh];

  if (p === null || p <= 0) {
    return { state: "pending_price", label: "待盤中成交價", tone: "flat", buyRange, riskStop, targets, ...dateMeta };
  }
  if (riskStop !== null && riskStop > 0 && p <= riskStop) {
    const gapPct = Math.round(((p - riskStop) / riskStop) * 10000) / 100;
    return {
      state: "below_stop",
      label: "跌破風險停損",
      tone: "down",
      gapPct,
      detail: `現價已低於停損參考 ${riskStop}`,
      buyRange,
      riskStop,
      targets,
      ...dateMeta,
    };
  }
  if (p >= buyLow && p <= buyHigh) {
    return {
      state: "in_buy_zone",
      label: "落入買點區間",
      tone: "up",
      gapPct: 0,
      detail: `位於參考區間 ${buyLow}–${buyHigh}`,
      buyRange,
      riskStop,
      targets,
      ...dateMeta,
    };
  }
  if (p < buyLow) {
    const gapPct = Math.round(((p - buyLow) / buyLow) * 10000) / 100;
    return {
      state: "below_buy_zone",
      label: "低於買點下緣",
      tone: "flat",
      gapPct,
      detail: `低於買點下緣 ${Math.abs(gapPct).toFixed(1)}%，留意支撐是否有效`,
      buyRange,
      riskStop,
      targets,
      ...dateMeta,
    };
  }
  const gapPct = Math.round(((p - buyHigh) / buyHigh) * 10000) / 100;
  if (gapPct > 3) {
    return {
      state: "chasing",
      label: "偏離買點追高",
      tone: "warn",
      gapPct,
      detail: `高於買點上緣 +${gapPct.toFixed(1)}%，注意追價風險`,
      buyRange,
      riskStop,
      targets,
      ...dateMeta,
    };
  }
  return {
    state: "near_buy_zone",
    label: "貼近買點上緣",
    tone: "flat",
    gapPct,
    detail: `略高於買點上緣 +${gapPct.toFixed(1)}%`,
    buyRange,
    riskStop,
    targets,
    ...dateMeta,
  };
}

export function formatTaipeiTime(value) {
  if (value == null || value === "") return "—";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? "—" : `${TAIPEI_TIME.format(date)} 台北`;
}

export function formatRankNumber(value, digits = 2) {
  if (value == null || value === "" || typeof value === "boolean") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return number.toLocaleString("zh-TW", { maximumFractionDigits: digits });
}

export function formatPrice(value, digits = 2) {
  const number = finiteNum(value);
  if (number === null) return "—";
  return number.toLocaleString("zh-TW", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function formatSignedNumber(value, digits = 2) {
  const number = finiteNum(value);
  if (number === null) return "—";
  const prefix = number > 0 ? "+" : "";
  return `${prefix}${number.toLocaleString("zh-TW", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

export function formatSignedPct(value, digits = 2) {
  const number = finiteNum(value);
  if (number === null) return "—";
  const prefix = number > 0 ? "+" : "";
  return `${prefix}${number.toFixed(digits)}%`;
}

export function formatLots(value) {
  const number = finiteNum(value);
  if (number === null) return "—";
  return `${Math.round(number).toLocaleString("zh-TW")} 張`;
}

export function formatBillionTwd(value, digits = 1) {
  const number = finiteNum(value);
  if (number === null) return "—";
  return `${number.toLocaleString("zh-TW", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })} 億`;
}

export function twToneClass(value) {
  const number = finiteNum(value);
  if (number === null || number === 0) return "tw-flat";
  return number > 0 ? "tw-up" : "tw-down";
}
