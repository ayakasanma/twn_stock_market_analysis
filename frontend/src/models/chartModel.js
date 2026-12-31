function finite(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function normalizeChartBars(bars) {
  if (!Array.isArray(bars) || !bars.length) return { candles: [], volumes: [] };
  const valid = [];
  for (const b of bars) {
    if (!b || !b.date) continue;
    const open = finite(b.open);
    const high = finite(b.high);
    const low = finite(b.low);
    const close = finite(b.close);
    if (open === null || high === null || low === null || close === null) continue;
    if (open <= 0 || high <= 0 || low <= 0 || close <= 0) continue;
    if (high < Math.max(open, close) || low > Math.min(open, close)) continue;
    const rawVolume = finite(b.volume);
    if (rawVolume !== null && rawVolume < 0) continue;
    const volume = rawVolume ?? 0;
    valid.push({
      time: String(b.date),
      open,
      high,
      low,
      close,
      volume,
    });
  }
  valid.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  const candles = [];
  const volumes = [];
  for (const bar of valid) {
    if (candles.length && candles[candles.length - 1].time === bar.time) continue;
    candles.push({
      time: bar.time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    });
    volumes.push({
      time: bar.time,
      value: bar.volume,
      color: bar.close >= bar.open ? "rgba(224, 39, 28, 0.30)" : "rgba(29, 154, 68, 0.30)",
    });
  }
  return { candles, volumes };
}

export function mergeChartMarkers(patternMarkers = [], branchMarkers = []) {
  const combined = [
    ...(Array.isArray(patternMarkers) ? patternMarkers : []),
    ...(Array.isArray(branchMarkers) ? branchMarkers : []),
  ].filter((marker) => marker && marker.time);
  return combined.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
}

function hasValidPriceRange(range) {
  if (!Array.isArray(range) || range.length !== 2) return false;
  const low = finite(range[0]);
  const high = finite(range[1]);
  return low !== null && high !== null && low > 0 && high > 0 && low <= high;
}

function hasRawDateInput(value) {
  return value !== null && value !== undefined && String(value).trim() !== "";
}

export function normalizeIsoDate(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const match = trimmed.match(/^(\d{4})-(\d{2})-(\d{2})(?:$|[T\s])/);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const probe = new Date(Date.UTC(year, month - 1, day));
  if (
    probe.getUTCFullYear() !== year
    || probe.getUTCMonth() !== month - 1
    || probe.getUTCDate() !== day
  ) {
    return null;
  }
  return `${match[1]}-${match[2]}-${match[3]}`;
}

export function latestIsoDate(...values) {
  let latest = null;
  for (const value of values) {
    const normalized = normalizeIsoDate(value);
    if (normalized && (!latest || normalized > latest)) {
      latest = normalized;
    }
  }
  return latest;
}

export function resolveManifestKlineDate(manifest) {
  if (!manifest || typeof manifest !== "object") return null;
  return latestIsoDate(
    manifest.incremental_updates?.kline?.as_of,
    manifest.kline_patch_as_of,
    manifest.production_freshness?.target_date,
    manifest.as_of,
  );
}

export function resolveLatestKlineBarDate(bars) {
  if (!Array.isArray(bars) || !bars.length) return null;
  let latest = null;
  for (const bar of bars) {
    const d = normalizeIsoDate(bar?.date ?? bar?.time);
    if (d && (!latest || d > latest)) latest = d;
  }
  return latest;
}

function normalizeDateContext(context) {
  if (context === null || context === undefined) return {};
  if (typeof context === "string") return { latestKlineDate: context };
  if (typeof context === "object") return context;
  return { latestKlineDate: context };
}

const EXECUTABLE_STRATEGY_DECISIONS = new Set(["buy_on_confirmation", "wait_pullback"]);
const ACTIVE_CONFIRMATION_LOOKBACK_BARS = 3;

function hasExecutableEntryIntent(decision) {
  const finalDecision = decision?.final_decision || decision?.decision;
  if (EXECUTABLE_STRATEGY_DECISIONS.has(finalDecision)) return true;
  const range = decision?.entry?.range;
  return Array.isArray(range) && range.length > 0;
}

function isWithinSignalValidWindow(decision, evaluatedDate, signalDate) {
  if (!signalDate || !evaluatedDate || signalDate === evaluatedDate) return true;
  if (signalDate > evaluatedDate) return false;
  const age = finite(decision?.signal_age_bars);
  const validBars = finite(decision?.entry?.valid_bars);
  if (hasExecutableEntryIntent(decision)) {
    return age !== null && validBars !== null && age >= 0 && validBars > 0 && age <= validBars;
  }
  // Fresh non-executable decisions (wait_chip_confirmation, wait_backtest_evidence,
  // wait_integrated_confirmation, avoid_or_reduce, wait_entry_open) intentionally zero
  // entry.range=[] and entry.valid_bars=0 while keeping signal_age_bars in 0..3 on as_of.
  if (age !== null && age >= 0 && age <= ACTIVE_CONFIRMATION_LOOKBACK_BARS) {
    return true;
  }
  return age !== null && validBars !== null && age >= 0 && validBars > 0 && age <= validBars;
}

export function assessStrategyDecisionDate(decision, context = null) {
  const opts = normalizeDateContext(context);
  const rawExternalInputs = [opts.latestKlineDate, opts.marketKlineDate, opts.manifestKlineDate];
  const rawParentInputs = [opts.analysisAsOf, opts.rowAsOf, opts.payloadAsOf];

  const externalInvalid = rawExternalInputs.some((v) => hasRawDateInput(v) && !normalizeIsoDate(v));
  const parentInvalid = rawParentInputs.some((v) => hasRawDateInput(v) && !normalizeIsoDate(v));
  const externalKlineDate = latestIsoDate(...rawExternalInputs);
  const parentLatestDate = latestIsoDate(...rawParentInputs);
  const fallbackParentDate = normalizeIsoDate(opts.rowAsOf)
    || normalizeIsoDate(opts.analysisAsOf)
    || normalizeIsoDate(opts.payloadAsOf);

  if (!decision || typeof decision !== "object") {
    return {
      status: "missing_decision",
      isConsistent: false,
      isHistorical: false,
      reason: "missing_decision",
      strategyDate: fallbackParentDate,
      signalDate: null,
      latestKlineDate: externalKlineDate || parentLatestDate,
      label: "",
      detail: "",
    };
  }

  const rawDecisionAsOf = decision.as_of;
  const rawSignalDate = decision.signal_date;
  const decisionAsOf = normalizeIsoDate(rawDecisionAsOf);
  const signalDate = normalizeIsoDate(rawSignalDate);
  const decisionInvalid = (hasRawDateInput(rawDecisionAsOf) && !decisionAsOf)
    || (hasRawDateInput(rawSignalDate) && !signalDate);

  if (externalInvalid || parentInvalid || decisionInvalid) {
    return {
      status: "invalid_date",
      isConsistent: false,
      isHistorical: false,
      reason: "invalid_date",
      strategyDate: decisionAsOf || signalDate || fallbackParentDate,
      signalDate,
      latestKlineDate: externalKlineDate || parentLatestDate,
      label: "日期異常",
      detail: "策略或 K 線日期格式無效，暫不提供可執行價位",
    };
  }

  const hasDecisionOwnDate = Boolean(decisionAsOf || signalDate);
  const strategyDate = decisionAsOf || signalDate || fallbackParentDate;
  const hasDistinctNewerParent = Boolean(
    !hasDecisionOwnDate && strategyDate && parentLatestDate && parentLatestDate > strategyDate,
  );
  const referenceKlineDate = externalKlineDate
    ? latestIsoDate(externalKlineDate, (hasDecisionOwnDate || hasDistinctNewerParent) ? parentLatestDate : null)
    : ((hasDecisionOwnDate || hasDistinctNewerParent) ? parentLatestDate : null);

  if (!referenceKlineDate) {
    if (decisionAsOf && signalDate && signalDate > decisionAsOf) {
      return {
        status: "invalid_date",
        isConsistent: false,
        isHistorical: false,
        reason: "signal_after_as_of",
        strategyDate: decisionAsOf,
        signalDate,
        latestKlineDate: decisionAsOf,
        label: "日期異常",
        detail: `訊號日（${signalDate}）晚於策略基準日（${decisionAsOf}），暫不提供可執行價位`,
      };
    }
    if (decisionAsOf && signalDate && signalDate < decisionAsOf && !isWithinSignalValidWindow(decision, decisionAsOf, signalDate)) {
      return {
        status: "historical",
        isConsistent: false,
        isHistorical: true,
        reason: "signal_date_older_than_as_of",
        strategyDate: signalDate,
        signalDate,
        latestKlineDate: decisionAsOf,
        label: "歷史訊號",
        detail: `歷史訊號（訊號日 ${signalDate}，K 線已更新至 ${decisionAsOf}）`,
      };
    }
    return {
      status: "unchecked",
      isConsistent: true,
      isHistorical: false,
      reason: null,
      strategyDate,
      signalDate,
      latestKlineDate: null,
      label: "",
      detail: "",
    };
  }

  if (!strategyDate) {
    return {
      status: "missing_strategy_date",
      isConsistent: false,
      isHistorical: false,
      reason: "missing_strategy_date",
      strategyDate: null,
      signalDate: null,
      latestKlineDate: referenceKlineDate,
      label: "日期未知",
      detail: `策略缺少基準日（目前 K 線已更新至 ${referenceKlineDate}），暫不提供可執行價位`,
    };
  }

  if (strategyDate < referenceKlineDate) {
    return {
      status: "historical",
      isConsistent: false,
      isHistorical: true,
      reason: "kline_newer_than_strategy",
      strategyDate,
      signalDate,
      latestKlineDate: referenceKlineDate,
      label: "歷史訊號",
      detail: `歷史訊號（策略日 ${strategyDate}，K 線已更新至 ${referenceKlineDate}）`,
    };
  }

  if (strategyDate > referenceKlineDate) {
    return {
      status: "kline_older_than_strategy",
      isConsistent: false,
      isHistorical: false,
      reason: "kline_older_than_strategy",
      strategyDate,
      signalDate,
      latestKlineDate: referenceKlineDate,
      label: "日期未對齊",
      detail: `日期不一致（策略日 ${strategyDate}，目前 K 線僅至 ${referenceKlineDate}）`,
    };
  }

  if (signalDate && signalDate > referenceKlineDate) {
    return {
      status: "invalid_date",
      isConsistent: false,
      isHistorical: false,
      reason: "signal_after_as_of",
      strategyDate,
      signalDate,
      latestKlineDate: referenceKlineDate,
      label: "日期異常",
      detail: `訊號日（${signalDate}）晚於最新 K 線日（${referenceKlineDate}），暫不提供可執行價位`,
    };
  }

  if (signalDate && signalDate < referenceKlineDate && !isWithinSignalValidWindow(decision, strategyDate, signalDate)) {
    return {
      status: "historical",
      isConsistent: false,
      isHistorical: true,
      reason: "signal_date_older_than_kline",
      strategyDate: signalDate,
      signalDate,
      latestKlineDate: referenceKlineDate,
      label: "歷史訊號",
      detail: `歷史訊號（訊號日 ${signalDate}，K 線已更新至 ${referenceKlineDate}）`,
    };
  }

  return {
    status: "current",
    isConsistent: true,
    isHistorical: false,
    reason: null,
    strategyDate,
    signalDate,
    latestKlineDate: referenceKlineDate,
    label: "",
    detail: "",
  };
}

export function assessWatchlistRowDate(row, context = null) {
  const opts = normalizeDateContext(context);
  const mergedContext = {
    ...opts,
    rowAsOf: opts.rowAsOf ?? row?.as_of,
  };
  return assessStrategyDecisionDate(row?.strategy_validation, mergedContext);
}

export function isStrategyDecisionExecutable(decision, context = null) {
  if (!decision || decision.is_active_signal === false) return false;
  if (decision.evidence_gate?.actionable !== true) return false;
  if (decision.exit_alert?.triggered === true) return false;
  const finalDecision = decision.final_decision || decision.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(finalDecision)) return false;
  if (!hasValidPriceRange(decision.entry?.range)) return false;
  return assessStrategyDecisionDate(decision, context).isConsistent;
}

