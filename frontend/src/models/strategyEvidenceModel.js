import { assessStrategyDecisionDate } from "./chartModel.js";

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
  breakout: "研究假設：價量突破整理區間並伴隨放量；須以樣本外成本後報酬驗證，不預設追價有效。",
  boll_squeeze: "研究假設：布林通道收斂壓縮後的向上擴張突破；須以樣本外結果驗證，不代表已證明獲利。",
  ma20_pullback: "研究假設：多頭結構回測月線支撐後的承接反彈；須驗證回測勝率與期望值。",
  floor_reversal: "研究假設：極端負乖離搭配放量後的超跌反轉；高波動風險高，須嚴格觀察樣本外結果。",
  distribution_warning: "研究假設：短線漲多後爆量轉弱的避跌警示；僅衡量空手避開跌幅效益，非做空獲利。",
  persistent_momentum: "研究假設：中期連續月正報酬與相對動能延續；須檢驗成本壓力與年度穩定度。",
  signed_volume_continuation: "研究假設：20 日方向成交量持續偏多帶動的趨勢延續；須檢驗成本壓力與盤勢表現。",
  trend_filtered_reversion: "研究假設：長期趨勢向上時的 5 日短線跌幅；固定兩個版本，不代表已證明獲利。",
  annual_high_proximity: "研究假設：接近最近 252 個有效交易日高點的趨勢延續；固定 95%／98% 版本，不代表已證明獲利。",
};

const GATE_REASON_LABELS = {
  out_of_sample_sample_insufficient: "樣本外筆數不足（需 ≥ 30 筆）",
  out_of_sample_net_expectancy_not_positive: "樣本外淨平均未大於 0%",
  out_of_sample_profit_factor_not_above_one: "樣本外 PF 未大於 1.0",
};

const EXIT_POLICY_LABELS = {
  time_or_emergency_stop: "時間出場＋災難停損",
  avoidance_horizon: "固定觀察期／避跌效益",
  bracket_trailing: "停損／停利＋移動停利",
};

const EXIT_REASON_LABELS = {
  time_stop: "時間到期出場",
  risk_stop: "風險停損",
  risk_stop_fill_bar: "盤中成交當日停損",
  gap_stop: "跳空跌破停損",
  stop_first_same_bar: "同根先計停損",
  emergency_stop: "災難停損",
  stop: "固定停損",
  stop_loss: "固定停損",
  target: "固定停利",
  fixed_target: "固定停利",
  take_profit: "固定停利",
  trailing_stop: "移動停利",
  trailing: "移動停利",
  avoidance_horizon: "避跌觀察期",
  avoidance: "避跌觀察期",
};

const REGIME_LABELS = {
  bull_normal_vol: "多頭／常態波動",
  bull_high_vol: "多頭／高波動",
  range_normal_vol: "區間／常態波動",
  range_high_vol: "區間／高波動",
  bear_normal_vol: "空頭／常態波動",
  bear_high_vol: "空頭／高波動",
};

const REGIME_ORDER = [
  "bull_normal_vol",
  "bull_high_vol",
  "range_normal_vol",
  "range_high_vol",
  "bear_normal_vol",
  "bear_high_vol",
];

const DECISION_PRIORITY = {
  buy_on_confirmation: 0,
  wait_pullback: 1,
  wait_entry_open: 2,
  wait_chip_confirmation: 3,
  wait_integrated_confirmation: 4,
  avoid_or_reduce: 5,
  wait_backtest_evidence: 6,
  wait_for_signal: 7,
};

const DECISION_LABELS = {
  buy_on_confirmation: "確認後買進",
  wait_pullback: "等待回檔條件",
  wait_entry_open: "等待隔日開盤",
  wait_chip_confirmation: "等待籌碼確認",
  wait_integrated_confirmation: "等待綜合條件確認",
  wait_backtest_evidence: "等待樣本外證據",
  avoid_or_reduce: "避開／減碼",
  wait_for_signal: "等待策略觸發",
};

export function effectiveStrategyDecision(item) {
  const raw = item?.final_decision || item?.decision || "";
  return typeof raw === "string" ? raw.trim() : "";
}

export function strategyDecisionLabel(value, fallback = "策略觀察") {
  return own(DECISION_LABELS, value) || fallback;
}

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

function own(map, key) {
  return typeof key === "string" && Object.hasOwn(map, key) ? map[key] : undefined;
}

export function strategyFamilyLabel(family) {
  return own(FAMILY_NAMES, family) || family || "未知家族";
}

export function strategyRegimeLabel(value) {
  return own(REGIME_LABELS, value) || value || "未知";
}

