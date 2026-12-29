export function valuationFinite(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function isPsValuation(row) {
  if (!row || typeof row !== "object") return false;
  return row.band_metric === "ps" || row.status === "ok_peer_ps" || row.valuation_method === "peer_ps";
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
  if (!row || isPsValuation(row)) return null;
  const direct = valuationFinite(row.current_pe);
  if (direct !== null && direct > 0) return direct;
  const eps = valuationFinite(row.annual_eps_est ?? row.forecast_eps);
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
  const snapshot = detail?.snapshot || {};
  const bounds = [snapshot.price_b1, snapshot.price_b2, snapshot.price_b3, snapshot.price_b4, snapshot.price_b5];
  const validBounds = extractValidPriceBounds(bounds);
  const anchors = parseNumberList(snapshot.anchor_values_json);

  if (isPsValuation(snapshot)) {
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

  const forecastEps = valuationFinite(snapshot.forecast_eps);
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
