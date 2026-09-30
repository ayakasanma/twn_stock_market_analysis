const DECISION_LABELS = {
  buy_on_confirmation: "確認後分批買進",
  wait_pullback: "等待回檔條件",
  wait_right_side_confirmation: "等待右側價格確認",
  wait_chip_confirmation: "等待籌碼確認",
  wait_backtest_evidence: "等待時間切分證據",
  wait_entry_open: "等待隔日開盤確認",
  wait_integrated_confirmation: "等待綜合條件確認",
  avoid_or_reduce: "避開／減碼",
  wait_for_signal: "等待策略觸發",
};

const CHASE_LABELS = {
  chase_allowed: "右側控價可分批",
  pullback_only: "只等拉回布局",
  do_not_chase: "目前不追價",
};

const BIAS_LABELS = {
  strong_bullish: "強偏多",
  bullish: "偏多",
  weak_bullish: "弱偏多",
  neutral: "中性邊界",
  weak_bearish: "弱偏空",
  bearish: "偏空",
  strong_bearish: "強偏空",
  unavailable: "方向資料隔離",
};

const RIGHT_SIDE_STATUS_LABELS = {
  actionable: "右側條件通過",
  conditional: "右側小倉條件通過",
  experimental_pilot: "逆風小倉試單",
  experimental_pilot_ready: "逆風試單待確認",
  blocked_chip_confirmation: "等待籌碼確認",
  blocked_exit_data: "等待出場資料",
  blocked_exit_alert: "賣壓警示阻擋",
  technical_ready: "技術條件通過",
  watch: "右側條件觀察",
};

const CRITERION_LABELS = {
  fixed_rule_temporal_validation: "固定規則時間切分驗證",
  fixed_rule_oos: "固定規則時間切分驗證",
  current_regime_evidence: "目前盤勢樣本",
  market_view: "方向分數",
  trend_alignment: "均線趨勢",
  relative_strength: "相對強度與方向量能",
  breakout_location: "突破位置",
  orderly_volume: "量能秩序",
  controlled_day_move: "當日漲幅控管",
};

const BLOCKER_LABELS = {
  fixed_rule_temporal_validation: "固定規則時間切分驗證未過門檻",
  fixed_rule_oos: "固定規則時間切分驗證未過門檻",
  current_regime_evidence: "目前盤勢下的樣本證據不足",
  market_view: "方向分數未達右側門檻",
  trend_alignment: "均線趨勢尚未多頭排列",
  relative_strength: "相對強度或方向量能未達標",
  breakout_location: "價格尚未進入可控突破區",
  orderly_volume: "成交量不在可控區間",
  controlled_day_move: "當日漲幅不在可控範圍",
  insufficient_out_of_sample_samples: "時間切分驗證樣本數不足",
  out_of_sample_sample_insufficient: "時間切分驗證樣本數不足",
  out_of_sample_net_expectancy_not_positive: "時間切分驗證淨期望尚未轉正",
  out_of_sample_profit_factor_not_above_one: "時間切分驗證 Profit Factor 尚未高於 1",
  material_exit_inputs_incomplete: "分點或投信出場資料尚未完整",
};

const RIGHT_SIDE_STATUS_PRIORITY = {
  actionable: 6,
  conditional: 5,
  experimental_pilot: 4.5,
  technical_ready: 4,
  experimental_pilot_ready: 3,
  blocked_chip_confirmation: 3,
  blocked_exit_data: 3,
  watch: 2,
  blocked_exit_alert: 1,
};

export function finiteNumber(value) {
  const number = Number(value);
  return value != null && Number.isFinite(number) ? number : null;
}

// Prices are duplicated across the canonical strategy, entry-signal and
// Watchlist payloads.  Only tolerate JSON/IEEE-754 noise: one Taiwan market
// tick (0.01 at the lowest price bands) must never compare equal.  Position
// values are deliberately rounded to three decimals by the backend, so their
// arithmetic uses the backend's separate 0.0015 tolerance.
const PRICE_TOLERANCE = 1e-6;
const POSITION_TOLERANCE = 0.0015;