const EXIT_POLICY_DESCRIPTIONS = {
  avoidance_horizon: "固定觀察期避跌效益：以觀察持有期內避開下跌之幅度衡量風險警示效果（反號計入避險效益）。",
  bracket_trailing: "預先宣告之停損與停利區間；盤中最大有利波動（MFE）達 +8% 後，自次根 K 棒起啟用移動停利，將停損上移至 max(進場價 +1% 保本下限, 區間高點回撤 7%)。",
  time_or_emergency_stop: "固定持有期滿收盤出場，僅在觸及預先宣告之災難停損線時提前離場，不設移動停利或短線停利上限。",
};

export function strategyExitPolicyLabel(value) {
  return own(EXIT_POLICY_LABELS, value) || "出場規則未標示";
}

export function strategyExitPolicyDescription(policyId, rawDescription = "") {
  return own(EXIT_POLICY_DESCRIPTIONS, policyId) || String(rawDescription || "");
}

export function formatGateReason(code) {
  return own(GATE_REASON_LABELS, code) || String(code || "未通過證據門檻");
}

export function exitReasonLabel(reason) {
  return own(EXIT_REASON_LABELS, reason) || String(reason || "其他出場");
}

export const MARKET_DRIVER_NAMES = {
  annual_high_proximity: "年度高點接近度",
  volatility: "低波動防禦",
  downside_volatility20: "下檔波動防禦",
  downside_volatility: "下檔波動防禦",
  trend: "趨勢",
  signed_volume: "量價延續",
  industry_relative_strength: "產業相對強弱",
  chip: "籌碼",
  valuation: "估值",
};

const EXCLUDED_MARKET_DRIVER_IDS = new Set(["theme_opportunity", "data_quality"]);

export function marketDriverLabel(value) {
  const key = String(value ?? "");
  return Object.hasOwn(MARKET_DRIVER_NAMES, key) ? MARKET_DRIVER_NAMES[key] : key;
}

export function describeMarketView(view) {
  const defaultScope = "量價防禦觀點（5–20日・不含籌碼）";
  if (!view || typeof view !== "object") {
    return {
      state: "missing",
      label: "方向資料不足",
      shortLabel: "資料不足",
      tone: "neutral",
      isQuarantined: false,
      isLowConviction: false,
      scopeLabel: defaultScope,
    };
  }
  const rawHorizon = typeof view.horizon_label === "string" ? view.horizon_label.trim() : "";
  const scopeLabel = rawHorizon
    ? (rawHorizon.includes("不含籌碼") ? rawHorizon : `${rawHorizon}・不含籌碼`)
    : defaultScope;

  if (view.quality_status === "quarantined") {
    return {
      state: "quarantined",
      label: "資料隔離・暫停方向判讀",
      shortLabel: "資料隔離",
      tone: "quarantined",
      isQuarantined: true,
      isLowConviction: true,
      scopeLabel,
    };
  }

  const score = evidenceNumber(view.score);
  const stance = String(view.stance || "").trim();
  const conviction = String(view.conviction || "").trim();
  const isLowConviction = conviction === "low" || (score != null && Math.abs(score) < 15);

  if (stance === "bullish") {
    return isLowConviction
      ? {
        state: "bullish_weak",
        label: "偏多（弱）",
        shortLabel: "偏多(弱)",
        tone: "neutral",
        isQuarantined: false,
        isLowConviction: true,
        scopeLabel,
      }
      : {
        state: "bullish",
        label: "偏多研究觀點",
        shortLabel: "偏多觀點",
        tone: "bullish",
        isQuarantined: false,
        isLowConviction: false,
        scopeLabel,
      };
  }

  if (stance === "bearish") {
    return isLowConviction
      ? {
        state: "bearish_weak",
        label: "偏空（弱）",
        shortLabel: "偏空(弱)",
        tone: "neutral",
        isQuarantined: false,
        isLowConviction: true,
        scopeLabel,
      }
      : {
        state: "bearish",
        label: "偏空研究觀點",
        shortLabel: "偏空觀點",
        tone: "bearish",
        isQuarantined: false,
        isLowConviction: false,
        scopeLabel,
      };
  }

  return {
    state: "unknown",
    label: "方向資料不足",
    shortLabel: "資料不足",
    tone: "neutral",
    isQuarantined: false,
    isLowConviction: false,
    scopeLabel,
  };
}

