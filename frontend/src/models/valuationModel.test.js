import assert from "node:assert/strict";
import test from "node:test";
import {
  buildFallbackScenarios,
  computeRowPe,
  computeTtmBounds,
  isPsValuation,
  parseMetricAnchors,
  valuationFinite,
} from "./valuationModel.js";

test("valuationFinite rejects null, empty, booleans, and non-finite values without zero coercion", () => {
  for (const value of [null, undefined, "", "  ", false, true, NaN, Infinity, {}, []]) {
    assert.equal(valuationFinite(value), null);
  }
  assert.equal(valuationFinite(0), 0);
  assert.equal(valuationFinite("12.5"), 12.5);
});

test("computeTtmBounds never turns null pe_quantiles into zero price bounds", () => {
  assert.deepEqual(computeTtmBounds(5.0, [null, null, null, null, null]), []);
  assert.deepEqual(computeTtmBounds(5.0, [10, null, 15, 20, 25]), []);
  assert.deepEqual(computeTtmBounds(null, [10, 12, 15, 18, 22]), []);
  assert.deepEqual(computeTtmBounds(4.0, [10, 12, 15, 18, 22]), [40, 48, 60, 72, 88]);
});

test("parseMetricAnchors rejects null boundaries instead of turning them into zero", () => {
  assert.deepEqual(parseMetricAnchors([null, 10, 12, 14, 16, 18], null), []);
  assert.deepEqual(parseMetricAnchors(null, [8, 10, 12, 14, 16, 18]), [8, 10, 12, 14, 16, 18]);
});

test("P/S rows are never given a PE ratio and keep fallback scenarios without forecast_eps", () => {
  const psRow = {
    status: "ok_peer_ps",
    band_metric: "ps",
    valuation_method: "peer_ps",
    current_close: 45,
    forecast_eps: null,
    annual_eps_est: 2,
    price_b1: 20,
    price_b2: 30,
    price_b3: 40,
    price_b4: 50,
    price_b5: 60,
    tier: "偏高",
    anchor_values_json: "[1.0, 1.5, 2.0, 2.5, 3.0, 3.5]",
  };
  assert.equal(isPsValuation(psRow), true);
  assert.equal(computeRowPe(psRow), null);
  const scenarios = buildFallbackScenarios({ snapshot: psRow });
  assert.equal(scenarios.length, 1);
  assert.equal(scenarios[0].band_metric, "ps");
  assert.deepEqual(scenarios[0].price_bounds, [20, 30, 40, 50, 60]);
  assert.deepEqual(scenarios[0].metric_anchors, [1.0, 1.5, 2.0, 2.5, 3.0, 3.5]);
});

test("computeRowPe and computeTtmBounds reject Infinity overflow while preserving finite values", () => {
  assert.equal(computeRowPe({ current_close: 1e308, annual_eps_est: 1e-10 }), null);
  assert.deepEqual(computeTtmBounds(1e308, [10, 12, 14, 16, 18]), []);
  assert.deepEqual(computeTtmBounds(10, [10, 12, 14, 16, 1e308]), []);
  // Positive controls
  assert.equal(computeRowPe({ current_close: 1000, annual_eps_est: 50 }), 20);
  assert.deepEqual(computeTtmBounds(5, [10, 12, 14, 16, 18]), [50, 60, 70, 80, 90]);
});