function samePrice(left, right) {
  return left != null && right != null && Math.abs(left - right) <= PRICE_TOLERANCE;
}

function samePosition(left, right) {
  return left != null && right != null && Math.abs(left - right) <= POSITION_TOLERANCE;
}

function rightSidePositionContract(item) {
  const plan = item?.right_side || {};
  const baseMax = finiteNumber(plan.max_position_pct);
  const marketMultiplier = finiteNumber(plan.market_regime_multiplier);
  const chipMultiplier = finiteNumber(plan.chip_position_multiplier);
  const canonicalMultiplier = finiteNumber(plan.effective_position_multiplier);
  const canonicalMax = finiteNumber(plan.effective_max_position_pct);
  const canonicalInitial = finiteNumber(plan.suggested_initial_position_pct);
  const starterPct = finiteNumber(plan.starter_pct_of_planned_position);
  const canonicalPass = Boolean(
    baseMax != null
    && baseMax > 0
    && baseMax <= 5
    && marketMultiplier != null
    && marketMultiplier > 0
    && marketMultiplier <= 1
    && chipMultiplier != null
    && chipMultiplier > 0
    && chipMultiplier <= 1
    && canonicalMultiplier != null
    && canonicalMultiplier > 0
    && canonicalMultiplier <= 1
    && canonicalMax != null
    && canonicalMax > 0
    && canonicalMax <= baseMax
    && canonicalInitial != null
    && canonicalInitial > 0
    && canonicalInitial <= canonicalMax
    && starterPct != null
    && starterPct > 0
    && starterPct <= 100
    && samePosition(canonicalMultiplier, marketMultiplier * chipMultiplier)
    && samePosition(canonicalMax, baseMax * canonicalMultiplier)
    && samePosition(canonicalInitial, canonicalMax * starterPct / 100)
  );

  const integrated = item?.integrated || {};
  const integratedFields = [
    integrated.valuation_position_multiplier,
    integrated.effective_position_multiplier,
    integrated.effective_max_position_pct,
    integrated.suggested_initial_position_pct,
  ];
  const integratedDeclared = integratedFields.some((value) => value != null);
  const valuationMultiplier = finiteNumber(integrated.valuation_position_multiplier);
  const declaredIntegratedMultiplier = finiteNumber(integrated.effective_position_multiplier);
  const integratedMultiplier = declaredIntegratedMultiplier
    ?? (canonicalMultiplier != null && valuationMultiplier != null
      ? canonicalMultiplier * valuationMultiplier
      : null);
  const integratedMax = finiteNumber(integrated.effective_max_position_pct);
  const integratedInitial = finiteNumber(integrated.suggested_initial_position_pct);
  const declaredBase = finiteNumber(integrated.base_max_position_pct);
  const declaredCanonicalMultiplier = finiteNumber(integrated.canonical_position_multiplier);
  const integratedPass = !integratedDeclared || Boolean(
    canonicalPass
    && valuationMultiplier != null
    && valuationMultiplier > 0
    && valuationMultiplier <= 1
    && integratedMultiplier != null
    && integratedMultiplier > 0
    && integratedMultiplier <= canonicalMultiplier
    && integratedMax != null
    && integratedMax > 0
    && integratedMax <= canonicalMax
    && integratedInitial != null
    && integratedInitial > 0
    && integratedInitial <= integratedMax
    && samePosition(integratedMultiplier, canonicalMultiplier * valuationMultiplier)
    && (integrated.effective_position_multiplier == null || declaredIntegratedMultiplier != null)
    && samePosition(integratedMax, canonicalMax * valuationMultiplier)
    && samePosition(integratedInitial, canonicalInitial * valuationMultiplier)
    && samePosition(integratedInitial, integratedMax * starterPct / 100)
    && (integrated.base_max_position_pct == null || samePosition(declaredBase, baseMax))
    && (integrated.canonical_position_multiplier == null || samePosition(declaredCanonicalMultiplier, canonicalMultiplier))
  );

  return {
    pass: canonicalPass && integratedPass,
    canonicalPass,
    integratedPass,
    integratedDeclared,
    baseMax,
    marketMultiplier,
    chipMultiplier,
    canonicalMultiplier,
    canonicalMax,
    canonicalInitial,
    starterPct,
    valuationMultiplier,
    integratedMultiplier,
    integratedMax,
    integratedInitial,
  };
}