export function isWatchlistPlanExecutable(row, context = null) {
  const validation = row?.strategy_validation;
  if (!validation || validation.is_active_signal === false) return false;
  if (validation.evidence_gate?.actionable !== true) return false;
  if (validation.exit_alert?.triggered === true) return false;
  const decision = validation.final_decision || validation.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(decision)) return false;
  if (!hasValidPriceRange(row?.suggest_buy_range)) return false;
  return assessWatchlistRowDate(row, context).isConsistent;
}

export function isScreenerStale(asOf, manifest) {
  const screenDate = normalizeIsoDate(asOf);
  const manifestKlineDate = resolveManifestKlineDate(manifest);
  const isStale = Boolean(screenDate && manifestKlineDate && manifestKlineDate > screenDate);
  return {
    isStale,
    screenDate,
    manifestKlineDate,
    label: isStale ? `K 線已更新至 ${manifestKlineDate}（篩選待盤後重算）` : "",
  };
}

export function describeWatchlistBlock(row, context = null) {
  const validation = row?.strategy_validation;
  if (!validation || typeof validation !== "object") {
    return {
      code: "no_signal",
      badgeLabel: "無策略訊號",
      badgeTone: "muted",
      shortReason: "今日無策略訊號",
      detailReason: "今日沒有經回測且已觸發的策略訊號",
    };
  }
  const dateStatus = assessWatchlistRowDate(row, context);
  if (dateStatus.isHistorical) {
    const inactive = validation.is_active_signal === false;
    return {
      code: "historical",
      badgeLabel: inactive ? "歷史・待更新" : "歷史訊號",
      badgeTone: "warn",
      shortReason: inactive ? "待盤後更新（原日未觸發）" : "待盤後完整重算",
      detailReason: inactive
        ? `盤後策略基準日 ${dateStatus.strategyDate}（K 線已更新至 ${dateStatus.latestKlineDate}），當日未觸發訊號`
        : (dateStatus.detail || "歷史訊號，待完整盤後分析更新"),
    };
  }
  if (!dateStatus.isConsistent) {
    return {
      code: "date_mismatch",
      badgeLabel: dateStatus.label || "日期未對齊",
      badgeTone: "muted",
      shortReason: "日期未對齊",
      detailReason: dateStatus.detail || "策略與 K 線日期未對齊，暫不提供進場價",
    };
  }
  if (validation.exit_alert?.triggered === true) {
    return {
      code: "exit_alert",
      badgeLabel: "出場警戒",
      badgeTone: "neg",
      shortReason: "主力投信同賣",
      detailReason: "近 5 日分點主力與近 2 日投信同步轉賣，已觸發出場警戒",
    };
  }
  const effDecision = String(validation.final_decision || validation.decision || "").trim();
  const actionText = String(row?.action || "").trim();
  if (effDecision === "avoid_or_reduce" || actionText === "避開／減碼") {
    return {
      code: "avoid_or_reduce",
      badgeLabel: "避開／減碼",
      badgeTone: "neg",
      shortReason: "出貨警示",
      detailReason: "觸發出貨避開警示，暫不提供可執行進場價",
    };
  }
  if (validation.evidence_gate?.actionable !== true || effDecision === "wait_backtest_evidence") {
    return {
      code: "wait_backtest_evidence",
      badgeLabel: "門檻未過",
      badgeTone: "muted",
      shortReason: "樣本外門檻未過",
      detailReason: "樣本外淨期望／PF 門檻尚未通過或未知，不顯示進場價",
    };
  }
  if (effDecision === "wait_chip_confirmation") {
    const pass = finite(validation.chip_confirmation?.pass_count);
    const req = finite(validation.chip_confirmation?.required_count);
    const ratio = pass !== null && req !== null && req > 0 ? `（${pass}/${req}）` : "";
    return {
      code: "wait_chip_confirmation",
      badgeLabel: "待籌碼確認",
      badgeTone: "warn",
      shortReason: `待籌碼確認${ratio}`,
      detailReason: `技術訊號已觸發，但近期主力／集保籌碼尚未全數通過${ratio}`,
    };
  }
  if (effDecision === "wait_entry_open") {
    return {
      code: "wait_entry_open",
      badgeLabel: "待隔日開盤",
      badgeTone: "accent",
      shortReason: "待隔日開盤",
      detailReason: "收盤後訊號成立，隔日開盤成交價尚未知，不預先臆造掛單價",
    };
  }
  if (effDecision === "wait_integrated_confirmation" || actionText === "等待綜合條件確認") {
    const tier = String(row?.valuation_tier || "").trim();
    const score = finite(row?.setup_score);
    const expensive = tier === "昂貴" || tier === "瘋狂";
    const lowScore = score !== null && score < 62;
    const parts = [];
    if (expensive) parts.push(`估值為${tier}`);
    if (lowScore) parts.push(`建倉評分 ${score.toFixed(1)} 低於 62`);
    return {
      code: "wait_integrated_confirmation",
      badgeLabel: "待綜合確認",
      badgeTone: "warn",
      shortReason: expensive ? "估值偏貴" : lowScore ? "建倉分偏低" : "待綜合確認",
      detailReason: parts.length
        ? `技術訊號已觸發，但${parts.join("且")}，暫不提供進場價`
        : "等待價格、估值與籌碼綜合條件改善",
    };
  }
  if (validation.is_active_signal === false || effDecision === "wait_for_signal") {
    return {
      code: "wait_for_signal",
      badgeLabel: "今日未觸發",
      badgeTone: "muted",
      shortReason: "今日未觸發",
      detailReason: "所選策略今日尚未觸發進場條件",
    };
  }
  return {
    code: "pending",
    badgeLabel: "觀察中",
    badgeTone: "muted",
    shortReason: "條件尚未成立",
    detailReason: "訊號或確認條件尚未成立",
  };
}