export function buildSignalAlignment(analysis) {
  const empty = {
    status: "neutral",
    severity: "none",
    conflictCode: "none",
    summary: "",
    axes: [],
    source: "client_fallback",
  };
  if (!analysis || typeof analysis !== "object") return empty;

  const backend = analysis.signal_alignment;
  if (backend && typeof backend === "object" && typeof backend.status === "string" && backend.status.trim()) {
    const status = backend.status.trim();
    const summary = typeof backend.summary === "string" ? backend.summary.trim() : "";
    const severity = typeof backend.severity === "string" && backend.severity.trim()
      ? backend.severity.trim()
      : (status === "diverged" ? "info" : "none");
    return {
      status,
      severity,
      conflictCode: typeof backend.conflict_code === "string" ? backend.conflict_code.trim() : "none",
      summary,
      axes: Array.isArray(backend.axes) ? backend.axes : [],
      source: "backend",
    };
  }

  const sd = analysis.strategy_decision;
  if (!sd || typeof sd !== "object") return empty;
  const mv = sd.market_view;
  const mvMeta = describeMarketView(mv);
  const effDecision = effectiveStrategyDecision(sd);
  const chip = analysis.chip_conclusion;
  const chipLevel = chip?.level || "neutral";
  const battleWinner = analysis.key_branches?.recent_battle?.winner || "balanced";
  const chipBullish = chipLevel === "good" || (chipLevel === "neutral" && battleWinner === "buyers");
  const chipBearish = chipLevel === "bad" || (chipLevel === "neutral" && battleWinner === "sellers");

  if (mvMeta.isQuarantined) {
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "quarantined_data",
      summary: "策略研究資料因報價落後或斷層暫時隔離，方向與進場判讀暫停；下方籌碼與 K 線僅供查核。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (sd.exit_alert?.triggered === true && (chipBullish || mv?.stance === "bullish")) {
    return {
      status: "diverged",
      severity: "warning",
      conflictCode: "exit_alert_override",
      summary: "出場警戒優先：近 5 日分點主力與近 2 日投信同步轉賣，已覆蓋既有偏多訊號並停用買點。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (effDecision === "avoid_or_reduce" && sd.family === "distribution_warning" && chipBullish) {
    return {
      status: "diverged",
      severity: "warning",
      conflictCode: "distribution_candle_vs_chip",
      summary: "量價與籌碼分歧：高檔爆量轉弱已觸發避開警示，雖近期法人／分點仍偏多，執行以風險控管優先。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (effDecision === "wait_integrated_confirmation") {
    const tier = String(sd.integrated?.valuation_tier || "").trim();
    const score = evidenceNumber(sd.integrated?.setup_score);
    const reasons = [];
    if (tier === "昂貴" || tier === "瘋狂") reasons.push(`估值為${tier}`);
    if (score != null && score < 62) reasons.push(`綜合建倉分 ${Math.round(score)} 低於 62`);
    const reasonText = reasons.length ? `但${reasons.join("且")}` : "但估值或綜合條件尚未達標";
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "valuation_or_setup_veto",
      summary: `綜合條件攔截：技術訊號已觸發，${reasonText}，暫不提供可執行進場價。`,
      axes: [],
      source: "client_fallback",
    };
  }

  if (effDecision === "wait_chip_confirmation" && chipBullish) {
    const pass = count(sd.chip_confirmation?.pass_count);
    const req = count(sd.chip_confirmation?.required_count);
    const progress = pass != null && req != null && req > 0 ? `（目前 ${pass}/${req}）` : "";
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "chip_gate_mismatch",
      summary: `籌碼口徑差異：下方綜合籌碼偏多，但策略進場門檻另要求近期主力與集保條件同時達標${progress}，暫列等待。`,
      axes: [],
      source: "client_fallback",
    };
  }

  if (mv?.stance === "bearish" && !mvMeta.isLowConviction && chipLevel === "good") {
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "low_vol_vs_chip",
      summary: "模型與籌碼分歧：近 5–20 日籌碼偏多，但策略觀點以量價防禦與年度高點位置為主（不含籌碼），波動較高或離高點較遠時仍判偏空。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (mv?.stance === "bullish" && !mvMeta.isLowConviction && chipLevel === "bad") {
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "low_vol_vs_chip",
      summary: "模型與籌碼分歧：量價防禦結構偏穩健，但近期法人／分點呈現調節賣壓，仍須留意籌碼承接。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (
    ["buy_on_confirmation", "wait_pullback", "wait_entry_open"].includes(effDecision)
    && sd.evidence_gate?.actionable === true
    && mv?.stance === "bearish"
    && !mvMeta.isLowConviction
  ) {
    return {
      status: "diverged",
      severity: "info",
      conflictCode: "low_vol_vs_chip",
      summary: "訊號與大局分歧：單一家族條件已觸發，但個股量價防禦分數偏低；操作請嚴格依停損與執行條件控管。",
      axes: [],
      source: "client_fallback",
    };
  }

  if (mv?.stance === "bullish" && !mvMeta.isLowConviction && chipLevel === "good") {
    return { ...empty, status: "aligned_bullish" };
  }
  if (mv?.stance === "bearish" && !mvMeta.isLowConviction && chipBearish) {
    return { ...empty, status: "aligned_bearish" };
  }
  return empty;
}

