const FAMILY_NAMES = {
  breakout: "量價突破",
  boll_squeeze: "布林收斂突破",
  ma20_pullback: "月線回檔",
  floor_reversal: "地板反轉",
  distribution_warning: "出貨警示",
  persistent_momentum: "報酬持續性動能",
  signed_volume_continuation: "Signed-volume 量價延續",
  trend_filtered_reversion: "上升趨勢短線超跌",
  annual_high_proximity: "年度高點附近趨勢",
};

const HYPOTHESES = {
  trend_filtered_reversion: "研究假設：長期趨勢向上時的 5 日短線跌幅；固定兩個版本，不代表已證明獲利。",
  annual_high_proximity: "研究假設：接近最近 252 個有效交易日高點的趨勢延續；固定 95%／98% 版本，不代表已證明獲利。",
};

export function evidenceNumber(value) {
  if (value == null || typeof value === "boolean" || (typeof value === "string" && !value.trim())) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function count(value) {
  const number = evidenceNumber(value);
  return number != null && Number.isInteger(number) && number >= 0 ? number : null;
}

export function strategyFamilyLabel(family) {
  return FAMILY_NAMES[family] || family || "未知家族";
}

export function formatProfitFactor(metrics) {
  const pf = evidenceNumber(metrics?.profit_factor);
  if (pf != null && pf >= 0) return pf.toFixed(2);
  // An explicit JSON null encodes no losing trades only with a nonempty,
  // exactly 100%-winning sample. Missing/malformed fields remain unknown.
  return metrics?.profit_factor === null
    && evidenceNumber(metrics?.win_rate_pct) === 100
    && count(metrics?.sample_count) > 0 ? "∞（無虧損）" : "未知";
}

function metricsModel(metrics, sampleCount) {
  const samples = count(metrics?.sample_count ?? sampleCount);
  return {
    sampleCount: samples,
    avgReturnPct: evidenceNumber(metrics?.avg_return_pct),
    winRatePct: evidenceNumber(metrics?.win_rate_pct),
    profitFactorLabel: formatProfitFactor({ ...metrics, sample_count: samples }),
    winRateCi95: metrics?.win_rate_ci95,
    maxDrawdownPct: evidenceNumber(metrics?.max_drawdown_pct),
  };
}

function latestTest(selections) {
  const folds = (Array.isArray(selections) ? selections : [])
    .filter((fold) => fold?.selected_strategy_id && count(fold.test_year ?? fold.year) != null)
    .sort((left, right) => Number(right.test_year ?? right.year) - Number(left.test_year ?? left.year));
  const latest = folds[0];
  return latest ? {
    year: count(latest.test_year ?? latest.year),
    selectedStrategyId: latest.selected_strategy_id,
    ...metricsModel(latest.test, latest.test_samples),
  } : null;
}

function familyModel(family, gates) {
  const robustness = family?.robustness?.scope === "selected_walk_forward_test_trades" ? family.robustness : null;
  const testYears = count(robustness?.test_years);
  const positiveYears = count(robustness?.positive_test_years);
  const annualCoverageKnown = testYears > 0 && positiveYears != null && positiveYears <= testYears;
  const gate = gates?.[family.family];
  const stressed = family.direction === "long" && robustness ? {
    avgReturnPct: evidenceNumber(robustness.stressed_avg_return_pct),
    additionalCostPct: evidenceNumber(robustness.additional_round_trip_cost_pct),
    profitFactorLabel: formatProfitFactor({
      sample_count: family.metrics?.sample_count,
      profit_factor: robustness.stressed_profit_factor,
      win_rate_pct: robustness.stressed_win_rate_pct,
    }),
  } : null;
  return {
    family: family.family,
    label: strategyFamilyLabel(family.family),
    hypothesis: HYPOTHESES[family.family] || null,
    direction: family.direction,
    // This is only the server's evidence verdict, never a permission to trade.
    actionable: typeof gate?.actionable === "boolean" ? gate.actionable : null,
    metrics: metricsModel(family.metrics),
    stressed,
    distinctStocks: count(robustness?.distinct_stocks),
    positiveYears: annualCoverageKnown ? positiveYears : null,
    testYears: annualCoverageKnown ? testYears : null,
    worstTestYearReturnPct: evidenceNumber(robustness?.worst_test_year_return_pct),
    latestTest: latestTest(family.selections),
  };
}

function descendingKnown(left, right) {
  if (left == null) return right == null ? 0 : 1;
  if (right == null) return -1;
  return right - left;
}

function researchComparator(sortBy) {
  const rank = (row) => sortBy === "samples" ? row.metrics.sampleCount
    : sortBy === "expectancy" ? row.metrics.avgReturnPct : row.stressed?.avgReturnPct;
  return (left, right) => Number(right.actionable === true) - Number(left.actionable === true)
    || descendingKnown(rank(left), rank(right))
    || descendingKnown(left.metrics.sampleCount, right.metrics.sampleCount)
    || left.family.localeCompare(right.family);
}

/** Only family selected-fold OOS evidence is read; full-history variants are not inputs. */
export function buildStrategyEvidence(payload, { evidenceOnly = true, sortBy = "stress" } = {}) {
  const rows = (Array.isArray(payload?.families) ? payload.families : [])
    .filter((family) => family && typeof family.family === "string")
    .map((family) => familyModel(family, payload?.evidence_policy?.family_gates));
  return {
    long: rows.filter((row) => row.direction === "long" && (!evidenceOnly || row.actionable === true))
      .sort(researchComparator(sortBy)),
    // Avoidance benefit is not a long return, a short backtest, or a cost-stressed trade.
    avoid: rows.filter((row) => row.direction === "avoid").sort(researchComparator("expectancy")),
    excludedUnknownDirectionCount: rows.filter((row) => !["long", "avoid"].includes(row.direction)).length,
  };
}