export function selectAnalysisPatternsForTimeframe(payloadPatterns, tf) {
  if (String(tf || "D").toUpperCase() !== "D") return [];
  const items = Array.isArray(payloadPatterns?.patterns) ? payloadPatterns.patterns : [];
  const patternTf = String(payloadPatterns?.tf || "D").toUpperCase();
  return patternTf === "D" ? items : [];
}

const TRENDLINE_CONFIG_BY_TF = {
  D: {
    lookback: 180,
    minBars: 20,
    majorWin: 5,
    minorWin: 3,
    minAnchorSpan: 10,
    minActiveSpan: 15,
    minTouchGap: 5,
    maxBreakAge: 10,
    maxSlopePctPerBar: 0.035,
    maxDistancePct: 0.25,
    farThresholdPct: 15,
    volLookback: 20,
    minWaveExcursionPct: 0.03,
    minAnchorMovePct: 0.015,
  },
  W: {
    lookback: 120,
    minBars: 14,
    majorWin: 4,
    minorWin: 2,
    minAnchorSpan: 6,
    minActiveSpan: 10,
    minTouchGap: 3,
    maxBreakAge: 6,
    maxSlopePctPerBar: 0.07,
    maxDistancePct: 0.35,
    farThresholdPct: 22,
    volLookback: 12,
    minWaveExcursionPct: 0.04,
    minAnchorMovePct: 0.02,
  },
  M: {
    lookback: 96,
    minBars: 12,
    majorWin: 3,
    minorWin: 2,
    minAnchorSpan: 5,
    minActiveSpan: 8,
    minTouchGap: 2,
    maxBreakAge: 4,
    maxSlopePctPerBar: 0.14,
    maxDistancePct: 0.45,
    farThresholdPct: 28,
    volLookback: 6,
    minWaveExcursionPct: 0.05,
    minAnchorMovePct: 0.025,
  },
};