export function decisionLabel(value) {
  return DECISION_LABELS[value] || value || "策略觀察";
}

export function chaseLabel(value) {
  return CHASE_LABELS[value] || "等待確認";
}

export function biasBand(view) {
  if (view?.quality_status === "quarantined") return "unavailable";
  const declared = String(view?.bias_band || "");
  if (declared in BIAS_LABELS) return declared;
  const score = finiteNumber(view?.score);
  if (score == null) return "unavailable";
  if (score >= 45) return "strong_bullish";
  if (score >= 10) return "bullish";
  if (score > 0) return "weak_bullish";
  if (score <= -45) return "strong_bearish";
  if (score <= -10) return "bearish";
  if (score < 0) return "weak_bearish";
  return "neutral";
}

export function biasLabel(view) {
  return BIAS_LABELS[biasBand(view)] || "方向待補";
}

export function biasTone(view) {
  const band = biasBand(view);
  if (["strong_bullish", "bullish", "weak_bullish"].includes(band)) return "bullish";
  if (["strong_bearish", "bearish", "weak_bearish"].includes(band)) return "bearish";
  return "neutral";
}

export function coveragePercent(view) {
  const ratio = finiteNumber(view?.coverage_ratio);
  return ratio == null ? null : Math.max(0, Math.min(100, ratio * 100));
}

export function rightSideStatusLabel(value) {
  return RIGHT_SIDE_STATUS_LABELS[value] || "右側條件觀察";
}

export function criterionLabel(value) {
  return CRITERION_LABELS[value] || value || "條件";
}

export function hasExecutablePlan(item) {
  const decision = item?.final_decision || item?.decision;
  const range = item?.entry?.range;
  const rangeLow = finiteNumber(range?.[0]);
  const rangeHigh = finiteNumber(range?.[1]);
  const exitStop = finiteNumber(item?.exit?.stop);
  const rightStatus = String(item?.right_side?.status || "");
  const positionContract = rightSidePositionContract(item);
  const pilotEffectiveMax = finiteNumber(item?.right_side?.effective_max_position_pct);
  const pilotInitial = finiteNumber(item?.right_side?.suggested_initial_position_pct);
  const pilotSizePass = rightStatus !== "experimental_pilot" || (
    pilotEffectiveMax != null
    && pilotEffectiveMax > 0
    && pilotEffectiveMax <= 0.5
    && pilotInitial != null
    && pilotInitial > 0
    && pilotInitial <= 0.25
  );
  const rightSide = item?.right_side || {};
  const triggerPrice = finiteNumber(rightSide.trigger_price);
  const chaseCap = finiteNumber(rightSide.chase_cap);
  const planStop = finiteNumber(rightSide.stop);
  const rightSideContractPass = item?.execution_lane !== "right_side" || Boolean(
    item?.decision === "buy_on_confirmation"
    && decision === "buy_on_confirmation"
    && item?.chase === "chase_allowed"
    && (item?.integrated?.chase == null || item.integrated.chase === "chase_allowed")
    && ["actionable", "conditional", "experimental_pilot"].includes(rightStatus)
    && item?.exit_alert?.status === "available"
    && item?.exit_alert?.triggered !== true
    && rightSide.entry_policy === "next_session_stop_limit"
    && Number(item?.entry?.valid_bars) === 1
    && triggerPrice != null
    && chaseCap != null
    && planStop != null
    && triggerPrice > 0
    && chaseCap >= triggerPrice
    && planStop > 0
    && planStop < triggerPrice
    && samePrice(rangeLow, triggerPrice)
    && samePrice(rangeHigh, chaseCap)
    && samePrice(exitStop, planStop)
    && positionContract.pass
    && pilotSizePass
  );
  return Boolean(
    item
    && item.is_active_signal !== false
    && item.evidence_gate?.actionable === true
    && ["buy_on_confirmation", "wait_pullback"].includes(decision)
    && Array.isArray(range)
    && range.length === 2
    && rangeLow != null
    && rangeHigh != null
    && rangeLow > 0
    && rangeHigh >= rangeLow
    && exitStop != null
    && exitStop > 0
    && Number(item?.entry?.valid_bars) > 0
    && rightSideContractPass
  );
}

