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
  const finalDecision = decision.final_decision || decision.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(finalDecision)) return false;
  if (!hasValidPriceRange(decision.entry?.range)) return false;
  return assessStrategyDecisionDate(decision, context).isConsistent;
}

export function isWatchlistPlanExecutable(row, context = null) {
  const validation = row?.strategy_validation;
  if (!validation || validation.is_active_signal === false) return false;
  if (validation.evidence_gate?.actionable !== true) return false;
  const decision = validation.final_decision || validation.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(decision)) return false;
  if (!hasValidPriceRange(row?.suggest_buy_range)) return false;
  return assessWatchlistRowDate(row, context).isConsistent;
}

export function selectAnalysisPatternsForTimeframe(payloadPatterns, tf) {
  if (String(tf || "D").toUpperCase() !== "D") return [];
  const items = Array.isArray(payloadPatterns?.patterns) ? payloadPatterns.patterns : [];
  const patternTf = String(payloadPatterns?.tf || "D").toUpperCase();
  return patternTf === "D" ? items : [];
}