function clampNumber(value, low, high) {
  return Math.max(low, Math.min(high, value));
}

function medianPositive(values) {
  const xs = values.filter((v) => Number.isFinite(v) && v > 0).sort((a, b) => a - b);
  if (!xs.length) return 0;
  const mid = Math.floor(xs.length / 2);
  return xs.length % 2 ? xs[mid] : (xs[mid - 1] + xs[mid]) / 2;
}

function roundPrice2(value) {
  return Math.round(value * 100) / 100;
}

function computeSimpleMA(candles, period) {
  if (!Array.isArray(candles) || candles.length < period || period <= 0) return null;
  let sum = 0;
  for (let i = candles.length - period; i < candles.length; i++) {
    const c = candles[i]?.close;
    if (!Number.isFinite(c) || c <= 0) return null;
    sum += c;
  }
  return sum / period;
}

function computeVolumeRatioAt(fullVolumes, fullIdx, lookback) {
  if (!Array.isArray(fullVolumes) || fullIdx < 1 || fullIdx >= fullVolumes.length) return null;
  const cur = Number(fullVolumes[fullIdx]?.value);
  if (!Number.isFinite(cur) || cur <= 0) return null;
  const start = Math.max(0, fullIdx - lookback);
  let sum = 0;
  let count = 0;
  for (let i = start; i < fullIdx; i++) {
    const v = Number(fullVolumes[i]?.value);
    if (Number.isFinite(v) && v > 0) {
      sum += v;
      count += 1;
    }
  }
  const minPriorBars = Math.min(5, Math.max(3, Math.floor(lookback * 0.5)));
  if (count < minPriorBars || sum <= 0) return null;
  return Number((cur / (sum / count)).toFixed(2));
}

function formatVolRatioTag(ratio) {
  if (!Number.isFinite(ratio) || ratio <= 0) return "";
  return `${ratio.toFixed(1)}x`;
}

function detectLineConfluences(yNow, tfKey, tols, indicators) {
  if (!Number.isFinite(yNow) || yNow <= 0 || !indicators) return [];
  const confTolPct = clampNumber(tols.touchTolPct * 1.35, 0.015, 0.025);
  const found = [];

  const maybeAdd = (key, label, price) => {
    const lv = Number(price);
    if (!Number.isFinite(lv) || lv <= 0) return;
    const diffRatio = (lv - yNow) / yNow;
    if (Math.abs(diffRatio) <= confTolPct) {
      found.push({
        key,
        label,
        price: roundPrice2(lv),
        diffPct: Number((diffRatio * 100).toFixed(2)),
      });
    }
  };

  if (indicators.ma20 != null) {
    maybeAdd("ma20", tfKey === "D" ? "月線(MA20)" : "MA20", indicators.ma20);
  }
  if (tfKey === "D" && indicators.ma60 != null) {
    maybeAdd("ma60", "季線(MA60)", indicators.ma60);
  }

  const pickNearestLevel = (levels) => {
    if (!Array.isArray(levels)) return null;
    let bestLv = null;
    let bestErr = Infinity;
    for (const raw of levels) {
      const lv = Number(raw);
      if (!Number.isFinite(lv) || lv <= 0) continue;
      const err = Math.abs(lv - yNow) / yNow;
      if (err <= confTolPct && err < bestErr) {
        bestErr = err;
        bestLv = lv;
      }
    }
    return bestLv;
  };

  const nearSupport = pickNearestLevel(indicators.srSupports);
  if (nearSupport != null) maybeAdd("sr_support", "水平支撐", nearSupport);
  const nearResistance = pickNearestLevel(indicators.srResistances);
  if (nearResistance != null) maybeAdd("sr_resistance", "水平壓力", nearResistance);

  found.sort((a, b) => Math.abs(a.diffPct) - Math.abs(b.diffPct));
  return found.slice(0, 2);
}

