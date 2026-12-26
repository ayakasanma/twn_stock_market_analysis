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
    const volume = finite(b.volume) ?? 0;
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

export function isStrategyDecisionExecutable(decision) {
  if (!decision || decision.is_active_signal === false) return false;
  if (decision.evidence_gate?.actionable !== true) return false;
  const finalDecision = decision.final_decision || decision.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(finalDecision)) return false;
  const range = decision.entry?.range;
  return Array.isArray(range) && range.length === 2 && range.every((value) => finite(value) !== null);
}

export function isWatchlistPlanExecutable(row) {
  const validation = row?.strategy_validation;
  if (!validation || validation.is_active_signal === false) return false;
  if (validation.evidence_gate?.actionable !== true) return false;
  const decision = validation.final_decision || validation.decision;
  if (!["buy_on_confirmation", "wait_pullback"].includes(decision)) return false;
  const range = row?.suggest_buy_range;
  return Array.isArray(range) && range.length === 2 && range.every((value) => finite(value) !== null);
}

export function selectAnalysisPatternsForTimeframe(payloadPatterns, tf) {
  if (String(tf || "D").toUpperCase() !== "D") return [];
  const items = Array.isArray(payloadPatterns?.patterns) ? payloadPatterns.patterns : [];
  const patternTf = String(payloadPatterns?.tf || "D").toUpperCase();
  return patternTf === "D" ? items : [];
}