export function isExperimentalPilot(item) {
  if (
    item?.execution_lane !== "right_side"
    || item?.right_side?.status !== "experimental_pilot"
    || !hasExecutablePlan(item)
  ) return false;
  const effectiveMax = finiteNumber(item?.right_side?.effective_max_position_pct);
  const suggestedInitial = finiteNumber(item?.right_side?.suggested_initial_position_pct);
  return Boolean(
    effectiveMax != null
    && effectiveMax > 0
    && effectiveMax <= 0.5
    && suggestedInitial != null
    && suggestedInitial > 0
    && suggestedInitial <= 0.25
  );
}

export function hasWatchlistExecutablePlan(row) {
  const validation = row?.strategy_validation;
  if (!hasExecutablePlan(validation)) return false;

  const suggestedRange = row?.suggest_buy_range;
  const canonicalRange = validation?.entry?.range;
  const entryRange = row?.entry_plan?.buy_range;
  if (
    !Array.isArray(suggestedRange)
    || suggestedRange.length !== 2
    || !Array.isArray(canonicalRange)
    || canonicalRange.length !== 2
    || !Array.isArray(entryRange)
    || entryRange.length !== 2
  ) return false;

  const suggestedLow = finiteNumber(suggestedRange[0]);
  const suggestedHigh = finiteNumber(suggestedRange[1]);
  const canonicalLow = finiteNumber(canonicalRange[0]);
  const canonicalHigh = finiteNumber(canonicalRange[1]);
  const entryLow = finiteNumber(entryRange[0]);
  const entryHigh = finiteNumber(entryRange[1]);
  const suggestedStop = finiteNumber(row?.suggest_stop_loss);
  const canonicalStop = finiteNumber(validation?.exit?.stop);
  const entryStop = finiteNumber(row?.entry_plan?.risk_stop);
  const exitStop = finiteNumber(row?.exit_plan?.stop);
  if (!(
    suggestedLow != null
    && suggestedHigh != null
    && canonicalLow != null
    && canonicalHigh != null
    && entryLow != null
    && entryHigh != null
    && suggestedStop != null
    && canonicalStop != null
    && entryStop != null
    && exitStop != null
    && suggestedLow > 0
    && suggestedHigh >= suggestedLow
    && suggestedStop > 0
    && samePrice(suggestedLow, canonicalLow)
    && samePrice(suggestedHigh, canonicalHigh)
    && samePrice(entryLow, canonicalLow)
    && samePrice(entryHigh, canonicalHigh)
    && samePrice(suggestedStop, canonicalStop)
    && samePrice(entryStop, canonicalStop)
    && samePrice(exitStop, canonicalStop)
  )) return false;

  if (validation?.execution_lane !== "right_side") {
    const position = row?.position_plan || {};
    return [
      position.base_max_position_pct,
      position.canonical_position_multiplier,
      position.valuation_position_multiplier,
      position.effective_position_multiplier,
      position.effective_max_position_pct,
      position.suggested_initial_position_pct,
    ].every((value) => value == null);
  }

  const rightSide = validation.right_side || {};
  const entryPlan = row?.entry_plan || {};
  const triggerPrice = finiteNumber(rightSide.trigger_price);
  const chaseCap = finiteNumber(rightSide.chase_cap);
  if (!(
    row?.chase === "chase_allowed"
    && entryPlan.order_type === "next_session_stop_limit"
    && Number(entryPlan.valid_bars) === 1
    && samePrice(finiteNumber(entryPlan.trigger_price), triggerPrice)
    && samePrice(finiteNumber(entryPlan.chase_cap), chaseCap)
    && Array.isArray(entryPlan.tranches)
    && entryPlan.tranches.length === 0
  )) return false;

  const canonical = rightSidePositionContract(validation);
  const position = row?.position_plan || {};
  const baseMax = finiteNumber(position.base_max_position_pct);
  const canonicalMultiplier = finiteNumber(position.canonical_position_multiplier);
  const valuationMultiplier = finiteNumber(position.valuation_position_multiplier);
  const effectiveMultiplier = finiteNumber(position.effective_position_multiplier);
  const effectiveMax = finiteNumber(position.effective_max_position_pct);
  const initial = finiteNumber(position.suggested_initial_position_pct);
  const expectedValuationMultiplier = ["昂貴", "瘋狂"].includes(String(row?.valuation_tier || "")) ? 0.65 : 1;
  return Boolean(
    canonical.pass
    && baseMax != null
    && canonicalMultiplier != null
    && valuationMultiplier != null
    && effectiveMultiplier != null
    && effectiveMax != null
    && initial != null
    && valuationMultiplier > 0
    && valuationMultiplier <= 1
    && effectiveMax > 0
    && effectiveMax <= canonical.canonicalMax
    && initial > 0
    && initial <= effectiveMax
    && samePosition(baseMax, canonical.baseMax)
    && samePosition(canonicalMultiplier, canonical.canonicalMultiplier)
    && samePosition(valuationMultiplier, expectedValuationMultiplier)
    && samePosition(effectiveMultiplier, canonical.canonicalMultiplier * valuationMultiplier)
    && samePosition(effectiveMax, canonical.canonicalMax * valuationMultiplier)
    && samePosition(initial, canonical.canonicalInitial * valuationMultiplier)
    && samePosition(initial, effectiveMax * canonical.starterPct / 100)
  );
}