export function selectMarketViewDrivers(view, limit = 3) {
  const maxItems = Number.isInteger(limit) && limit >= 0 ? limit : 3;
  if (maxItems === 0) return [];
  const drivers = Array.isArray(view?.drivers) ? view.drivers : [];
  return drivers
    .filter((driver) => {
      const id = String(driver?.id ?? "").trim();
      if (!id || EXCLUDED_MARKET_DRIVER_IDS.has(id)) return false;
      if (evidenceNumber(driver?.score) == null) return false;
      const rawWeight = driver?.weight;
      const weight = rawWeight == null ? 1 : evidenceNumber(rawWeight);
      return weight != null && weight > 0;
    })
    .sort((left, right) => {
      const leftWeight = left?.weight == null ? 1 : evidenceNumber(left?.weight);
      const rightWeight = right?.weight == null ? 1 : evidenceNumber(right?.weight);
      const leftImpact = Math.abs(evidenceNumber(left?.score) * leftWeight);
      const rightImpact = Math.abs(evidenceNumber(right?.score) * rightWeight);
      if (rightImpact !== leftImpact) return rightImpact - leftImpact;
      const leftId = String(left.id ?? "").trim();
      const rightId = String(right.id ?? "").trim();
      return leftId < rightId ? -1 : leftId > rightId ? 1 : 0;
    })
    .slice(0, maxItems);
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

export function sortHorizonEntries(horizons) {
  if (!horizons || typeof horizons !== "object" || Array.isArray(horizons)) return [];
  return Object.entries(horizons)
    .map(([key, metrics]) => {
      const match = String(key).match(/^(\d+)/);
      return {
        horizon: key,
        days: match ? Number(match[1]) : Number.MAX_SAFE_INTEGER,
        metrics: metrics || {},
      };
    })
    .sort((left, right) => left.days - right.days || left.horizon.localeCompare(right.horizon));
}

export function sortRegimeRows(rows) {
  if (!Array.isArray(rows)) return [];
  const orderOf = (regime) => {
    const idx = REGIME_ORDER.indexOf(String(regime || ""));
    return idx === -1 ? REGIME_ORDER.length : idx;
  };
  return [...rows]
    .filter((row) => row && typeof row === "object")
    .sort((left, right) => orderOf(left.regime) - orderOf(right.regime)
      || String(left.regime || "").localeCompare(String(right.regime || "")));
}

export function normalizeExitBreakdown(raw) {
  if (!raw) return [];
  const entries = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (!item || typeof item !== "object") continue;
      const reason = String(item.reason || item.exit_reason || item.id || "").trim();
      if (!reason) continue;
      entries.push({
        reason,
        label: exitReasonLabel(reason),
        count: count(item.count ?? item.sample_count),
        sharePct: evidenceNumber(item.share_pct ?? item.pct),
        avgReturnPct: evidenceNumber(item.avg_return_pct),
      });
    }
  } else if (typeof raw === "object") {
    const total = Object.values(raw).reduce((sum, val) => {
      const n = typeof val === "object" && val != null ? count(val.count ?? val.sample_count) : count(val);
      return sum + (n || 0);
    }, 0);
    for (const [reason, val] of Object.entries(raw)) {
      if (!reason) continue;
      if (typeof val === "object" && val != null) {
        const c = count(val.count ?? val.sample_count);
        const share = evidenceNumber(val.share_pct ?? val.pct) ?? (c != null && total > 0 ? (c / total) * 100 : null);
        entries.push({
          reason,
          label: exitReasonLabel(reason),
          count: c,
          sharePct: share,
          avgReturnPct: evidenceNumber(val.avg_return_pct),
        });
      } else {
        const c = count(val);
        if (c == null) continue;
        entries.push({
          reason,
          label: exitReasonLabel(reason),
          count: c,
          sharePct: total > 0 ? (c / total) * 100 : null,
          avgReturnPct: null,
        });
      }
    }
  }
  return entries.sort((left, right) => descendingKnown(left.count, right.count) || left.reason.localeCompare(right.reason));
}