function findSwingPivots(fullCandles, offsetInFull, side, win) {
  const fullLen = fullCandles.length;
  const winLen = fullLen - offsetInFull;
  const out = [];
  if (fullLen < win * 2 + 1 || winLen <= win) return out;
  const startFull = Math.max(win, offsetInFull);
  const endFull = fullLen - win;
  for (let fi = startFull; fi < endFull; fi++) {
    const val = side === "high" ? fullCandles[fi].high : fullCandles[fi].low;
    let isPivot = true;
    for (let k = 1; k <= win; k++) {
      const left = side === "high" ? fullCandles[fi - k].high : fullCandles[fi - k].low;
      const right = side === "high" ? fullCandles[fi + k].high : fullCandles[fi + k].low;
      if (side === "high") {
        // Ties pick the rightmost bar of a flat extremum, preventing duplicate adjacent pivots.
        if (left > val || right >= val) {
          isPivot = false;
          break;
        }
      } else if (left < val || right <= val) {
        isPivot = false;
        break;
      }
    }
    if (isPivot) out.push(fi - offsetInFull);
  }
  return out;
}

function collectCandidatePivots(fullCandles, winBars, offsetInFull, side, cfg) {
  const n = winBars.length;
  const majorSet = new Set(findSwingPivots(fullCandles, offsetInFull, side, cfg.majorWin));
  const minorArr = findSwingPivots(fullCandles, offsetInFull, side, cfg.minorWin);
  const merged = new Map();

  for (const idx of majorSet) {
    merged.set(idx, {
      idx,
      price: side === "high" ? winBars[idx].high : winBars[idx].low,
      isMajor: true,
    });
  }
  for (const idx of minorArr) {
    if (!merged.has(idx)) {
      merged.set(idx, {
        idx,
        price: side === "high" ? winBars[idx].high : winBars[idx].low,
        isMajor: false,
      });
    }
  }

  // Only when there is genuinely no earlier history (offsetInFull === 0, e.g. IPO/short series),
  // allow the series' initial extremum if right-side bars confirm it.
  if (offsetInFull === 0) {
    const searchEnd = Math.min(cfg.majorWin, Math.max(0, n - cfg.minAnchorSpan));
    if (searchEnd > 0) {
      let extIdx = 0;
      let extVal = side === "high" ? winBars[0].high : winBars[0].low;
      for (let i = 1; i < searchEnd; i++) {
        const v = side === "high" ? winBars[i].high : winBars[i].low;
        if ((side === "high" && v > extVal) || (side === "low" && v < extVal)) {
          extVal = v;
          extIdx = i;
        }
      }
      let rightConfirmed = true;
      for (let k = 1; k <= Math.min(cfg.minorWin, n - 1 - extIdx); k++) {
        const rv = side === "high" ? winBars[extIdx + k].high : winBars[extIdx + k].low;
        if ((side === "high" && rv > extVal) || (side === "low" && rv < extVal)) {
          rightConfirmed = false;
          break;
        }
      }
      if (rightConfirmed && !merged.has(extIdx)) {
        merged.set(extIdx, { idx: extIdx, price: extVal, isMajor: true });
      }
    }
  }

  const all = Array.from(merged.values()).sort((a, b) => a.idx - b.idx);
  if (all.length <= 28) return all;

  // Keep all major pivots plus the most recent minor pivots so candidate evaluation stays fast.
  const majors = all.filter((p) => p.isMajor);
  const minors = all.filter((p) => !p.isMajor);
  const keepMinors = minors.slice(-Math.max(8, 28 - majors.length));
  return [...majors, ...keepMinors].sort((a, b) => a.idx - b.idx);
}