export function signalLane(item) {
  const decision = item?.final_decision || item?.decision;
  const executionLane = String(item?.execution_lane || "");
  const rightStatus = String(item?.right_side?.status || "");
  if (item?.exit_alert?.triggered || decision === "avoid_or_reduce" || executionLane === "risk" || rightStatus === "blocked_exit_alert") {
    return "risk";
  }
  if (rightStatus === "experimental_pilot") {
    return isExperimentalPilot(item) ? "experimental" : "confirmation";
  }
  if (
    decision === "buy_on_confirmation"
    && executionLane === "right_side"
    && (!rightStatus || ["actionable", "conditional"].includes(rightStatus))
    && hasExecutablePlan(item)
  ) {
    return "right_side";
  }
  if (decision === "wait_pullback" || executionLane === "pullback") {
    return hasExecutablePlan(item) ? "pullback" : "confirmation";
  }
  return "confirmation";
}

function signalRank(item) {
  const status = String(item?.right_side?.status || "");
  const statusScore = RIGHT_SIDE_STATUS_PRIORITY[status] || 0;
  const recommendation = finiteNumber(item?.right_side?.recommendation_score) || 0;
  const viewScore = finiteNumber(item?.market_view?.score) || -100;
  const expectation = finiteNumber(item?.backtest?.walk_forward_market?.avg_return_pct) || -100;
  return [statusScore, recommendation, viewScore, expectation];
}

function compareSignals(left, right) {
  const a = signalRank(left);
  const b = signalRank(right);
  for (let index = 0; index < a.length; index += 1) {
    if (a[index] !== b[index]) return b[index] - a[index];
  }
  return String(left?.stock_id || "").localeCompare(String(right?.stock_id || ""), "zh-Hant");
}

function dedupeByStock(items) {
  const grouped = new Map();
  for (const item of items.filter(Boolean)) {
    const stockId = String(item?.stock_id || "");
    if (!stockId) continue;
    if (!grouped.has(stockId)) grouped.set(stockId, []);
    grouped.get(stockId).push(item);
  }
  return [...grouped.values()].map((matches) => {
    const ordered = [...matches].sort(compareSignals);
    const chosen = ordered[0];
    const chosenLane = signalLane(chosen);
    const aligned = matches.filter((item) => signalLane(item) === chosenLane);
    const strategyIds = new Set(aligned.map((item) => String(item?.strategy_id || "")).filter(Boolean));
    const families = new Set(aligned.map((item) => String(item?.family || "")).filter(Boolean));
    return {
      ...chosen,
      confluence_count: Math.max(Number(chosen?.confluence_count || 0), strategyIds.size || 1),
      confluence_families: [...new Set([...(chosen?.confluence_families || []), ...families])],
      confluence_strategies: [...new Set([...(chosen?.confluence_strategies || []), ...strategyIds])],
    };
  }).sort(compareSignals);
}