export function computeCostSummary(costs) {
  if (!costs || typeof costs !== "object") return null;
  const buy = evidenceNumber(costs.buy_commission_pct);
  const sell = evidenceNumber(costs.sell_commission_pct);
  const tax = evidenceNumber(costs.sell_tax_pct);
  const explicit = evidenceNumber(costs.round_trip_explicit_cost_pct);
  const slippageBpsPerSide = evidenceNumber(costs.slippage_bps_per_side);
  const roundTripSlippagePct = slippageBpsPerSide != null ? (slippageBpsPerSide * 2) / 100 : null;
  const totalRoundTripPct = explicit != null && roundTripSlippagePct != null ? explicit + roundTripSlippagePct : explicit;
  return {
    buyCommissionPct: buy,
    sellCommissionPct: sell,
    sellTaxPct: tax,
    explicitPct: explicit,
    slippageBpsPerSide,
    roundTripSlippagePct,
    totalRoundTripPct,
  };
}

function metricsModel(metrics, sampleCount) {
  const samples = count(metrics?.sample_count ?? sampleCount);
  const pf = evidenceNumber(metrics?.profit_factor);
  return {
    sampleCount: samples,
    avgReturnPct: evidenceNumber(metrics?.avg_return_pct),
    medianReturnPct: evidenceNumber(metrics?.median_return_pct),
    p10ReturnPct: evidenceNumber(metrics?.p10_return_pct),
    worstReturnPct: evidenceNumber(metrics?.worst_return_pct),
    avgMaePct: evidenceNumber(metrics?.avg_mae_pct),
    avgMfePct: evidenceNumber(metrics?.avg_mfe_pct),
    winRatePct: evidenceNumber(metrics?.win_rate_pct),
    winCount: count(metrics?.win_count),
    profitFactor: pf != null && pf >= 0 ? pf : null,
    profitFactorLabel: formatProfitFactor({ ...metrics, sample_count: samples }),
    winRateCi95: metrics?.win_rate_ci95,
    maxDrawdownPct: evidenceNumber(metrics?.max_drawdown_pct),
    sleeveMaxDrawdownPct: evidenceNumber(metrics?.sleeve_max_drawdown_pct),
    sleeveMaxDrawdownMethod: typeof metrics?.sleeve_max_drawdown_method === "string" ? metrics.sleeve_max_drawdown_method : null,
    avgWinPct: evidenceNumber(metrics?.avg_win_pct),
    avgLossPct: evidenceNumber(metrics?.avg_loss_pct),
    payoffRatio: evidenceNumber(metrics?.payoff_ratio),
    dailyTStat: evidenceNumber(metrics?.daily_t_stat),
    exitDayCount: count(metrics?.exit_day_count),
    avgHoldingDays: evidenceNumber(metrics?.avg_holding_days),
    stabilityGrade: typeof metrics?.stability_grade === "string" && metrics.stability_grade.trim() ? metrics.stability_grade.trim() : null,
    status: typeof metrics?.status === "string" ? metrics.status : null,
  };
}