function evaluateTrendlineCandidate(
  fullVolumes,
  winBars,
  pivotA,
  pivotB,
  direction,
  cfg,
  tols,
  offsetInFull,
) {
  const n = winBars.length;
  const a = pivotA.idx;
  const b = pivotB.idx;
  const dx = b - a;
  if (dx < cfg.minAnchorSpan) return null;

  const isUp = direction === "uptrend";
  const pa = pivotA.price;
  const pb = pivotB.price;
  if (pa <= 0 || pb <= 0) return null;

  // Standard TA direction law:
  // Uptrend support MUST connect rising swing lows; downtrend resistance MUST connect falling swing highs.
  if (isUp) {
    if (pb <= pa || (pb - pa) / pa < cfg.minAnchorMovePct) return null;
  } else if (pb >= pa || (pa - pb) / pa < cfg.minAnchorMovePct) {
    return null;
  }

  const slope = (pb - pa) / dx;
  const slopePctPerBar = Math.abs(slope) / Math.min(pa, pb);
  if (!Number.isFinite(slopePctPerBar) || slopePctPerBar > cfg.maxSlopePctPerBar) return null;

  const lastIdx = n - 1;
  const yNow = pa + slope * (lastIdx - a);
  const latestClose = winBars[lastIdx].close;
  if (!Number.isFinite(yNow) || yNow <= 0) return null;
  // Symmetric distance check prevents deep linear-scale drift (e.g. +108% above a multi-year base line).
  const symmetricDistRatio = Math.abs(latestClose - yNow) / Math.min(latestClose, yNow);
  if (symmetricDistRatio > cfg.maxDistancePct) return null;

  const { touchTolPct, bodyTolPct, breakCloseTolPct } = tols;
  const maxWickPierceFactor = 2.2;

  // 1) Validate segment strictly between anchor A and anchor B:
  //    A standard trendline MUST NOT slice through closing prices / candle bodies between anchors,
  //    and price must make a meaningful wave excursion away from the line between anchors.
  let maxExcursion = 0;
  let bodyEdgeViolations = 0;
  let wickPierces = 0;
  for (let i = a + 1; i < b; i++) {
    const bar = winBars[i];
    const y = pa + slope * (i - a);
    if (y <= 0) return null;
    if (isUp) {
      if (bar.close < y * (1 - bodyTolPct)) return null;
      const bodyLow = Math.min(bar.open, bar.close);
      if (bodyLow < y * (1 - bodyTolPct * 1.4)) {
        bodyEdgeViolations += 1;
        if (bodyEdgeViolations > 1) return null;
      }
      if (bar.low < y * (1 - bodyTolPct)) {
        if (bar.low < y * (1 - touchTolPct * maxWickPierceFactor)) return null;
        wickPierces += 1;
        if (wickPierces > 2) return null;
      }
      const exc = (bar.high - y) / y;
      if (exc > maxExcursion) maxExcursion = exc;
    } else {
      if (bar.close > y * (1 + bodyTolPct)) return null;
      const bodyHigh = Math.max(bar.open, bar.close);
      if (bodyHigh > y * (1 + bodyTolPct * 1.4)) {
        bodyEdgeViolations += 1;
        if (bodyEdgeViolations > 1) return null;
      }
      if (bar.high > y * (1 + bodyTolPct)) {
        if (bar.high > y * (1 + touchTolPct * maxWickPierceFactor)) return null;
        wickPierces += 1;
        if (wickPierces > 2) return null;
      }
      const exc = (y - bar.low) / y;
      if (exc > maxExcursion) maxExcursion = exc;
    }
  }
  if (maxExcursion < cfg.minWaveExcursionPct) return null;

  // 2) Scan forward projection from b + 1 to latest bar:
  //    Distinguish intact/testing lines from recently broken lines, and reject stale/whipsawed lines.
  let breakIdx = -1;
  let consecutiveCloseViolations = 0;
  let falseBreakCount = 0;
  for (let i = b + 1; i <= lastIdx; i++) {
    const bar = winBars[i];
    const y = pa + slope * (i - a);
    if (y <= 0) return null;
    const isCloseViolation = isUp
      ? bar.close < y * (1 - bodyTolPct)
      : bar.close > y * (1 + bodyTolPct);
    const isDecisiveBreak = isUp
      ? bar.close < y * (1 - breakCloseTolPct)
      : bar.close > y * (1 + breakCloseTolPct);

    if (isCloseViolation) {
      consecutiveCloseViolations += 1;
      if (consecutiveCloseViolations >= 2 || isDecisiveBreak) {
        breakIdx = i;
        break;
      }
    } else {
      if (consecutiveCloseViolations === 1) {
        falseBreakCount += 1;
        if (falseBreakCount > 1) return null;
        consecutiveCloseViolations = 0;
      }
      const wickPierce = isUp
        ? bar.low < y * (1 - bodyTolPct)
        : bar.high > y * (1 + bodyTolPct);
      if (wickPierce) {
        const deepPierce = isUp
          ? bar.low < y * (1 - touchTolPct * maxWickPierceFactor)
          : bar.high > y * (1 + touchTolPct * maxWickPierceFactor);
        if (deepPierce) return null;
        wickPierces += 1;
        if (wickPierces > 3) return null;
      }
    }
  }

  let status = "intact";
  let breakAgeBars = null;
  let breakDate = null;
  const validEnd = breakIdx === -1 ? lastIdx : breakIdx - 1;
  if (validEnd - a < cfg.minActiveSpan) return null;

  if (breakIdx !== -1) {
    breakAgeBars = lastIdx - breakIdx;
    if (breakAgeBars > cfg.maxBreakAge) return null;
    // Confirm the latest close remains on the broken side (reject failed breakouts / whipsaws).
    if (isUp && latestClose > yNow * (1 + bodyTolPct)) return null;
    if (!isUp && latestClose < yNow * (1 - bodyTolPct)) return null;
    status = isUp ? "broken_down" : "broken_up";
    breakDate = winBars[breakIdx].time;
  } else {
    const latestBar = winBars[lastIdx];
    const maxTestCloseGap = Math.max(0.04, touchTolPct * 3.5);
    const isTesting = isUp
      ? ((latestBar.low <= yNow * (1 + touchTolPct * 1.4) && latestClose <= yNow * (1 + maxTestCloseGap))
        || latestClose <= yNow * (1 + touchTolPct * 1.8))
      : ((latestBar.high >= yNow * (1 - touchTolPct * 1.4) && latestClose >= yNow * (1 - maxTestCloseGap))
        || latestClose >= yNow * (1 - touchTolPct * 1.8));
    status = isTesting ? "testing" : "intact";
  }

  // 3) Count independent touches along [a .. validEnd], deduplicated by minTouchGap.
  const rawTouchCandidates = [];
  for (let i = a + 1; i <= validEnd; i++) {
    if (i === b) continue;
    const bar = winBars[i];
    const y = pa + slope * (i - a);
    if (y <= 0) continue;
    if (isUp) {
      const distRatio = (bar.low - y) / y;
      if (bar.low <= y * (1 + touchTolPct) && bar.low >= y * (1 - touchTolPct * 1.5) && bar.close >= y * (1 - bodyTolPct)) {
        rawTouchCandidates.push({ idx: i, err: Math.abs(distRatio) });
      }
    } else {
      const distRatio = (y - bar.high) / y;
      if (bar.high >= y * (1 - touchTolPct) && bar.high <= y * (1 + touchTolPct * 1.5) && bar.close <= y * (1 + bodyTolPct)) {
        rawTouchCandidates.push({ idx: i, err: Math.abs(distRatio) });
      }
    }
  }
  // Greedily accept the tightest touches that respect minTouchGap from anchors and each other.
  rawTouchCandidates.sort((x, y) => x.err - y.err || x.idx - y.idx);
  const touchIndices = [a, b];
  for (const cand of rawTouchCandidates) {
    if (touchIndices.every((existing) => Math.abs(existing - cand.idx) >= cfg.minTouchGap)) {
      touchIndices.push(cand.idx);
    }
  }
  touchIndices.sort((x, y) => x - y);
  const touches = touchIndices.length;
  const confirmed = touches >= 3;
  const lastTouchIdx = touchIndices[touchIndices.length - 1];

  // Reject stale lines that haven't been touched in the recent half of the active window.
  const maxStaleGap = Math.max(
    cfg.minActiveSpan,
    Math.floor(n * (confirmed ? 0.65 : 0.55)),
  );
  if (lastIdx - lastTouchIdx > maxStaleGap) return null;

  // For a recently broken line, require either 3+ touches or meaningful duration before break.
  if (breakIdx !== -1 && !confirmed && breakIdx - b < Math.max(3, Math.floor(cfg.minAnchorSpan * 0.4))) {
    return null;
  }

  // 4) Trader Vic (Sperandeo) structural check & anti-crash retracement law:
  //    Did price establish a new extreme (higher high / lower low) after anchor B?
  let extBetweenAB = isUp ? winBars[a].high : winBars[a].low;
  for (let i = a + 1; i <= b; i++) {
    const v = isUp ? winBars[i].high : winBars[i].low;
    if ((isUp && v > extBetweenAB) || (!isUp && v < extBetweenAB)) {
      extBetweenAB = v;
    }
  }
  let extAfterB = isUp ? -Infinity : Infinity;
  for (let i = b + 1; i <= validEnd; i++) {
    const v = isUp ? winBars[i].high : winBars[i].low;
    if ((isUp && v > extAfterB) || (!isUp && v < extAfterB)) {
      extAfterB = v;
    }
  }
  const traderVicConfirmed = isUp
    ? extAfterB >= extBetweenAB * (1 - touchTolPct)
    : extAfterB <= extBetweenAB * (1 + touchTolPct);

  // Without new-extreme confirmation after anchor B, forbid connecting pre-peak to post-crash
  // lows/highs (> 78.6% retracement of the A -> peak/trough move) or stale 2-touch non-progressing lines.
  if (!traderVicConfirmed) {
    const waveSpan = isUp ? (extBetweenAB - pa) : (pa - extBetweenAB);
    const retraceSpan = isUp ? (extBetweenAB - pb) : (pb - extBetweenAB);
    const retraceRatio = waveSpan > 1e-9 ? retraceSpan / waveSpan : 1;
    if (retraceRatio > 0.786) return null;
    if (!confirmed && (validEnd - b) > Math.max(cfg.minAnchorSpan * 3, Math.floor(n * 0.25))) {
      return null;
    }
  }

  // 5) Volume confirmation at breakout/breakdown or latest testing bar.
  //    On W/M charts, the latest bar may be an incomplete partial week/month, so never emit
  //    false "low volume" warnings on lastIdx when tf !== "D" (still allow genuine >=1.35x surge).
  const isPartialLatestTf = cfg.volLookback < 20;
  const breakVolumeRatio = breakIdx !== -1
    ? computeVolumeRatioAt(fullVolumes, offsetInFull + breakIdx, cfg.volLookback)
    : null;
  const latestVolumeRatio = computeVolumeRatioAt(fullVolumes, offsetInFull + lastIdx, cfg.volLookback);
  let volumeConfirmed = null;
  let volumeTag = null;
  let eventVolumeRatio = null;
  if (breakIdx !== -1) {
    const suppressLowVol = isPartialLatestTf && breakIdx === lastIdx;
    if (breakVolumeRatio != null) {
      if (breakVolumeRatio >= 1.35) {
        volumeConfirmed = true;
        volumeTag = "帶量";
        eventVolumeRatio = breakVolumeRatio;
      } else if (!suppressLowVol && breakVolumeRatio <= 0.85) {
        volumeConfirmed = false;
        volumeTag = "縮量";
        eventVolumeRatio = breakVolumeRatio;
      } else if (!suppressLowVol) {
        volumeTag = "平量";
        eventVolumeRatio = breakVolumeRatio;
      }
    }
  } else if (status === "testing") {
    if (latestVolumeRatio != null) {
      if (!isPartialLatestTf && latestVolumeRatio <= 0.8) {
        volumeConfirmed = true;
        volumeTag = "縮量";
        eventVolumeRatio = latestVolumeRatio;
      } else if (latestVolumeRatio >= 1.35) {
        volumeConfirmed = false;
        volumeTag = "放量";
        eventVolumeRatio = latestVolumeRatio;
      } else if (!isPartialLatestTf) {
        volumeTag = "平量";
        eventVolumeRatio = latestVolumeRatio;
      }
    }
  }

  // 6) Objective composite score (prefers 3+ touches, active/testing, proximity, volume, clean structure).
  let score = 0;
  score += Math.min(touches, 5) * 36;
  if (status === "testing") score += 26;
  else if (status === "intact") score += 18;
  else score += Math.max(0, 8 - (breakAgeBars || 0));

  if (breakIdx !== -1 && volumeConfirmed === true) score += 6;
  else if (breakIdx !== -1 && volumeConfirmed === false) score -= 4;

  score += (lastTouchIdx / Math.max(lastIdx, 1)) * 20;
  if (pivotA.isMajor) score += 8;
  if (pivotB.isMajor) score += 6;
  if (traderVicConfirmed) score += 14;

  score += Math.min(18, ((validEnd - a) / cfg.lookback) * 24);
  const distPctRatio = Math.abs(latestClose - yNow) / Math.max(yNow, 1e-9);
  score += Math.max(0, 1 - distPctRatio / 0.18) * 22;
  if (distPctRatio * 100 > cfg.farThresholdPct) {
    score -= ((distPctRatio * 100 - cfg.farThresholdPct) / 10) * 8;
  }
  score -= falseBreakCount * 8;
  score -= wickPierces * 2.5;
  if (slopePctPerBar > cfg.maxSlopePctPerBar * 0.65) {
    score -= ((slopePctPerBar / cfg.maxSlopePctPerBar) - 0.65) * 20;
  }

  const distancePct = ((latestClose - yNow) / yNow) * 100;
  const absDistPct = Math.abs(distancePct);
  let actionability = "medium";
  let proximityTag = "";
  if (status === "testing" || status === "broken_up" || status === "broken_down" || absDistPct <= 6) {
    actionability = "high";
  } else if (absDistPct > cfg.farThresholdPct) {
    actionability = "far";
    proximityTag = "遠距參考";
  }

  const points = [];
  for (let i = a; i <= lastIdx; i++) {
    const y = pa + slope * (i - a);
    if (Number.isFinite(y) && y > 0) {
      points.push({ time: winBars[i].time, value: Number(y.toFixed(4)) });
    }
  }
  if (points.length < 2) return null;

  const volSuffix = eventVolumeRatio != null ? ` (${formatVolRatioTag(eventVolumeRatio)})` : "";
  let statusLabel = "";
  if (status === "testing") {
    if (volumeTag === "縮量") statusLabel = `縮量測試${volSuffix}`;
    else if (volumeTag === "放量") statusLabel = `放量測試${volSuffix}`;
    else statusLabel = "貼近測試";
  } else if (status === "intact") {
    statusLabel = isUp ? "有效守穩" : "有效承壓";
  } else if (status === "broken_up") {
    const prefix = breakAgeBars === 0 ? "當日" : `近 ${breakAgeBars} 根`;
    const volPrefix = volumeTag === "帶量" || volumeTag === "縮量" ? volumeTag : "";
    statusLabel = `${prefix}${volPrefix}突破${volSuffix}`;
  } else {
    const prefix = breakAgeBars === 0 ? "當日" : `近 ${breakAgeBars} 根`;
    const volPrefix = volumeTag === "帶量" || volumeTag === "縮量" ? volumeTag : "";
    statusLabel = `${prefix}${volPrefix}跌破${volSuffix}`;
  }

  return {
    type: direction,
    label: isUp ? "上升趨勢線（支撐）" : "下降趨勢線（壓力）",
    shortLabel: isUp ? "上升支撐線" : "下降壓力線",
    startIndex: offsetInFull + a,
    endIndex: offsetInFull + lastIdx,
    anchorA: { index: offsetInFull + a, date: winBars[a].time, price: roundPrice2(pa) },
    anchorB: { index: offsetInFull + b, date: winBars[b].time, price: roundPrice2(pb) },
    touchDates: touchIndices.map((idx) => winBars[idx].time),
    touches,
    confirmed,
    traderVicConfirmed,
    status,
    statusLabel,
    breakDate,
    breakAgeBars,
    breakVolumeRatio,
    latestVolumeRatio,
    volumeConfirmed,
    volumeTag,
    actionability,
    proximityTag,
    spanBars: validEnd - a,
    slopePerBar: Number(slope.toFixed(4)),
    slopePctPerBar: Number((slopePctPerBar * 100).toFixed(3)),
    currentValue: roundPrice2(yNow),
    distancePct: Number(distancePct.toFixed(2)),
    confluences: [],
    confluenceSummary: "",
    score: Number(score.toFixed(2)),
    points,
  };
}