export function buildStrategyLanes(payload) {
  const current = Array.isArray(payload?.current_signals) ? payload.current_signals : [];
  const declaredRightSide = Array.isArray(payload?.right_side_candidates) ? payload.right_side_candidates : [];
  const rightSideSource = dedupeByStock([
    ...declaredRightSide,
    ...current.filter((item) => item?.right_side || signalLane(item) === "right_side"),
  ]);

  const rightSideRaw = rightSideSource.filter((item) => signalLane(item) === "right_side");
  const experimentalRaw = rightSideSource.filter((item) => signalLane(item) === "experimental");
  const rightSideWatch = rightSideSource.filter((item) => signalLane(item) === "confirmation");
  const rightSideRisk = rightSideSource.filter((item) => signalLane(item) === "risk");
  const pullbackRaw = dedupeByStock(current.filter((item) => signalLane(item) === "pullback"));
  const confirmationRaw = dedupeByStock([
    ...current.filter((item) => signalLane(item) === "confirmation"),
    ...rightSideWatch,
  ]);
  const risk = dedupeByStock([
    ...current.filter((item) => signalLane(item) === "risk"),
    ...rightSideRisk,
  ]);
  const riskIds = new Set(risk.map((item) => String(item.stock_id)));
  const rightSide = rightSideRaw.filter((item) => !riskIds.has(String(item.stock_id)));
  const rightSideIds = new Set(rightSide.map((item) => String(item.stock_id)));
  const experimental = experimentalRaw.filter(
    (item) => !riskIds.has(String(item.stock_id)) && !rightSideIds.has(String(item.stock_id))
  );
  const experimentalIds = new Set(experimental.map((item) => String(item.stock_id)));
  const pullback = pullbackRaw.filter(
    (item) => !riskIds.has(String(item.stock_id))
      && !rightSideIds.has(String(item.stock_id))
      && !experimentalIds.has(String(item.stock_id))
  );
  const pullbackIds = new Set(pullback.map((item) => String(item.stock_id)));
  const confirmation = confirmationRaw.filter(
    (item) => !riskIds.has(String(item.stock_id))
      && !rightSideIds.has(String(item.stock_id))
      && !experimentalIds.has(String(item.stock_id))
      && !pullbackIds.has(String(item.stock_id))
  );

  return {
    all: current,
    right_side: rightSide,
    experimental,
    pullback,
    confirmation,
    risk,
    counts: {
      all: new Set(current.map((item) => String(item?.stock_id || "")).filter(Boolean)).size,
      right_side: rightSide.length,
      experimental: experimental.length,
      pullback: pullback.length,
      confirmation: confirmation.length,
      risk: risk.length,
    },
  };
}

export function blockerLabels(item, limit = 3) {
  const ids = [
    ...(item?.right_side?.blocking_reasons || []),
    ...(item?.evidence_gate?.reason_codes || []),
  ];
  const labels = ids.map((id) => BLOCKER_LABELS[id] || criterionLabel(id));
  if (item?.right_side?.status === "blocked_exit_data") {
    labels.unshift("分點或投信出場資料尚未完整");
  }
  const chip = item?.chip_confirmation;
  if (["fail", "insufficient"].includes(String(chip?.status || ""))) {
    labels.push(chip.status === "insufficient" ? "近期籌碼資料尚未完整" : `近期籌碼僅通過 ${chip.pass_count || 0}/${chip.required_count || 3}`);
  }
  if (item?.exit_alert?.triggered) labels.unshift("分點主力與投信同步轉賣");
  return [...new Set(labels)].slice(0, limit);
}

export function passedCriterionLabels(item, limit = 3) {
  return (item?.right_side?.criteria || [])
    .filter((criterion) => criterion?.state === "pass")
    .sort((left, right) => Number(right?.weight || 0) - Number(left?.weight || 0))
    .map((criterion) => criterionLabel(criterion?.id))
    .slice(0, limit);
}