function normalizeSelections(selections) {
  return (Array.isArray(selections) ? selections : [])
    .filter((fold) => fold && count(fold.test_year ?? fold.year) != null)
    .map((fold) => ({
      year: count(fold.test_year ?? fold.year),
      selectedStrategyId: fold.selected_strategy_id || null,
      reason: fold.reason || null,
      training: fold.training ? metricsModel(fold.training) : null,
      test: fold.test || fold.test_samples != null ? metricsModel(fold.test, fold.test_samples) : null,
    }))
    .sort((left, right) => left.year - right.year);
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

export function isStressFragile(row) {
  if (!row || row.direction !== "long" || row.actionable !== true || !row.stressed) return false;
  if (row.stressed.costStressPass === false) return true;
  if (row.stressed.avgReturnPct != null && row.stressed.avgReturnPct <= 0) return true;
  if (row.stressed.profitFactor != null && row.stressed.profitFactor <= 1) return true;
  return false;
}

export function isStressThin(row) {
  if (!row || row.direction !== "long" || row.actionable !== true || !row.stressed) return false;
  if (isStressFragile(row)) return false;
  return row.stressed.avgReturnPct != null && row.stressed.avgReturnPct > 0 && row.stressed.avgReturnPct < 0.15;
}

function confirmationOrderModel(raw) {
  if (!raw || typeof raw !== "object") return null;
  const gate = raw.evidence_gate && typeof raw.evidence_gate === "object" ? raw.evidence_gate : null;
  const actionable = typeof gate?.actionable === "boolean" ? gate.actionable : null;
  const rob = raw.robustness && typeof raw.robustness === "object" ? raw.robustness : null;
  const stats = raw.execution_stats && typeof raw.execution_stats === "object" ? raw.execution_stats : {};
  const stressedPf = rob ? evidenceNumber(rob.stressed_profit_factor) : null;
  return {
    orderType: typeof raw.order_type === "string" ? raw.order_type : "buy_stop_limit",
    version: typeof raw.version === "string" ? raw.version : null,
    status: typeof raw.status === "string" ? raw.status : null,
    triggerPct: evidenceNumber(raw.trigger_pct),
    limitCapPct: evidenceNumber(raw.limit_cap_pct),
    validSessions: count(raw.valid_sessions),
    buySlippageBps: evidenceNumber(raw.buy_slippage_bps),
    stressBuySlippageBps: evidenceNumber(raw.stress_buy_slippage_bps),
    actionable,
    metrics: metricsModel(raw.metrics),
    stressed: rob ? {
      avgReturnPct: evidenceNumber(rob.stressed_avg_return_pct),
      profitFactor: stressedPf != null && stressedPf >= 0 ? stressedPf : null,
      costStressPass: typeof rob.cost_stress_pass === "boolean" ? rob.cost_stress_pass : null,
    } : null,
    executionStats: {
      totalSignals: count(stats.total_signals),
      filledSignals: count(stats.filled_signals),
      unfilledSignals: count(stats.unfilled_signals),
      fillRatePct: evidenceNumber(stats.fill_rate_pct),
      openFillSharePct: evidenceNumber(stats.open_fill_share_pct),
      intradayStopSharePct: evidenceNumber(stats.intraday_stop_share_pct),
      intradayCapLimitSharePct: evidenceNumber(stats.intraday_cap_limit_share_pct),
      evPerSignalPct: evidenceNumber(stats.ev_per_signal_pct),
      baselineOpenAvgReturnPct: evidenceNumber(stats.baseline_open_avg_return_pct),
      filledSignalsOpenAvgPct: evidenceNumber(stats.filled_signals_open_avg_pct),
      missedSignalsOpenAvgPct: evidenceNumber(stats.missed_signals_open_avg_pct),
      slip30AvgReturnPct: evidenceNumber(stats.slip30_avg_return_pct),
      slip30ProfitFactor: evidenceNumber(stats.slip30_profit_factor),
      slip30DailyTStat: evidenceNumber(stats.slip30_daily_t_stat),
    },
  };
}

function familyModel(family, gates) {
  const robustness = family?.robustness?.scope === "selected_walk_forward_test_trades" ? family.robustness : null;
  const testYears = count(robustness?.test_years);
  const positiveYears = count(robustness?.positive_test_years);
  const annualCoverageKnown = testYears > 0 && positiveYears != null && positiveYears <= testYears;
  const gate = gates?.[family.family];
  const actionable = typeof gate?.actionable === "boolean" ? gate.actionable : null;
  const stressedPf = robustness ? evidenceNumber(robustness.stressed_profit_factor) : null;
  const stressed = family.direction === "long" && robustness ? {
    avgReturnPct: evidenceNumber(robustness.stressed_avg_return_pct),
    additionalCostPct: evidenceNumber(robustness.additional_round_trip_cost_pct),
    profitFactor: stressedPf != null && stressedPf >= 0 ? stressedPf : null,
    winRatePct: evidenceNumber(robustness.stressed_win_rate_pct),
    costStressPass: typeof robustness.cost_stress_pass === "boolean" ? robustness.cost_stress_pass : null,
    profitFactorLabel: formatProfitFactor({
      sample_count: family.metrics?.sample_count,
      profit_factor: robustness.stressed_profit_factor,
      win_rate_pct: robustness.stressed_win_rate_pct,
    }),
  } : null;
  const reasonCodes = Array.isArray(gate?.reason_codes)
    ? gate.reason_codes.filter((code) => typeof code === "string" && code.trim())
    : [];
  return {
    family: family.family,
    label: strategyFamilyLabel(family.family),
    hypothesis: own(HYPOTHESES, family.family) || null,
    direction: family.direction,
    status: family.status || family.metrics?.status || null,
    // This is only the server's evidence verdict, never a permission to trade.
    actionable,
    gate: {
      actionable,
      status: actionable === true ? "pass" : actionable === false ? "fail" : "unknown",
      reasonCodes,
      reasonLabels: reasonCodes.map(formatGateReason),
      minimumSampleCount: count(gate?.minimum_sample_count),
      minimumAvgReturnPctExclusive: evidenceNumber(gate?.minimum_avg_return_pct_exclusive),
      minimumProfitFactorExclusive: evidenceNumber(gate?.minimum_profit_factor_exclusive),
    },
    metrics: metricsModel(family.metrics),
    stressed,
    confirmationOrder: confirmationOrderModel(family.confirmation_order),
    distinctStocks: count(robustness?.distinct_stocks),
    positiveYears: annualCoverageKnown ? positiveYears : null,
    testYears: annualCoverageKnown ? testYears : null,
    worstTestYearReturnPct: evidenceNumber(robustness?.worst_test_year_return_pct),
    latestTest: latestTest(family.selections),
    selections: normalizeSelections(family.selections),
    byRegime: sortRegimeRows(family.by_regime),
    exitBreakdown: normalizeExitBreakdown(family.exit_breakdown),
  };
}

function descendingKnown(left, right) {
  if (left == null) return right == null ? 0 : 1;
  if (right == null) return -1;
  return right - left;
}

function ascendingKnown(left, right) {
  if (left == null) return right == null ? 0 : 1;
  if (right == null) return -1;
  return left - right;
}

function researchComparator(sortBy) {
  const rank = (row) => {
    if (sortBy === "samples") return row.metrics.sampleCount;
    if (sortBy === "expectancy") return row.metrics.avgReturnPct;
    if (sortBy === "pf") return row.metrics.profitFactor;
    if (sortBy === "years") return row.positiveYears != null && row.testYears ? row.positiveYears / row.testYears : null;
    if (sortBy === "drawdown") return row.metrics.sleeveMaxDrawdownPct ?? row.metrics.p10ReturnPct;
    return row.stressed?.avgReturnPct;
  };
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

/** Strictly enforces server evidence_gate.actionable === true and date consistency before exposing trade levels. */
export function hasExecutableTradePlan(item, dateContext = null) {
  const values = item?.entry?.range;
  const effectiveDecision = effectiveStrategyDecision(item);
  if (
    !item
    || item.is_active_signal === false
    || item.evidence_gate?.actionable !== true
    || item.exit_alert?.triggered === true
    || !["buy_on_confirmation", "wait_pullback"].includes(effectiveDecision)
    || !Array.isArray(values)
    || values.length !== 2
  ) {
    return false;
  }
  const low = evidenceNumber(values[0]);
  const high = evidenceNumber(values[1]);
  if (low == null || high == null || low <= 0 || high <= 0 || low > high) {
    return false;
  }
  return assessStrategyDecisionDate(item, dateContext).isConsistent;
}

/** Strictly enforces both parent & confirmation OOS evidence gates, chip/exit/integrated vetoes, and date consistency. */
export function hasExecutableConfirmationOrder(item, dateContext = null) {
  const co = item?.confirmation_order;
  const effectiveDecision = effectiveStrategyDecision(item);
  if (
    !item
    || item.is_active_signal === false
    || item.evidence_gate?.actionable !== true
    || item.exit_alert?.triggered === true
    || !["buy_on_confirmation", "wait_pullback", "wait_entry_open"].includes(effectiveDecision)
    || !co
    || typeof co !== "object"
    || co.evidence_gate?.actionable !== true
  ) {
    return false;
  }
  const trigger = evidenceNumber(co.trigger_price);
  const cap = evidenceNumber(co.limit_cap_price);
  if (trigger == null || cap == null || trigger <= 0 || cap <= 0 || trigger > cap) {
    return false;
  }
  return assessStrategyDecisionDate(item, dateContext).isConsistent;
}

export function signalDirection(item) {
  const dir = item?.evidence_gate?.direction;
  if (dir === "long" || dir === "avoid") return dir;
  return item?.family === "distribution_warning" ? "avoid" : "long";
}

export function buildStockSignalMap(signals) {
  const map = new Map();
  for (const item of Array.isArray(signals) ? signals : []) {
    const id = String(item?.stock_id || "").trim();
    if (!id) continue;
    let entry = map.get(id);
    if (!entry) {
      entry = { count: 0, families: [], hasAvoidWarning: false, hasLongSignal: false, hasConflict: false };
      map.set(id, entry);
    }
    entry.count += 1;
    if (item.family && !entry.families.includes(item.family)) entry.families.push(item.family);
    const dir = signalDirection(item);
    if (dir === "avoid") entry.hasAvoidWarning = true;
    else entry.hasLongSignal = true;
    entry.hasConflict = entry.hasAvoidWarning && entry.hasLongSignal;
  }
  return map;
}

export function filterAndSortSignals(signals, options = {}) {
  const {
    bucket = "all",
    family = "",
    decision = "",
    direction = "",
    stance = "",
    chipPassedOnly = false,
    minTurnoverMillion = null,
    query = "",
    sortBy = "priority",
    dateContext = null,
  } = options;
  const list = Array.isArray(signals) ? signals : [];
  const stockMap = buildStockSignalMap(list);
  const q = String(query || "").trim().toUpperCase();
  const minTurn = evidenceNumber(minTurnoverMillion);

  const filtered = list.filter((item) => {
    if (!item || typeof item !== "object") return false;
    const actionable = item.evidence_gate?.actionable === true;
    const effDecision = effectiveStrategyDecision(item);
    if (bucket === "actionable" && !actionable) return false;
    if (bucket === "trade_plan" && !hasExecutableTradePlan(item, dateContext)) return false;
    if (bucket === "confirmation_order" && !hasExecutableConfirmationOrder(item, dateContext)) return false;
    if (bucket === "watch_open" && !(actionable && effDecision === "wait_entry_open")) return false;
    if (bucket === "chip_wait" && !(actionable && effDecision === "wait_chip_confirmation")) return false;
    if (bucket === "integrated_wait" && !(actionable && effDecision === "wait_integrated_confirmation")) return false;
    if (bucket === "avoid" && !(actionable && effDecision === "avoid_or_reduce")) return false;
    if (bucket === "research_only" && actionable) return false;
    if (bucket === "multi_family" && (stockMap.get(String(item.stock_id || "").trim())?.count || 0) < 2) return false;
    if (bucket === "exit_alert" && !item.exit_alert?.triggered) return false;

    if (family && item.family !== family) return false;
    if (decision && effDecision !== decision) return false;
    if (direction && signalDirection(item) !== direction) return false;
    if (stance && item.market_view?.stance !== stance) return false;
    if (chipPassedOnly && item.chip_confirmation?.status !== "pass") return false;
    if (minTurn != null && minTurn > 0) {
      const turn = evidenceNumber(item.technical?.median_turnover_20d_million);
      if (turn == null || turn < minTurn) return false;
    }
    if (q && !`${item.stock_id || ""} ${item.name || ""}`.toUpperCase().includes(q)) return false;
    return true;
  });

  const decisionRank = (item) => {
    const effDecision = effectiveStrategyDecision(item);
    const base = own(DECISION_PRIORITY, effDecision) ?? 8;
    return item?.evidence_gate?.actionable === true ? base : Math.max(base, 6);
  };
  const stockKey = (item) => String(item?.stock_id || "");

  return [...filtered].sort((left, right) => {
    if (sortBy === "score") {
      return descendingKnown(evidenceNumber(left.market_view?.score), evidenceNumber(right.market_view?.score))
        || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "expectancy") {
      return descendingKnown(
        evidenceNumber(left.backtest?.walk_forward_market?.avg_return_pct),
        evidenceNumber(right.backtest?.walk_forward_market?.avg_return_pct)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "pf") {
      return descendingKnown(
        evidenceNumber(left.backtest?.walk_forward_market?.profit_factor),
        evidenceNumber(right.backtest?.walk_forward_market?.profit_factor)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "day_return") {
      return descendingKnown(
        evidenceNumber(left.technical?.day_return_pct),
        evidenceNumber(right.technical?.day_return_pct)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "ma20_gap") {
      return ascendingKnown(
        evidenceNumber(left.technical?.ma20_gap_pct),
        evidenceNumber(right.technical?.ma20_gap_pct)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "volume_ratio") {
      return descendingKnown(
        evidenceNumber(left.technical?.volume_ratio),
        evidenceNumber(right.technical?.volume_ratio)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "turnover") {
      return descendingKnown(
        evidenceNumber(left.technical?.median_turnover_20d_million),
        evidenceNumber(right.technical?.median_turnover_20d_million)
      ) || stockKey(left).localeCompare(stockKey(right));
    }
    if (sortBy === "stock_id") {
      return stockKey(left).localeCompare(stockKey(right))
        || String(left.family || "").localeCompare(String(right.family || ""));
    }
    // Default "priority": executable plans -> open watch -> chip wait -> avoid -> blocked research
    return decisionRank(left) - decisionRank(right)
      || Number(right.evidence_gate?.actionable === true) - Number(left.evidence_gate?.actionable === true)
      || descendingKnown(
        evidenceNumber(left.backtest?.walk_forward_market?.avg_return_pct),
        evidenceNumber(right.backtest?.walk_forward_market?.avg_return_pct)
      )
      || descendingKnown(evidenceNumber(left.market_view?.score), evidenceNumber(right.market_view?.score))
      || stockKey(left).localeCompare(stockKey(right));
  });
}