function selectBestTrendline(fullCandles, fullVolumes, winBars, direction, cfg, tols, offsetInFull) {
  const side = direction === "uptrend" ? "low" : "high";
  const pivots = collectCandidatePivots(fullCandles, winBars, offsetInFull, side, cfg);
  if (pivots.length < 2) return null;

  let best = null;
  for (let i = 0; i < pivots.length - 1; i++) {
    for (let j = i + 1; j < pivots.length; j++) {
      const cand = evaluateTrendlineCandidate(
        fullVolumes,
        winBars,
        pivots[i],
        pivots[j],
        direction,
        cfg,
        tols,
        offsetInFull,
      );
      if (!cand) continue;
      if (
        !best
        || cand.score > best.score
        || (cand.score === best.score && cand.touches > best.touches)
        || (cand.score === best.score && cand.touches === best.touches && cand.anchorA.index < best.anchorA.index)
      ) {
        best = cand;
      }
    }
  }
  return best;
}

export function detectStandardTrendlines(bars, options = {}) {
  const tfKey = String(options?.tf || "D").toUpperCase();
  const cfg = Object.hasOwn(TRENDLINE_CONFIG_BY_TF, tfKey)
    ? TRENDLINE_CONFIG_BY_TF[tfKey]
    : TRENDLINE_CONFIG_BY_TF.D;

  const { candles, volumes } = normalizeChartBars(bars);
  if (candles.length < cfg.minBars) {
    return {
      uptrend: null,
      downtrend: null,
      lines: [],
      meta: {
        tf: tfKey,
        evaluatedBars: candles.length,
        tolerancePct: 0,
      },
    };
  }

  const offsetInFull = Math.max(0, candles.length - cfg.lookback);
  const winBars = candles.slice(offsetInFull);
  const rangeRatios = winBars.map((b) => (b.high - b.low) / Math.max(b.close, 1e-9));
  const medRange = medianPositive(rangeRatios);
  const touchTolPct = clampNumber(medRange * 0.45, 0.006, 0.018);
  const bodyTolPct = clampNumber(medRange * 0.18, 0.0025, 0.006);
  const breakCloseTolPct = clampNumber(medRange * 0.55, 0.008, 0.022);
  const tols = { touchTolPct, bodyTolPct, breakCloseTolPct };

  const indicators = {
    ma20: computeSimpleMA(candles, 20),
    ma60: computeSimpleMA(candles, 60),
    srSupports: options?.srLevels?.supports || [],
    srResistances: options?.srLevels?.resistances || [],
  };

  const attachConfluences = (line) => {
    if (!line) return null;
    const confluences = detectLineConfluences(line.currentValue, tfKey, tols, indicators);
    return {
      ...line,
      confluences,
      confluenceSummary: confluences.map((c) => c.label).join("・"),
    };
  };

  const uptrend = attachConfluences(
    selectBestTrendline(candles, volumes, winBars, "uptrend", cfg, tols, offsetInFull),
  );
  const downtrend = attachConfluences(
    selectBestTrendline(candles, volumes, winBars, "downtrend", cfg, tols, offsetInFull),
  );
  const lines = [uptrend, downtrend].filter(Boolean);

  return {
    uptrend,
    downtrend,
    lines,
    meta: {
      tf: tfKey,
      evaluatedBars: winBars.length,
      tolerancePct: Number((touchTolPct * 100).toFixed(2)),
    },
  };
}