export function positionPlan(item) {
  const contract = rightSidePositionContract(item);
  if (!contract.pass) {
    return {
      multiplier_pct: null,
      starter_pct: null,
      base_max_pct: null,
      adjusted_max_pct: null,
      initial_pct: null,
      is_integrated: false,
      valuation_multiplier_pct: null,
      is_valid: false,
    };
  }
  const multiplier = contract.integratedDeclared
    ? contract.integratedMultiplier
    : contract.canonicalMultiplier;
  const adjustedMax = contract.integratedDeclared
    ? contract.integratedMax
    : contract.canonicalMax;
  const initial = contract.integratedDeclared
    ? contract.integratedInitial
    : contract.canonicalInitial;
  return {
    multiplier_pct: multiplier == null ? null : multiplier * 100,
    starter_pct: contract.starterPct,
    base_max_pct: contract.baseMax,
    adjusted_max_pct: adjustedMax,
    initial_pct: initial,
    is_integrated: contract.integratedDeclared,
    valuation_multiplier_pct: contract.valuationMultiplier == null ? null : contract.valuationMultiplier * 100,
    is_valid: true,
  };
}

export function marketDiagnostics(payload) {
  const declared = payload?.market_context || {};
  const decisions = (payload?.stock_decisions || []).filter(
    (item) => item?.market_view?.quality_status !== "quarantined"
  );
  const total = finiteNumber(declared.total) ?? decisions.length;
  const bullish = finiteNumber(declared.bullish_count)
    ?? decisions.filter((item) => item?.market_view?.stance === "bullish").length;
  const bearish = finiteNumber(declared.bearish_count)
    ?? decisions.filter((item) => item?.market_view?.stance === "bearish").length;
  const coverageValues = decisions
    .map((item) => finiteNumber(item?.market_view?.coverage_ratio))
    .filter((value) => value != null);
  const averageCoverage = finiteNumber(declared.average_coverage_ratio)
    ?? (coverageValues.length ? coverageValues.reduce((sum, value) => sum + value, 0) / coverageValues.length : null);
  const breadth = finiteNumber(declared.breadth_above_ma20) ?? finiteNumber(payload?.regime?.breadth_above_ma20);
  const medianReturn = finiteNumber(declared.median_return_20d_pct) ?? finiteNumber(payload?.regime?.median_return_20d);
  const interpretation = declared.interpretation || (
    breadth != null && breadth < 0.4 && medianReturn != null && medianReturn < 0
      ? "weak_market_breadth_not_threshold_strictness"
      : "mixed_or_constructive_market"
  );
  return {
    total,
    bullish_count: bullish,
    bearish_count: bearish,
    bullish_ratio: finiteNumber(declared.bullish_ratio) ?? (total ? bullish / total : null),
    bearish_ratio: finiteNumber(declared.bearish_ratio) ?? (total ? bearish / total : null),
    weak_directional_count: finiteNumber(declared.weak_directional_count),
    relative_leader_count: finiteNumber(declared.relative_leader_count),
    average_coverage_ratio: averageCoverage,
    breadth_above_ma20: breadth,
    median_return_20d_pct: medianReturn,
    regime: declared.regime || payload?.regime?.regime || "unknown",
    interpretation,
  };
}

export function marketDiagnosticText(diagnostic) {
  if (diagnostic?.interpretation === "weak_market_breadth_not_threshold_strictness") {
    return "偏多標的較少主要來自市場廣度與 20 日中位報酬偏弱，不是把偏多分數門檻刻意提高；右側候選仍以控價與縮小部位保留機會。";
  }
  return "盤面屬混合或建設性環境；方向強度、資料覆蓋與交易閘門應分開判讀。";
}

export function sortSignals(items) {
  return [...(items || [])].sort((left, right) => {
    const lanePriority = { right_side: 5, experimental: 4, pullback: 3, confirmation: 2, risk: 1 };
    const laneDiff = (lanePriority[signalLane(right)] || 0) - (lanePriority[signalLane(left)] || 0);
    return laneDiff || compareSignals(left, right);
  });
}
