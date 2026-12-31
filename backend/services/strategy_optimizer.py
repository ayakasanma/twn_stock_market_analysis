"""Strictly read-only nested walk-forward strategy calibration & candidate discovery engine.

Evaluates and calibrates:
  1. All 9 Strategy Lab v9 OHLCV families (`before_after`) against immutable `_base` baselines
     via structured 3D parameter grids and strict `exit_date < test_year-01-01` expanding
     walk-forward folds.
  2. `market_view_calibration`: trailing PIT `industry_relative_strength` (leave-one-out
     same-industry peer excess return with market fallback) + `trend`, `signed_volume`,
     `annual_high_proximity`, and low-`volatility` bounded simplex weight calibration.
  3. `screener_calibration`: single-pass cached in-memory perturbation grids for all 12
     non-Strategy-Lab screeners with strict `< 250` trading-day `sample_depth_warning`
     and forced `"diagnostic_only"` gate.
  4. `candidate_strategies`: 6 predeclared economically grounded Taiwan candidate strategies
     under identical nested walk-forward, equal-weight benchmark alpha, `+0.20%` cost stress,
     BH-FDR, Deflated Sharpe Ratio, L1 plateau stability, and promotion gates.
  5. `ex_dividend_sensitivity`: read-only `kline_adjusted_research` gap / 35%-quarantine and
     fixed-signal raw vs adjusted total-return OHLC return-delta & phantom stop-out audit.

Pure numpy / pandas / SQLAlchemy / Python stdlib ONLY (NO scipy / sklearn / statsmodels /
pytest; ZERO imports from scripts.*). Emits strictly valid JSON (`allow_nan=False`).
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
import ctypes
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import gc
import math
from pathlib import Path
import sys
from typing import Any, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services import pattern_ranker, strategy_lab
from backend.services.branch_classifier import (
    key_branch_stocks,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import etf_recommendations
from backend.services.pattern_detector import detect_all_rule
from backend.services.screening_engine import (
    _quarter_available_after,
    _revenue_available_after,
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.strategy_regression import (
    ROUND_TRIP_COST_PCT,
    SCREENER_STRATEGY_IDS,
    SLIPPAGE_BPS_PER_SIDE,
    STRATEGY_LAB_FAMILY_IDS,
    STRATEGY_METADATA,
    WARMUP_CALENDAR_DAYS,
    ForwardPriceIndex,
    StockPriceSeries,
    _CachedReadOnlySession,
    _ETF_STRIDE_TRIGGER_DATES,
    _GENERATE_SIGNAL_SPEC,
    _HEAVY_SCREENER_HARD_MAX_DATES,
    _HEAVY_SCREENER_STOCK_DATE_BUDGET,
    _LIGHT_SCREENER_HARD_MAX_DATES,
    _LIGHT_SCREENER_STOCK_DATE_BUDGET,
    _PATTERN_HARD_MAX_DATES,
    _PATTERN_STOCK_DATE_BUDGET,
    _SCREENER_STRIDE_TRIGGER_DATES,
    _SCREENER_WORK_TRIGGER,
    _VALUATION_ENTRY_HARD_MAX_DATES,
    _VALUATION_ENTRY_STOCK_DATE_BUDGET,
    _apply_date_budget,
    _build_pit_market_view_decisions_for_dates,
    _bulk_institutional_nets_exact_windows,
    _canonical_date_str,
    _clean_float,
    _compute_discontinuity_and_segments,
    _compute_horizon_metrics_from_codes,
    _daily_ic_and_quintiles,
    _distinct_table_dates,
    _inspect_schema,
    _parse_strict_iso_date,
    _precompute_weekly_runs,
    _py_round_array,
    _safe_int_or,
    _sanitize_json,
    _slice_precomputed_weekly_bars,
    _snapshot_sqlite_hashes,
    compute_horizon_metrics,
    compute_market_view_history,
    create_read_only_engine,
)
from backend.services.valuation_engine import TIERS as VALUATION_TIERS
from backend.services.valuation_engine import evaluate_valuation_pit


SCHEMA_VERSION = "strategy-calibration-v1"
FDR_ALPHA = 0.10
BONFERRONI_ALPHA = 0.05
DSR_MIN_PROB = 0.50
MIN_SCREENER_PROMOTION_DAYS = 250
CALIBRATION_HORIZONS: tuple[int, ...] = (1, 3, 5, 10, 15, 20, 30, 40)

SQRT_2 = math.sqrt(2.0)
SQRT_2PI = math.sqrt(2.0 * math.pi)
EULER_GAMMA = 0.5772156649015329

STRATEGY_LAB_FAMILY_NAMES: tuple[str, ...] = tuple(
    sid.split(":", 1)[1] for sid in STRATEGY_LAB_FAMILY_IDS
)

FAMILY_BASE_DEFINITION: dict[str, strategy_lab.StrategyDefinition] = {
    defn.family: defn for defn in strategy_lab.STRATEGIES if not defn.optimized
}
FAMILY_BASE_VARIANT_ID: dict[str, str] = {
    fam: defn.id for fam, defn in FAMILY_BASE_DEFINITION.items()
}


# ---------------------------------------------------------------------------
# Pure-NumPy / Stdlib Anti-Overfitting Statistical Primitives
# ---------------------------------------------------------------------------

_ACKLAM_A = (
    -39.69683028665376,
    220.9460984245205,
    -275.9285104469687,
    138.357751867269,
    -30.66479806614716,
    2.506628277459239,
)
_ACKLAM_B = (
    -54.47609879822406,
    161.5858368580409,
    -155.6989798598866,
    66.80131188771972,
    -13.28068155288572,
)
_ACKLAM_C = (
    -0.007784894002430293,
    -0.3223964580411365,
    -2.400758277161838,
    -2.549732539343734,
    4.374664141464968,
    2.938163982698783,
)
_ACKLAM_D = (
    0.007784695709041462,
    0.3224671290700398,
    2.445134137142996,
    3.754408661907416,
)


def norm_cdf(z: float) -> float:
    """Standard normal cumulative distribution function Phi(z)."""
    zf = float(z)
    if math.isnan(zf):
        raise ValueError("norm_cdf received NaN")
    if math.isinf(zf):
        return 1.0 if zf > 0.0 else 0.0
    return 0.5 * math.erfc(-zf / SQRT_2)


def norm_sf(z: float) -> float:
    """Standard normal survival function 1 - Phi(z) without cancellation."""
    zf = float(z)
    if math.isnan(zf):
        raise ValueError("norm_sf received NaN")
    if math.isinf(zf):
        return 0.0 if zf > 0.0 else 1.0
    return 0.5 * math.erfc(zf / SQRT_2)


def norm_ppf(p: float) -> float:
    """Inverse standard normal CDF Phi^{-1}(p) via Acklam (2003) + 1 Halley step (< 1e-15)."""
    pf = float(p)
    if not math.isfinite(pf) or pf <= 0.0 or pf >= 1.0:
        raise ValueError(f"norm_ppf requires 0 < p < 1, got {p!r}")
    if pf == 0.5:
        return 0.0
    if pf > 0.5:
        return -norm_ppf(1.0 - pf)

    p_low = 0.02425
    if pf < p_low:
        q = math.sqrt(-2.0 * math.log(pf))
        num = (((((_ACKLAM_C[0] * q + _ACKLAM_C[1]) * q + _ACKLAM_C[2]) * q + _ACKLAM_C[3]) * q + _ACKLAM_C[4]) * q + _ACKLAM_C[5])
        den = ((((_ACKLAM_D[0] * q + _ACKLAM_D[1]) * q + _ACKLAM_D[2]) * q + _ACKLAM_D[3]) * q + 1.0)
        x = num / den
    else:
        q = pf - 0.5
        r = q * q
        num = (((((_ACKLAM_A[0] * r + _ACKLAM_A[1]) * r + _ACKLAM_A[2]) * r + _ACKLAM_A[3]) * r + _ACKLAM_A[4]) * r + _ACKLAM_A[5]) * q
        den = (((((_ACKLAM_B[0] * r + _ACKLAM_B[1]) * r + _ACKLAM_B[2]) * r + _ACKLAM_B[3]) * r + _ACKLAM_B[4]) * r + 1.0)
        x = num / den

    # 1 Halley refinement step for machine precision when pf >= 1e-15
    if pf >= 1e-15:
        err = norm_cdf(x) - pf
        u = err * SQRT_2PI * math.exp(0.5 * x * x)
        denom = 1.0 + 0.5 * x * u
        if denom != 0.0:
            x -= u / denom
    return x


def norm_isf(q: float) -> float:
    """Inverse survival function Phi^{-1}(1 - q) avoiding (1 - tiny) cancellation."""
    qf = float(q)
    if not math.isfinite(qf) or qf <= 0.0 or qf >= 1.0:
        raise ValueError(f"norm_isf requires 0 < q < 1, got {q!r}")
    if qf <= 0.5:
        return -norm_ppf(qf)
    return norm_ppf(1.0 - qf)


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    fpmin = 1e-300
    eps = 3e-15
    maxit = 300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, maxit + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


_BOOL_TYPES = (bool, np.bool_)


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) for a > 0, b > 0, 0 <= x <= 1."""
    if isinstance(a, _BOOL_TYPES) or isinstance(b, _BOOL_TYPES) or isinstance(x, _BOOL_TYPES):
        raise ValueError("a, b, and x must be real numbers")
    a_f = float(a)
    b_f = float(b)
    x_f = float(x)
    if not (math.isfinite(a_f) and math.isfinite(b_f) and math.isfinite(x_f)):
        raise ValueError("a, b, and x must be finite")
    if a_f <= 0.0 or b_f <= 0.0:
        raise ValueError("a and b must be strictly positive")
    if x_f <= 0.0:
        return 0.0
    if x_f >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a_f + b_f)
        - math.lgamma(a_f)
        - math.lgamma(b_f)
        + a_f * math.log(x_f)
        + b_f * math.log(1.0 - x_f)
    )
    bt = 0.0 if log_bt < -745.0 else math.exp(log_bt)
    if x_f < (a_f + 1.0) / (a_f + b_f + 2.0):
        val = bt * _betacf(a_f, b_f, x_f) / a_f
    else:
        val = 1.0 - bt * _betacf(b_f, a_f, 1.0 - x_f) / b_f
    return min(1.0, max(0.0, val))


def _strict_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, _BOOL_TYPES):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _strict_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, _BOOL_TYPES):
        return None
    if isinstance(value, (int, np.integer)):
        iv = int(value)
        return iv if iv >= 0 else None
    if isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv) or fv < 0.0 or not fv.is_integer():
            return None
        return int(fv)
    try:
        s = str(value).strip()
        if not s:
            return None
        iv = int(s)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def student_t_two_sided_pvalue(t_stat: float | None, df: int) -> float | None:
    """Exact two-sided Student-t p-value 2 * P(T_df >= |t_stat|)."""
    tf = _strict_finite_float(t_stat)
    df_int = _strict_nonneg_int(df)
    if tf is None or df_int is None or df_int < 1:
        return None
    if tf == 0.0:
        return 1.0
    if df_int >= 100_000:
        return min(1.0, max(0.0, math.erfc(abs(tf) / SQRT_2)))
    v = float(df_int)
    x = v / (v + tf * tf)
    return regularized_incomplete_beta(0.5 * v, 0.5, x)


def _positive_edge_p_for_fdr(
    t_stat: float | None,
    day_count: int,
) -> tuple[float | None, float]:
    """Return (raw_two_sided_p_value, positive_edge_p_for_fdr).

    Positive-edge anti-piggyback rule: non-positive t-stat or insufficient days
    (< 2) maps to p_for_fdr = 1.0 so strongly losing strategies cannot achieve low
    BH-FDR q-values or improve the rank of positive strategies.
    """
    df = max(0, int(day_count) - 1)
    raw_p = student_t_two_sided_pvalue(t_stat, df) if df >= 1 else None
    if raw_p is None or t_stat is None or float(t_stat) <= 0.0 or day_count < 2:
        return raw_p, 1.0
    return raw_p, raw_p


def benjamini_hochberg_qvalues(
    p_values: Sequence[float | None],
    *,
    total_trials: int | None = None,
) -> list[float]:
    """Conservative Benjamini-Hochberg step-up adjusted q-values across M >= K trials."""
    k = len(p_values)
    if k == 0:
        return []
    clean_p: list[float] = []
    for p in p_values:
        if p is None or isinstance(p, _BOOL_TYPES):
            clean_p.append(1.0)
            continue
        try:
            pf = float(p)
        except (TypeError, ValueError, OverflowError):
            clean_p.append(1.0)
            continue
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            clean_p.append(1.0)
        else:
            clean_p.append(pf)

    if total_trials is None:
        m = k
    else:
        tt_parsed = _strict_nonneg_int(total_trials)
        if tt_parsed is None:
            raise ValueError(f"total_trials must be a non-negative integer, got {total_trials!r}")
        m = max(k, tt_parsed)
    order = sorted(range(k), key=lambda i: clean_p[i])
    q_sorted = [1.0] * k
    running_min = 1.0
    for pos in range(k - 1, -1, -1):
        rank = pos + 1
        p_i = clean_p[order[pos]]
        if p_i == 0.0:
            raw_q = 0.0
        else:
            try:
                raw_q = (float(m) / float(rank)) * p_i
            except OverflowError:
                raw_q = 1.0
            if not math.isfinite(raw_q):
                raw_q = 1.0
        running_min = min(running_min, raw_q, 1.0)
        q_sorted[pos] = max(0.0, running_min)
    q_out = [1.0] * k
    for pos, orig_idx in enumerate(order):
        q_out[orig_idx] = q_sorted[pos]
    return q_out


def bonferroni_t_threshold(total_trials: int, *, alpha: float = BONFERRONI_ALPHA) -> float:
    """Two-sided Bonferroni-adjusted z/t threshold Phi^{-1}(1 - alpha / (2 * M))."""
    m_parsed = _strict_nonneg_int(total_trials)
    if m_parsed is None or m_parsed < 1:
        raise ValueError(f"total_trials must be a positive integer, got {total_trials!r}")
    af = _strict_finite_float(alpha)
    if af is None or af <= 0.0 or af >= 1.0:
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    try:
        q_val = af / (2.0 * float(m_parsed))
    except OverflowError:
        q_val = 0.0
    if math.isfinite(q_val) and 0.0 < q_val < 1.0:
        return norm_isf(q_val)
    log_inv_q = math.log(2.0) + math.log(m_parsed) - math.log(af)
    return math.sqrt(max(0.0, 2.0 * log_inv_q))


def _newey_west_ic_stats(
    series: Sequence[float] | np.ndarray,
    *,
    max_lag: int = 5,
) -> tuple[float | None, float | None, float]:
    """Return (nw_t_stat, nw_ic_ir, effective_n) with Bartlett Newey-West lag adjustment.

    Clamps long-run variance >= gamma0 so negative autocorrelation never inflates
    effective sample size or t-statistics on overlapping multi-day IC series.
    """
    arr = np.asarray(series, dtype=np.float64).ravel()
    s = arr[np.isfinite(arr)]
    n = int(s.size)
    if n < 2:
        return None, None, float(n)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        mu = float(s.mean())
        e = s - mu
        gamma0 = float(np.dot(e, e)) / float(n)
        if not math.isfinite(gamma0) or gamma0 <= 1e-18:
            return None, None, float(n)
        lag_cap = min(max(0, int(max_lag)), max(0, n - 2))
        omega_sq = gamma0
        for lag in range(1, lag_cap + 1):
            w = 1.0 - float(lag) / float(lag_cap + 1)
            cov = float(np.dot(e[lag:], e[:-lag])) / float(n)
            if math.isfinite(cov):
                omega_sq += 2.0 * w * cov
        if not math.isfinite(omega_sq) or omega_sq < gamma0:
            omega_sq = gamma0
        inflation = max(1.0, omega_sq / gamma0)
        eff_n = float(n) / inflation
        nw_sd = math.sqrt(omega_sq)
        nw_ir = (mu / nw_sd) if (math.isfinite(nw_sd) and nw_sd > 1e-12) else None
        se = math.sqrt(omega_sq / float(n))
        nw_t = (mu / se) if (math.isfinite(se) and se > 1e-15) else None
    return nw_t, nw_ir, eff_n


def deflated_sharpe_probability(
    daily_returns: Sequence[float] | np.ndarray,
    *,
    total_trials: int,
    sr_var_trials: float | None = None,
    effective_sample_size: float | None = None,
) -> float:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio probability in [0, 1].

    Operates strictly in non-annualized per-active-exit-day units (matching daily
    sleeve length T and cross-trial daily Sharpe variance V_emp). Uses ddof=0 central
    moments so Pearson's inequality (k_raw - 1 >= skew^2) always guarantees a valid
    non-negative Mertens variance term. When ``effective_sample_size`` is supplied
    (e.g. Newey-West lag-adjusted effective N for overlapping multi-day IC series),
    it caps the effective observation count at ``min(T, effective_sample_size)``.
    """
    if (
        isinstance(total_trials, _BOOL_TYPES)
        or not isinstance(total_trials, (int, np.integer))
        or int(total_trials) < 1
    ):
        return 0.0
    m = int(total_trials)

    if isinstance(daily_returns, np.ndarray):
        if daily_returns.dtype == np.bool_:
            return 0.0
        if daily_returns.dtype.kind in ("i", "u", "f"):
            arr = np.asarray(daily_returns, dtype=np.float64).ravel()
        else:
            cleaned_dr: list[float] = []
            for v in daily_returns.ravel():
                fv = _strict_finite_float(v)
                if fv is not None:
                    cleaned_dr.append(fv)
            arr = np.asarray(cleaned_dr, dtype=np.float64)
    else:
        cleaned_dr = []
        for v in daily_returns:
            fv = _strict_finite_float(v)
            if fv is not None:
                cleaned_dr.append(fv)
        arr = np.asarray(cleaned_dr, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    s = arr[np.isfinite(arr)]
    t_len = int(s.size)
    if t_len <= 2:
        return 0.0
    t_eff = float(t_len)
    eff_arg = _strict_finite_float(effective_sample_size)
    if eff_arg is not None and eff_arg > 0.0:
        if eff_arg <= 2.0:
            return 0.0
        t_eff = min(t_eff, eff_arg)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        scale = float(np.max(np.abs(s)))
        if not math.isfinite(scale) or scale <= 0.0:
            return 0.0
        s_u = s / scale
        mean_u = float(s_u.mean())
        std_u = float(np.std(s_u, ddof=1))
        if not math.isfinite(std_u) or std_u <= 1e-12:
            return 0.0
        sr_hat = mean_u / std_u

        std0_u = float(np.std(s_u, ddof=0))
        if not math.isfinite(std0_u) or std0_u <= 1e-12:
            return 0.0
        z = (s_u - mean_u) / std0_u
        gamma_3 = float(np.mean(z * z * z))
        gamma_4_excess = float(np.mean(z * z * z * z)) - 3.0

    null_var = 1.0 / float(t_eff - 1.0)
    v_trial = _strict_finite_float(sr_var_trials)
    if v_trial is not None and v_trial > 0.0:
        v_use = max(v_trial, null_var)
    else:
        v_use = null_var

    if m <= 1:
        sr_star = 0.0
    else:
        try:
            m_f = float(m)
        except OverflowError:
            m_f = math.inf
        log_m = math.log(m)
        q1 = (1.0 / m_f) if math.isfinite(m_f) else 0.0
        q2 = (
            1.0 / (m_f * math.e)
            if (math.isfinite(m_f) and math.isfinite(m_f * math.e))
            else 0.0
        )
        z1 = norm_isf(q1) if (math.isfinite(q1) and 0.0 < q1 < 1.0) else math.sqrt(max(0.0, 2.0 * log_m))
        z2 = norm_isf(q2) if (math.isfinite(q2) and 0.0 < q2 < 1.0) else math.sqrt(max(0.0, 2.0 * (log_m + 1.0)))
        term1 = (1.0 - EULER_GAMMA) * z1
        term2 = EULER_GAMMA * z2
        sr_star = math.sqrt(v_use) * (term1 + term2)

    denom_num = 1.0 - gamma_3 * sr_hat + ((gamma_4_excess + 2.0) / 4.0) * (sr_hat * sr_hat)
    if not math.isfinite(denom_num) or denom_num <= 1e-12:
        return 0.0
    se = math.sqrt(denom_num / float(t_eff - 1.0))
    if not math.isfinite(se) or se <= 1e-15:
        return 0.0
    prob = norm_cdf((sr_hat - sr_star) / se)
    return min(1.0, max(0.0, prob))


def _metric_avg_return(metric: dict[str, Any] | None) -> float | None:
    if not isinstance(metric, dict):
        return None
    v = metric.get("avg_net_return_pct")
    if v is None:
        v = metric.get("avg_return_pct")
    if v is None or isinstance(v, _BOOL_TYPES):
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _metric_pf_passes(metric: dict[str, Any]) -> bool:
    if not isinstance(metric, dict):
        return False
    pf = metric.get("profit_factor")
    if pf is not None:
        if isinstance(pf, _BOOL_TYPES):
            return False
        try:
            fv = float(pf)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(fv) and fv > 1.0
    wr = metric.get("win_rate_pct")
    if wr is not None and not isinstance(wr, _BOOL_TYPES):
        try:
            wf = float(wr)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(wf) and wf == 100.0
    return False


def compute_plateau_stability(
    grid_metrics: dict[tuple[int, ...], dict[str, Any]],
    selected_coord: tuple[int, ...] | None,
    *,
    direction: str = "long",
    min_sample: int = 30,
    min_pass_ratio: float = 0.50,
    retention_floor_ratio: float = 0.50,
) -> dict[str, Any]:
    """Evaluate L1-neighbor parameter-neighborhood plateau stability around selected_coord."""
    min_sample_v = _strict_nonneg_int(min_sample)
    min_pass_v = _strict_finite_float(min_pass_ratio)
    ret_floor_v = _strict_finite_float(retention_floor_ratio)
    params_valid = (
        min_sample_v is not None
        and min_pass_v is not None
        and 0.0 <= min_pass_v <= 1.0
        and ret_floor_v is not None
        and ret_floor_v >= 0.0
    )
    min_pass_out = _clean_float(min_pass_v, 6) if min_pass_v is not None else None
    ret_floor_out = _clean_float(ret_floor_v, 6) if ret_floor_v is not None else None

    def _is_valid_coord(coord_val: Any) -> bool:
        return isinstance(coord_val, tuple) and len(coord_val) > 0 and all(
            isinstance(x, (int, np.integer)) and not isinstance(x, _BOOL_TYPES)
            for x in coord_val
        )

    def _empty_plateau(coord_out: list[int] | None) -> dict[str, Any]:
        return {
            "center_config_id": None,
            "center_coord": coord_out,
            "neighbors_evaluated": 0,
            "neighbors_passed": 0,
            "neighbor_pass_ratio": 0.0,
            "neighbor_pass_rate": 0.0,
            "is_stable_plateau": False,
            "is_stable": False,
            "min_pass_ratio": min_pass_out,
            "retention_floor_ratio": ret_floor_out,
            "neighbor_avg_net_return_pct": None,
            "neighbors": [],
        }

    if (
        not isinstance(grid_metrics, dict)
        or not _is_valid_coord(selected_coord)
        or selected_coord not in grid_metrics
    ):
        return _empty_plateau(
            [int(x) for x in selected_coord] if _is_valid_coord(selected_coord) else None
        )

    center = grid_metrics[selected_coord]
    if not isinstance(center, dict):
        return _empty_plateau([int(x) for x in selected_coord])
    mu_star = _metric_avg_return(center)
    center_cid = center.get("config_id")
    ndim = len(selected_coord)

    neighbors_out: list[dict[str, Any]] = []
    passed = 0
    nb_returns: list[float] = []

    valid_items = [
        (coord, nb_metric)
        for coord, nb_metric in grid_metrics.items()
        if _is_valid_coord(coord) and len(coord) == ndim
    ]
    valid_items.sort(key=lambda item: item[0])
    for coord, nb_metric in valid_items:
        l1_dist = sum(abs(int(a) - int(b)) for a, b in zip(coord, selected_coord))
        if l1_dist != 1:
            continue
        nb_dict = nb_metric if isinstance(nb_metric, dict) else {}
        sc_parsed = _strict_nonneg_int(nb_dict.get("sample_count"))
        sc = sc_parsed if sc_parsed is not None else 0
        avg_r = _metric_avg_return(nb_dict)
        if avg_r is not None:
            nb_returns.append(avg_r)
        pf_ok = _metric_pf_passes(nb_dict)
        stress_ok = (direction == "avoid") or (nb_dict.get("stress_pass") is True)
        ret_floor_ok = (
            params_valid
            and ret_floor_v is not None
            and mu_star is not None
            and mu_star > 0.0
            and avg_r is not None
            and avg_r >= ret_floor_v * mu_star
        )
        nb_pass = bool(
            params_valid
            and sc_parsed is not None
            and min_sample_v is not None
            and sc_parsed >= min_sample_v
            and avg_r is not None
            and avg_r > 0.0
            and pf_ok
            and stress_ok
            and ret_floor_ok
        )
        if nb_pass:
            passed += 1
        nb_pf_raw = _strict_finite_float(nb_dict.get("profit_factor"))
        neighbors_out.append(
            {
                "config_id": nb_dict.get("config_id"),
                "coord": list(coord),
                "sample_count": sc,
                "avg_net_return_pct": _clean_float(avg_r, 3),
                "profit_factor": _clean_float(nb_pf_raw, 3),
                "stress_pass": nb_dict.get("stress_pass"),
                "passed": nb_pass,
            }
        )

    evaluated = len(neighbors_out)
    ratio = (float(passed) / float(evaluated)) if evaluated > 0 else 0.0
    is_stable = bool(
        params_valid
        and min_pass_v is not None
        and evaluated >= 1
        and ratio >= min_pass_v
        and mu_star is not None
        and mu_star > 0.0
    )
    if nb_returns:
        nb_arr = np.asarray(nb_returns, dtype=np.float64)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            nb_mean_val = float(nb_arr.mean())
            if not math.isfinite(nb_mean_val):
                nb_mean_val = float((nb_arr / float(nb_arr.size)).sum())
        nb_mean: float | None = nb_mean_val if math.isfinite(nb_mean_val) else None
    else:
        nb_mean = None

    pass_ratio_clean = _clean_float(ratio, 4) if evaluated > 0 else 0.0
    return {
        "center_config_id": center_cid,
        "center_coord": list(selected_coord),
        "neighbors_evaluated": evaluated,
        "neighbors_passed": passed,
        "neighbor_pass_ratio": pass_ratio_clean,
        "neighbor_pass_rate": pass_ratio_clean,
        "is_stable_plateau": is_stable,
        "is_stable": is_stable,
        "min_pass_ratio": min_pass_out,
        "retention_floor_ratio": ret_floor_out,
        "neighbor_avg_net_return_pct": _clean_float(nb_mean, 3),
        "neighbors": neighbors_out,
    }


def evaluate_promotion_gate(
    oos_metrics: dict[str, Any],
    *,
    baseline_metrics: dict[str, Any] | None = None,
    direction: str = "long",
    fdr_q_value: float | None = None,
    deflated_sharpe_prob: float | None = None,
    plateau_stability: dict[str, Any] | None = None,
    evaluated_trading_days: int | None = None,
    require_250_days: bool = False,
    require_two_years: bool = True,
    fdr_alpha: float = FDR_ALPHA,
    dsr_min_prob: float = DSR_MIN_PROB,
    bonferroni_t_threshold_val: float | None = None,
    require_bonferroni_t: bool = False,
) -> tuple[str, list[str]]:
    """Strict 3-way promotion gate: {'promote', 'retain_baseline', 'diagnostic_only'}."""
    metrics_dict = oos_metrics if isinstance(oos_metrics, dict) else {}
    diag_reasons: list[str] = []
    eval_days = _strict_nonneg_int(evaluated_trading_days)
    if require_250_days and (eval_days is None or eval_days < MIN_SCREENER_PROMOTION_DAYS):
        diag_reasons.append("sample_depth_below_250_trading_days")
    sample_count = _strict_nonneg_int(metrics_dict.get("sample_count"))
    if metrics_dict.get("status") != "ready" or sample_count is None or sample_count < 30:
        diag_reasons.append("oos_sample_insufficient")
    years_tested = _strict_nonneg_int(metrics_dict.get("years_tested"))
    if require_two_years and (years_tested is None or years_tested < 2):
        diag_reasons.append("oos_years_insufficient")
    exit_day_count = _strict_nonneg_int(metrics_dict.get("exit_day_count"))
    if exit_day_count is None or exit_day_count < 20:
        diag_reasons.append("oos_exit_days_insufficient")

    if diag_reasons:
        return "diagnostic_only", diag_reasons

    reasons: list[str] = []
    avg_net = _metric_avg_return(metrics_dict)
    if avg_net is None or avg_net <= 0.0:
        reasons.append("oos_net_expectancy_not_positive")

    if not _metric_pf_passes(metrics_dict):
        reasons.append("oos_profit_factor_not_above_one")

    if direction != "avoid" and metrics_dict.get("stress_pass") is not True:
        reasons.append("cost_stress_failed")

    excess_ret = _strict_finite_float(metrics_dict.get("excess_return_pct"))
    if excess_ret is None or excess_ret <= 0.0:
        reasons.append("benchmark_alpha_not_positive")

    raw_pos_years = metrics_dict.get("positive_years")
    pos_years = _strict_nonneg_int(raw_pos_years)
    if (
        (
            years_tested is not None
            and years_tested > 0
            and (
                pos_years is None
                or pos_years > years_tested
                or (float(pos_years) / float(years_tested)) < 0.50
            )
        )
        or (raw_pos_years is not None and pos_years is None)
        or (years_tested is not None and pos_years is not None and pos_years > years_tested)
    ):
        reasons.append("multi_year_consistency_failed")

    if isinstance(baseline_metrics, dict):
        raw_base_sc = baseline_metrics.get("sample_count")
        base_sc = _strict_nonneg_int(raw_base_sc)
        if raw_base_sc is not None and base_sc is None:
            reasons.append("does_not_beat_baseline")
        elif base_sc is not None and base_sc >= 30:
            base_avg = _metric_avg_return(baseline_metrics)
            if avg_net is None or base_avg is None or avg_net <= base_avg:
                reasons.append("does_not_beat_baseline")

    fdr_q = _strict_finite_float(fdr_q_value)
    fdr_a = _strict_finite_float(fdr_alpha)
    if (
        fdr_q is None
        or fdr_a is None
        or fdr_q < 0.0
        or fdr_q > 1.0
        or fdr_a <= 0.0
        or fdr_a > 1.0
        or fdr_q > fdr_a
    ):
        reasons.append("fdr_q_value_above_alpha")

    dsr_p = _strict_finite_float(deflated_sharpe_prob)
    dsr_min = _strict_finite_float(dsr_min_prob)
    if (
        dsr_p is None
        or dsr_min is None
        or dsr_p < 0.0
        or dsr_p > 1.0
        or dsr_min < 0.0
        or dsr_min > 1.0
        or dsr_p < dsr_min
    ):
        reasons.append("deflated_sharpe_below_threshold")

    if require_bonferroni_t:
        bonf_val = _strict_finite_float(bonferroni_t_threshold_val)
        t_val = _strict_finite_float(metrics_dict.get("daily_t_stat"))
        if bonf_val is None or bonf_val < 0.0 or t_val is None or t_val < bonf_val:
            reasons.append("daily_t_stat_below_bonferroni_threshold")

    if not isinstance(plateau_stability, dict) or plateau_stability.get("is_stable_plateau") is not True:
        reasons.append("unstable_parameter_plateau")

    if reasons:
        return "retain_baseline", reasons
    return "promote", []


# ---------------------------------------------------------------------------
# Precomputed Kline Context & Vectorized Grid Trade Simulator
# ---------------------------------------------------------------------------


@dataclass
class PrecomputedKlineContext:
    n_rows: int
    stock_codes: np.ndarray            # int32 (0..n_stocks-1)
    unique_stocks: list[str]
    date_codes: np.ndarray             # int32 (0..n_dates-1)
    unique_dates_iso: list[str]        # sorted unique YYYY-MM-DD
    years: np.ndarray                  # int32
    date_ordinals: np.ndarray          # int32
    raw_open: np.ndarray               # float64
    raw_high: np.ndarray               # float64
    raw_low: np.ndarray                # float64
    raw_close: np.ndarray              # float64
    raw_vol: np.ndarray                # float64
    raw_disc: np.ndarray               # bool
    raw_seg: np.ndarray                # int32
    eval_open: np.ndarray              # float64
    eval_high: np.ndarray              # float64
    eval_low: np.ndarray               # float64
    eval_close: np.ndarray             # float64
    eval_disc: np.ndarray              # bool
    eval_seg: np.ndarray               # int32
    bar_is_entry_limit_up: np.ndarray  # bool (aligned to signal bar i -> checks i+1)
    bar_is_exit_limit_down: np.ndarray # bool (aligned to exit bar j -> checks j vs j-1)
    bench_by_h_code: dict[int, np.ndarray]  # horizon -> float64 array indexed by date_code
    eval_bar_is_entry_limit_up: np.ndarray | None = None
    eval_bar_is_exit_limit_down: np.ndarray | None = None


@dataclass
class GridTradeBundle:
    config_id: str
    coord: tuple[int, ...]
    direction: str
    primary_horizon: int
    exit_policy: str
    stop_pct: float
    target_pct: float
    cooldown_days: int
    params: dict[str, Any]
    signal_row_idx: np.ndarray      # int32
    exit_row_idx: np.ndarray        # int32
    signal_date_codes: np.ndarray   # int32
    exit_date_codes: np.ndarray     # int32
    stock_codes: np.ndarray         # int32
    years: np.ndarray               # int32
    net_returns: np.ndarray         # float64
    gross_returns: np.ndarray       # float64
    holding_bars: np.ndarray        # int32
    exit_limit_down: np.ndarray     # bool
    skipped_counts: dict[str, int]


def _compute_limit_masks(
    stock_codes: np.ndarray,
    o_arr: np.ndarray,
    h_arr: np.ndarray,
    l_arr: np.ndarray,
    c_arr: np.ndarray,
    seg_arr: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Precompute segment-continuous entry limit-up and exit limit-down masks."""
    n_rows = int(stock_codes.size)
    lim_up = np.zeros(n_rows, dtype=bool)
    lim_dn = np.zeros(n_rows, dtype=bool)
    if n_rows > 1:
        same_cont = (stock_codes[:-1] == stock_codes[1:]) & (seg_arr[:-1] == seg_arr[1:])
        o_n = o_arr[1:]
        h_n = h_arr[1:]
        l_n = l_arr[1:]
        c_p = c_arr[:-1]
        c_j = c_arr[1:]
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            lim_up[:-1] = (
                same_cont
                & np.isfinite(o_n)
                & np.isfinite(c_p)
                & (c_p > 0.0)
                & (_py_round_array(o_n, 8) >= c_p * 1.095)
                & (h_n == l_n)
            )
            lim_dn[1:] = (
                same_cont
                & np.isfinite(o_n)
                & np.isfinite(c_j)
                & np.isfinite(c_p)
                & (c_p > 0.0)
                & (_py_round_array(o_n, 8) <= c_p * 0.905)
                & (_py_round_array(c_j, 8) <= c_p * 0.905)
                & (h_n == l_n)
            )
    return lim_up, lim_dn


def build_kline_context(
    features: pd.DataFrame,
    price_index: ForwardPriceIndex | None = None,
    *,
    daily_bench_by_h: dict[int, dict[str, float]] | None = None,
    use_adjusted: bool = False,
) -> PrecomputedKlineContext:
    """Build compact zero-copy NumPy arrays aligned 1-to-1 with features rows."""
    n_rows = len(features)
    if n_rows == 0:
        empty_i32 = np.empty(0, dtype=np.int32)
        empty_f64 = np.empty(0, dtype=np.float64)
        empty_b = np.empty(0, dtype=bool)
        return PrecomputedKlineContext(
            n_rows=0,
            stock_codes=empty_i32,
            unique_stocks=[],
            date_codes=empty_i32,
            unique_dates_iso=[],
            years=empty_i32,
            date_ordinals=empty_i32,
            raw_open=empty_f64,
            raw_high=empty_f64,
            raw_low=empty_f64,
            raw_close=empty_f64,
            raw_vol=empty_f64,
            raw_disc=empty_b,
            raw_seg=empty_i32,
            eval_open=empty_f64,
            eval_high=empty_f64,
            eval_low=empty_f64,
            eval_close=empty_f64,
            eval_disc=empty_b,
            eval_seg=empty_i32,
            bar_is_entry_limit_up=empty_b,
            bar_is_exit_limit_down=empty_b,
            bench_by_h_code={},
            eval_bar_is_entry_limit_up=empty_b,
            eval_bar_is_exit_limit_down=empty_b,
        )

    sids_arr = features["stock_id"].astype(str).to_numpy()
    stock_changed = np.empty(n_rows, dtype=bool)
    stock_changed[0] = True
    if n_rows > 1:
        stock_changed[1:] = sids_arr[1:] != sids_arr[:-1]
    stock_starts = np.flatnonzero(stock_changed)
    stock_ends = np.append(stock_starts[1:], n_rows)
    unique_stocks = [str(sids_arr[s]) for s in stock_starts]
    stock_codes = np.repeat(np.arange(len(unique_stocks), dtype=np.int32), stock_ends - stock_starts)

    # Date strings, codes, years, ordinals (zero 4.49M-string strftime allocation)
    dt_d = pd.to_datetime(features["date"]).to_numpy(dtype="datetime64[D]")
    uniq_d, date_codes_u = np.unique(dt_d, return_inverse=True)
    date_codes = date_codes_u.astype(np.int32, copy=False)
    unique_dates_iso = [str(x) for x in uniq_d]
    date_to_code = {d_s: idx for idx, d_s in enumerate(unique_dates_iso)}
    n_u_dates = len(unique_dates_iso)
    years_by_code = np.fromiter(
        (int(d_s[:4]) for d_s in unique_dates_iso),
        dtype=np.int32,
        count=n_u_dates,
    )
    years = years_by_code[date_codes]
    ord_by_code = np.fromiter(
        (date.fromisoformat(d_s).toordinal() for d_s in unique_dates_iso),
        dtype=np.int32,
        count=n_u_dates,
    )
    date_ordinals = ord_by_code[date_codes]

    raw_open = features["open"].to_numpy(dtype=np.float64, copy=False)
    raw_high = features["high"].to_numpy(dtype=np.float64, copy=False)
    raw_low = features["low"].to_numpy(dtype=np.float64, copy=False)
    raw_close = features["close"].to_numpy(dtype=np.float64, copy=False)
    raw_vol = features["volume"].to_numpy(dtype=np.float64, copy=False)
    raw_disc = (
        features["research_discontinuity"].fillna(False).to_numpy(dtype=bool, copy=False)
        if "research_discontinuity" in features.columns
        else np.zeros(n_rows, dtype=bool)
    )
    raw_seg = (
        features["research_segment_id"].fillna(0).to_numpy(dtype=np.int32, copy=False)
        if "research_segment_id" in features.columns
        else np.zeros(n_rows, dtype=np.int32)
    )

    eval_open = raw_open
    eval_high = raw_high
    eval_low = raw_low
    eval_close = raw_close
    eval_disc = raw_disc
    eval_seg = raw_seg

    if use_adjusted and price_index is not None:
        eval_open = raw_open.copy()
        eval_high = raw_high.copy()
        eval_low = raw_low.copy()
        eval_close = raw_close.copy()
        eval_disc = raw_disc.copy()
        eval_seg = raw_seg.copy()
        for sid, gs, ge in zip(unique_stocks, stock_starts, stock_ends):
            ser = price_index.get(sid)
            if ser is None or not ser.adjusted_applied:
                continue
            g_len = ge - gs
            if (
                len(ser.dates) == g_len
                and ser.dates[0] == unique_dates_iso[int(date_codes[gs])]
                and ser.dates[-1] == unique_dates_iso[int(date_codes[ge - 1])]
            ):
                eval_open[gs:ge] = ser.eval_opens
                eval_high[gs:ge] = ser.eval_highs
                eval_low[gs:ge] = ser.eval_lows
                eval_close[gs:ge] = ser.eval_closes
                eval_disc[gs:ge] = ser.eval_discontinuity
                eval_seg[gs:ge] = ser.eval_segment_id
            else:
                for pos in range(gs, ge):
                    idx_s = ser.date_to_idx.get(unique_dates_iso[int(date_codes[pos])])
                    if idx_s is not None:
                        eval_open[pos] = ser.eval_opens[idx_s]
                        eval_high[pos] = ser.eval_highs[idx_s]
                        eval_low[pos] = ser.eval_lows[idx_s]
                        eval_close[pos] = ser.eval_closes[idx_s]
                        eval_disc[pos] = ser.eval_discontinuity[idx_s]
                        eval_seg[pos] = ser.eval_segment_id[idx_s]

    bar_is_entry_limit_up, bar_is_exit_limit_down = _compute_limit_masks(
        stock_codes, raw_open, raw_high, raw_low, raw_close, raw_seg
    )
    if use_adjusted and price_index is not None:
        eval_bar_is_entry_limit_up, eval_bar_is_exit_limit_down = _compute_limit_masks(
            stock_codes, eval_open, eval_high, eval_low, eval_close, eval_seg
        )
    else:
        eval_bar_is_entry_limit_up = bar_is_entry_limit_up
        eval_bar_is_exit_limit_down = bar_is_exit_limit_down

    bench_by_h_code: dict[int, np.ndarray] = {}
    if daily_bench_by_h:
        n_dates = len(unique_dates_iso)
        for h, dmap in daily_bench_by_h.items():
            b_arr = np.full(n_dates, np.nan, dtype=np.float64)
            for d_s, val in dmap.items():
                ci = date_to_code.get(d_s)
                if ci is not None and val is not None and math.isfinite(float(val)):
                    b_arr[ci] = float(val)
            bench_by_h_code[int(h)] = b_arr

    return PrecomputedKlineContext(
        n_rows=n_rows,
        stock_codes=stock_codes,
        unique_stocks=unique_stocks,
        date_codes=date_codes,
        unique_dates_iso=unique_dates_iso,
        years=years,
        date_ordinals=date_ordinals,
        raw_open=raw_open,
        raw_high=raw_high,
        raw_low=raw_low,
        raw_close=raw_close,
        raw_vol=raw_vol,
        raw_disc=raw_disc,
        raw_seg=raw_seg,
        eval_open=eval_open,
        eval_high=eval_high,
        eval_low=eval_low,
        eval_close=eval_close,
        eval_disc=eval_disc,
        eval_seg=eval_seg,
        bar_is_entry_limit_up=bar_is_entry_limit_up,
        bar_is_exit_limit_down=bar_is_exit_limit_down,
        bench_by_h_code=bench_by_h_code,
        eval_bar_is_entry_limit_up=eval_bar_is_entry_limit_up,
        eval_bar_is_exit_limit_down=eval_bar_is_exit_limit_down,
    )


# ---------------------------------------------------------------------------
# Low-Memory Streaming Kline Loaders, Adjusted Overlays & Ctx Benchmark
# ---------------------------------------------------------------------------

_LIBC_HANDLE: Any = None
_LIBC_LOADED: bool = False
_EPOCH_ORDINAL = 719163  # date(1970, 1, 1).toordinal()
_MIN_NS_ORDINAL = date(1677, 9, 23).toordinal()  # 612413 (safe lower bound for datetime64[ns] -> datetime64[D])
_MAX_NS_ORDINAL = date(2262, 4, 10).toordinal()  # 825913 (safe upper bound for datetime64[ns] -> datetime64[D])
_NS_PER_DAY = 86_400_000_000_000
_DATE_CACHE_MISS = object()


def _malloc_trim() -> None:
    """Fail-soft glibc heap trim returning freed arenas back to the OS."""
    global _LIBC_HANDLE, _LIBC_LOADED
    try:
        if not _LIBC_LOADED:
            _LIBC_LOADED = True
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim.argtypes = [ctypes.c_size_t]
            libc.malloc_trim.restype = ctypes.c_int
            _LIBC_HANDLE = libc
        if _LIBC_HANDLE is not None:
            _LIBC_HANDLE.malloc_trim(0)
    except Exception:
        pass


def _is_four_digit_sid(sid: str) -> bool:
    return len(sid) == 4 and sid.isascii() and sid.isdigit()


def _load_equity_sids_from_stock_basic(
    db: Session,
    existing_tables: set[str],
) -> set[str]:
    if "stock_basic" not in existing_tables:
        return set()
    eq_rows = db.execute(
        text(
            """
            SELECT stock_id FROM stock_basic
            WHERE LENGTH(stock_id) = 4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'
            """
        )
    ).fetchall()
    return {sys.intern(str(r[0])) for r in eq_rows if r and r[0]}


def _parse_cached_kline_date(
    d_raw: Any,
    cache: dict[Any, tuple[str, int, int] | None],
) -> tuple[str, int, int] | None:
    hit = cache.get(d_raw, _DATE_CACHE_MISS)
    if hit is not _DATE_CACHE_MISS:
        return hit  # type: ignore[return-value]
    cd = _canonical_date_str(d_raw)
    if cd is None:
        cache[d_raw] = None
        return None
    try:
        d_ord = date.fromisoformat(cd).toordinal()
    except (ValueError, OverflowError):
        cache[d_raw] = None
        return None
    if d_ord < _MIN_NS_ORDINAL or d_ord > _MAX_NS_ORDINAL:
        cache[d_raw] = None
        return None
    val = (sys.intern(cd), d_ord, (d_ord - _EPOCH_ORDINAL) * _NS_PER_DAY)
    cache[d_raw] = val
    return val


def _apply_streamed_adjusted_to_price_index(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    price_index: ForwardPriceIndex,
    *,
    load_start_iso: str,
    as_of_iso: str,
) -> bool:
    """Stream kline_adjusted_research via fetchmany(50_000) directly onto price_index.

    Enforces strict complete-per-stock coverage (matching M1): a stock switches to
    adjusted prices ONLY when every valid kline row of that stock has a finite
    positive adj_close, NEVER splicing partial coverage.
    """
    if (
        not price_index.series_by_stock
        or "kline_adjusted_research" not in existing_tables
        or not ({"stock_id", "date", "adj_close"} <= table_columns.get("kline_adjusted_research", set()))
    ):
        return False

    series_map = price_index.series_by_stock
    factors_by_sid: dict[str, np.ndarray] = {
        sid: np.full(len(ser.dates), np.nan, dtype=np.float64)
        for sid, ser in series_map.items()
    }

    result = db.execute(
        text(
            """
            SELECT stock_id, date, adj_close
            FROM kline_adjusted_research
            WHERE date BETWEEN :sd AND :ed
              AND adj_close IS NOT NULL AND adj_close > 0
            """
        ),
        {"sd": load_start_iso, "ed": as_of_iso},
    )
    any_valid_adj = False
    try:
        ser_get = series_map.get
        fac_get = factors_by_sid.get
        last_sid: str | None = None
        last_d2i: dict[str, int] | None = None
        last_f: np.ndarray | None = None
        last_c: np.ndarray | None = None
        while True:
            batch = result.fetchmany(50_000)
            if not batch:
                break
            for r in batch:
                if not r or not r[0] or r[1] is None or r[2] is None or isinstance(r[2], _BOOL_TYPES):
                    continue
                try:
                    ac = float(r[2])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ac) or ac <= 0.0:
                    continue
                sid = str(r[0])
                if sid != last_sid:
                    last_sid = sid
                    ser = ser_get(sid)
                    if ser is None:
                        last_d2i = None
                        last_f = None
                        last_c = None
                    else:
                        last_d2i = ser.date_to_idx
                        last_f = fac_get(sid)
                        last_c = ser.closes
                if last_d2i is None or last_f is None or last_c is None:
                    continue
                r1 = r[1]
                idx = last_d2i.get(r1) if isinstance(r1, str) else None
                if idx is None:
                    cd = _canonical_date_str(r1)
                    if cd is None:
                        continue
                    idx = last_d2i.get(cd)
                    if idx is None:
                        continue
                rc_val = float(last_c[idx])
                if math.isfinite(rc_val) and rc_val > 0.0:
                    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                        fac_val = float(ac / rc_val)
                    if math.isfinite(fac_val) and fac_val > 0.0:
                        last_f[idx] = fac_val
                        any_valid_adj = True
    finally:
        result.close()

    if not any_valid_adj:
        factors_by_sid.clear()
        return False

    adjusted_stocks = 0
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        for sid, ser in series_map.items():
            f = factors_by_sid.pop(sid, None)
            if f is not None and f.size > 0 and bool(np.isfinite(f).all() and (f > 0.0).all()):
                eval_o = ser.opens * f
                eval_h = ser.highs * f
                eval_l = ser.lows * f
                eval_c = ser.closes * f
                if not (
                    bool(np.isfinite(eval_o).all())
                    and bool(np.isfinite(eval_h).all())
                    and bool(np.isfinite(eval_l).all())
                    and bool(np.isfinite(eval_c).all())
                    and bool((eval_o > 0.0).all())
                    and bool((eval_h > 0.0).all())
                    and bool((eval_l > 0.0).all())
                    and bool((eval_c > 0.0).all())
                ):
                    continue
                eval_disc, eval_seg = _compute_discontinuity_and_segments(ser.date_ordinals, eval_c)
                ser.eval_opens = eval_o
                ser.eval_highs = eval_h
                ser.eval_lows = eval_l
                ser.eval_closes = eval_c
                ser.eval_discontinuity = eval_disc
                ser.eval_segment_id = eval_seg
                ser.adjusted_applied = True
                adjusted_stocks += 1
    factors_by_sid.clear()
    return adjusted_stocks > 0


def _stream_price_index(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    *,
    as_of_d: date,
    equity_sids: set[str],
    include_adjusted: bool,
) -> tuple[ForwardPriceIndex, set[str], bool]:
    """Stream kline_technical via fetchmany(100_000) directly into ForwardPriceIndex.

    Never materializes .fetchall() tuple lists, never builds an intermediate 4.49M-row
    DataFrame, and never calls M1's _load_adjusted_research_map.
    """
    if "kline_technical" not in existing_tables:
        return ForwardPriceIndex({}), equity_sids, False

    load_start = as_of_d - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)
    load_start_iso = load_start.isoformat()
    as_of_iso = as_of_d.isoformat()

    series_by_stock: dict[str, StockPriceSeries] = {}
    date_cache: dict[Any, tuple[str, int, int] | None] = {}
    sid_intern: dict[Any, str] = {}

    def _flush_stock(
        sid: str,
        b_dates: list[str],
        b_ords: list[int],
        b_o: list[float],
        b_h: list[float],
        b_l: list[float],
        b_c: list[float],
        b_v: list[float],
        strict_inc: bool,
    ) -> None:
        if not b_dates:
            return
        prev_ser = series_by_stock.get(sid)
        if prev_ser is not None:
            b_dates = prev_ser.dates + b_dates
            b_ords = prev_ser.date_ordinals.tolist() + b_ords
            b_o = prev_ser.opens.tolist() + b_o
            b_h = prev_ser.highs.tolist() + b_h
            b_l = prev_ser.lows.tolist() + b_l
            b_c = prev_ser.closes.tolist() + b_c
            b_v = prev_ser.volumes.tolist() + b_v
            strict_inc = False

        if not strict_inc:
            order = sorted(range(len(b_dates)), key=b_dates.__getitem__)
            keep: list[int] = []
            n_ord = len(order)
            for pos_i, idx_o in enumerate(order):
                if pos_i + 1 == n_ord or b_dates[order[pos_i + 1]] != b_dates[idx_o]:
                    keep.append(idx_o)
            d_list = [b_dates[i] for i in keep]
            ords = np.asarray([b_ords[i] for i in keep], dtype=np.int32)
            o_arr = np.asarray([b_o[i] for i in keep], dtype=np.float64)
            h_arr = np.asarray([b_h[i] for i in keep], dtype=np.float64)
            l_arr = np.asarray([b_l[i] for i in keep], dtype=np.float64)
            c_arr = np.asarray([b_c[i] for i in keep], dtype=np.float64)
            v_arr = np.asarray([b_v[i] for i in keep], dtype=np.float64)
        else:
            d_list = list(b_dates)
            ords = np.asarray(b_ords, dtype=np.int32)
            o_arr = np.asarray(b_o, dtype=np.float64)
            h_arr = np.asarray(b_h, dtype=np.float64)
            l_arr = np.asarray(b_l, dtype=np.float64)
            c_arr = np.asarray(b_c, dtype=np.float64)
            v_arr = np.asarray(b_v, dtype=np.float64)

        d_to_idx = {d_s: idx for idx, d_s in enumerate(d_list)}
        disc, seg = _compute_discontinuity_and_segments(ords, c_arr)
        series_by_stock[sid] = StockPriceSeries(
            stock_id=sid,
            dates=d_list,
            date_to_idx=d_to_idx,
            date_ordinals=ords,
            opens=o_arr,
            highs=h_arr,
            lows=l_arr,
            closes=c_arr,
            volumes=v_arr,
            eval_opens=o_arr,
            eval_highs=h_arr,
            eval_lows=l_arr,
            eval_closes=c_arr,
            discontinuity=disc,
            segment_id=seg,
            eval_discontinuity=disc,
            eval_segment_id=seg,
            adjusted_applied=False,
        )

    result = db.execute(
        text(
            """
            SELECT stock_id, date, open, high, low, close, volume
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY stock_id, date
            """
        ),
        {"sd": load_start_iso, "ed": as_of_iso},
    )
    try:
        cur_sid: str | None = None
        cur_strict_inc = True
        cur_last_ord = -1
        b_dates: list[str] = []
        b_ords: list[int] = []
        b_o: list[float] = []
        b_h: list[float] = []
        b_l: list[float] = []
        b_c: list[float] = []
        b_v: list[float] = []

        while True:
            batch = result.fetchmany(100_000)
            if not batch:
                break
            for r in batch:
                if not r or not r[0] or r[1] is None:
                    continue
                d_info = _parse_cached_kline_date(r[1], date_cache)
                if d_info is None:
                    continue
                r2, r3, r4, r5, r6 = r[2], r[3], r[4], r[5], r[6]
                if (
                    isinstance(r2, _BOOL_TYPES)
                    or isinstance(r3, _BOOL_TYPES)
                    or isinstance(r4, _BOOL_TYPES)
                    or isinstance(r5, _BOOL_TYPES)
                    or isinstance(r6, _BOOL_TYPES)
                ):
                    continue
                try:
                    o = float(r2)
                    h = float(r3)
                    lo = float(r4)
                    c = float(r5)
                    v = float(r6)
                except (TypeError, ValueError):
                    continue
                if not (
                    math.isfinite(o)
                    and math.isfinite(h)
                    and math.isfinite(lo)
                    and math.isfinite(c)
                    and math.isfinite(v)
                    and o > 0.0
                    and h > 0.0
                    and lo > 0.0
                    and c > 0.0
                    and v > 0.0
                ):
                    continue
                r0 = r[0]
                sid = sid_intern.get(r0)
                if sid is None:
                    sid = sys.intern(str(r0))
                    sid_intern[r0] = sid
                d_iso, d_ord, _ = d_info
                if sid != cur_sid:
                    if cur_sid is not None:
                        _flush_stock(cur_sid, b_dates, b_ords, b_o, b_h, b_l, b_c, b_v, cur_strict_inc)
                        b_dates.clear()
                        b_ords.clear()
                        b_o.clear()
                        b_h.clear()
                        b_l.clear()
                        b_c.clear()
                        b_v.clear()
                    cur_sid = sid
                    cur_strict_inc = True
                    cur_last_ord = d_ord
                else:
                    if d_ord <= cur_last_ord:
                        cur_strict_inc = False
                    cur_last_ord = d_ord
                b_dates.append(d_iso)
                b_ords.append(d_ord)
                b_o.append(o)
                b_h.append(h)
                b_l.append(lo)
                b_c.append(c)
                b_v.append(v)

        if cur_sid is not None:
            _flush_stock(cur_sid, b_dates, b_ords, b_o, b_h, b_l, b_c, b_v, cur_strict_inc)
    finally:
        result.close()

    if not equity_sids:
        equity_sids = {sid for sid in series_by_stock if _is_four_digit_sid(sid)}

    price_index = ForwardPriceIndex(series_by_stock)
    use_adj = False
    if include_adjusted and series_by_stock:
        use_adj = _apply_streamed_adjusted_to_price_index(
            db,
            existing_tables,
            table_columns,
            price_index,
            load_start_iso=load_start_iso,
            as_of_iso=as_of_iso,
        )
    return price_index, equity_sids, use_adj


def _stream_equity_raw_df(
    db: Session,
    existing_tables: set[str],
    *,
    as_of_d: date,
    equity_sids: set[str],
) -> tuple[pd.DataFrame, set[str]]:
    """Stream 4-digit Taiwan equities via fetchmany(100_000) into compact NumPy-backed DataFrame.

    Uses interned stock_id strings (zero per-row str allocations inside build_kline_features),
    datetime64[ns] dates (8 B/row), and float64 OHLCV (40 B/row) — ~56 B/row (~252 MB at 4.49M).
    """
    empty_cols = ["stock_id", "date", "open", "high", "low", "close", "volume"]
    if "kline_technical" not in existing_tables:
        return pd.DataFrame(columns=empty_cols), equity_sids

    load_start = as_of_d - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)
    load_start_iso = load_start.isoformat()
    as_of_iso = as_of_d.isoformat()

    has_explicit_sids = bool(equity_sids)
    c_sid: list[np.ndarray] = []
    c_dt: list[np.ndarray] = []
    c_o: list[np.ndarray] = []
    c_h: list[np.ndarray] = []
    c_l: list[np.ndarray] = []
    c_c: list[np.ndarray] = []
    c_v: list[np.ndarray] = []

    sid_intern: dict[Any, str] = {}
    date_cache: dict[Any, tuple[str, int, int] | None] = {}
    seen_sids: set[str] = set()
    prev_sid: str | None = None
    prev_ord = -1
    needs_sort_dedup = False

    result = db.execute(
        text(
            """
            SELECT stock_id, date, open, high, low, close, volume
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
              AND LENGTH(stock_id) = 4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY stock_id, date
            """
        ),
        {"sd": load_start_iso, "ed": as_of_iso},
    )
    try:
        while True:
            batch = result.fetchmany(100_000)
            if not batch:
                break
            b_sid: list[str] = []
            b_ns: list[int] = []
            b_o: list[float] = []
            b_h: list[float] = []
            b_l: list[float] = []
            b_c: list[float] = []
            b_v: list[float] = []

            for r in batch:
                if not r or not r[0] or r[1] is None:
                    continue
                r0 = r[0]
                sid = sid_intern.get(r0)
                if sid is None:
                    sid = sys.intern(str(r0))
                    sid_intern[r0] = sid
                if has_explicit_sids and sid not in equity_sids:
                    continue
                if not _is_four_digit_sid(sid):
                    continue
                d_info = _parse_cached_kline_date(r[1], date_cache)
                if d_info is None:
                    continue
                r2, r3, r4, r5, r6 = r[2], r[3], r[4], r[5], r[6]
                if (
                    isinstance(r2, _BOOL_TYPES)
                    or isinstance(r3, _BOOL_TYPES)
                    or isinstance(r4, _BOOL_TYPES)
                    or isinstance(r5, _BOOL_TYPES)
                    or isinstance(r6, _BOOL_TYPES)
                ):
                    continue
                try:
                    o = float(r2)
                    h = float(r3)
                    lo = float(r4)
                    c = float(r5)
                    v = float(r6)
                except (TypeError, ValueError):
                    continue
                if not (
                    math.isfinite(o)
                    and math.isfinite(h)
                    and math.isfinite(lo)
                    and math.isfinite(c)
                    and math.isfinite(v)
                    and o > 0.0
                    and h > 0.0
                    and lo > 0.0
                    and c > 0.0
                    and v > 0.0
                ):
                    continue
                _, d_ord, d_ns = d_info
                if sid == prev_sid:
                    if d_ord <= prev_ord:
                        needs_sort_dedup = True
                    prev_ord = d_ord
                else:
                    if prev_sid is not None and (sid < prev_sid or sid in seen_sids):
                        needs_sort_dedup = True
                    seen_sids.add(sid)
                    prev_sid = sid
                    prev_ord = d_ord
                b_sid.append(sid)
                b_ns.append(d_ns)
                b_o.append(o)
                b_h.append(h)
                b_l.append(lo)
                b_c.append(c)
                b_v.append(v)

            if b_sid:
                c_sid.append(np.asarray(b_sid, dtype=object))
                c_dt.append(np.asarray(b_ns, dtype=np.int64))
                c_o.append(np.asarray(b_o, dtype=np.float64))
                c_h.append(np.asarray(b_h, dtype=np.float64))
                c_l.append(np.asarray(b_l, dtype=np.float64))
                c_c.append(np.asarray(b_c, dtype=np.float64))
                c_v.append(np.asarray(b_v, dtype=np.float64))
    finally:
        result.close()

    if not c_sid:
        return pd.DataFrame(columns=empty_cols), equity_sids

    if not has_explicit_sids:
        equity_sids = seen_sids

    # Concatenate and immediately release one column at a time to bound transient RAM
    arr_sid = c_sid[0] if len(c_sid) == 1 else np.concatenate(c_sid)
    c_sid.clear()
    arr_dt = (c_dt[0] if len(c_dt) == 1 else np.concatenate(c_dt)).view("datetime64[ns]")
    c_dt.clear()
    arr_o = c_o[0] if len(c_o) == 1 else np.concatenate(c_o)
    c_o.clear()
    arr_h = c_h[0] if len(c_h) == 1 else np.concatenate(c_h)
    c_h.clear()
    arr_l = c_l[0] if len(c_l) == 1 else np.concatenate(c_l)
    c_l.clear()
    arr_c = c_c[0] if len(c_c) == 1 else np.concatenate(c_c)
    c_c.clear()
    arr_v = c_v[0] if len(c_v) == 1 else np.concatenate(c_v)
    c_v.clear()

    eq_df = pd.DataFrame(
        {
            "stock_id": arr_sid,
            "date": arr_dt,
            "open": arr_o,
            "high": arr_h,
            "low": arr_l,
            "close": arr_c,
            "volume": arr_v,
        },
        copy=False,
    )
    del arr_sid, arr_dt, arr_o, arr_h, arr_l, arr_c, arr_v

    if needs_sort_dedup:
        eq_df = (
            eq_df.sort_values(["stock_id", "date"], kind="mergesort")
            .drop_duplicates(subset=["stock_id", "date"], keep="last")
            .reset_index(drop=True)
        )
    return eq_df, equity_sids


def _apply_streamed_adjusted_to_ctx(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    ctx: PrecomputedKlineContext,
    *,
    load_start_iso: str,
    as_of_d: date,
) -> bool:
    """Stream kline_adjusted_research via fetchmany(50_000) + 64-bit composite-key searchsorted onto ctx.

    Enforces strict complete-per-stock coverage (matching M1): a stock's eval_* arrays
    switch to adjusted prices ONLY when every row of that stock has a valid finite positive
    adj_close, NEVER splicing partial coverage, and recomputing discontinuity segments on
    the adjusted close series.
    """
    n = ctx.n_rows
    if (
        n == 0
        or "kline_adjusted_research" not in existing_tables
        or not ({"stock_id", "date", "adj_close"} <= table_columns.get("kline_adjusted_research", set()))
    ):
        return False

    n_dates_stride = max(1, len(ctx.unique_dates_iso))
    sid_to_code = {sid: idx for idx, sid in enumerate(ctx.unique_stocks)}
    date_to_code = {d_s: idx for idx, d_s in enumerate(ctx.unique_dates_iso)}
    ctx_keys = ctx.stock_codes.astype(np.int64) * np.int64(n_dates_stride) + ctx.date_codes.astype(np.int64)
    is_keys_sorted = n <= 1 or bool((ctx_keys[1:] > ctx_keys[:-1]).all())
    key_order = None if is_keys_sorted else np.argsort(ctx_keys, kind="mergesort")
    sorted_ctx_keys = ctx_keys if key_order is None else ctx_keys[key_order]

    factors = np.full(n, np.nan, dtype=np.float64)
    any_matched = False

    result = db.execute(
        text(
            """
            SELECT stock_id, date, adj_close
            FROM kline_adjusted_research
            WHERE date BETWEEN :sd AND :ed
              AND adj_close IS NOT NULL AND adj_close > 0
            """
        ),
        {"sd": load_start_iso, "ed": as_of_d.isoformat()},
    )
    try:
        sid_get = sid_to_code.get
        date_get = date_to_code.get
        while True:
            batch = result.fetchmany(50_000)
            if not batch:
                break
            b_sc: list[int] = []
            b_dc: list[int] = []
            b_ac: list[float] = []
            for r in batch:
                if not r or not r[0] or r[1] is None or r[2] is None or isinstance(r[2], _BOOL_TYPES):
                    continue
                try:
                    ac = float(r[2])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ac) or ac <= 0.0:
                    continue
                sc = sid_get(str(r[0]))
                if sc is None:
                    continue
                r1 = r[1]
                dc = date_get(r1) if isinstance(r1, str) else None
                if dc is None:
                    d_iso = _canonical_date_str(r1)
                    if d_iso is None:
                        continue
                    dc = date_get(d_iso)
                    if dc is None:
                        continue
                b_sc.append(sc)
                b_dc.append(dc)
                b_ac.append(ac)
            if not b_sc:
                continue
            b_keys = (
                np.asarray(b_sc, dtype=np.int64) * np.int64(n_dates_stride)
                + np.asarray(b_dc, dtype=np.int64)
            )
            pos = np.searchsorted(sorted_ctx_keys, b_keys)
            pos_safe = np.minimum(pos, n - 1)
            hit = (pos < n) & (sorted_ctx_keys[pos_safe] == b_keys)
            if not hit.any():
                continue
            hit_pos = pos[hit]
            row_idx = hit_pos if key_order is None else key_order[hit_pos]
            rc_hit = ctx.raw_close[row_idx]
            ok_rc = np.isfinite(rc_hit) & (rc_hit > 0.0)
            if not ok_rc.any():
                continue
            row_idx = row_idx[ok_rc]
            with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                fac_batch = np.asarray(b_ac, dtype=np.float64)[hit][ok_rc] / rc_hit[ok_rc]
            fac_ok = np.isfinite(fac_batch) & (fac_batch > 0.0)
            if fac_ok.any():
                factors[row_idx[fac_ok]] = fac_batch[fac_ok]
                any_matched = True
    finally:
        result.close()
    del ctx_keys, sorted_ctx_keys, key_order

    if not any_matched:
        del factors
        return False

    stk_changed = np.empty(n, dtype=bool)
    stk_changed[0] = True
    if n > 1:
        stk_changed[1:] = ctx.stock_codes[1:] != ctx.stock_codes[:-1]
    stk_starts = np.flatnonzero(stk_changed)
    stk_ends = np.append(stk_starts[1:], n)

    complete_slices: list[tuple[int, int]] = []
    for gs, ge in zip(stk_starts.tolist(), stk_ends.tolist()):
        if ge <= gs:
            continue
        f_s = factors[gs:ge]
        if bool(np.isfinite(f_s).all() and (f_s > 0.0).all()):
            complete_slices.append((gs, ge))

    if not complete_slices:
        del factors
        return False

    eval_open = ctx.raw_open.copy()
    eval_high = ctx.raw_high.copy()
    eval_low = ctx.raw_low.copy()
    eval_close = ctx.raw_close.copy()
    eval_disc = ctx.raw_disc.copy()
    eval_seg = ctx.raw_seg.copy()
    applied_stocks = 0
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        for gs, ge in complete_slices:
            f_s = factors[gs:ge]
            cand_o = ctx.raw_open[gs:ge] * f_s
            cand_h = ctx.raw_high[gs:ge] * f_s
            cand_l = ctx.raw_low[gs:ge] * f_s
            cand_c = ctx.raw_close[gs:ge] * f_s
            if not (
                bool(np.isfinite(cand_o).all())
                and bool(np.isfinite(cand_h).all())
                and bool(np.isfinite(cand_l).all())
                and bool(np.isfinite(cand_c).all())
                and bool((cand_o > 0.0).all())
                and bool((cand_h > 0.0).all())
                and bool((cand_l > 0.0).all())
                and bool((cand_c > 0.0).all())
            ):
                continue
            eval_open[gs:ge] = cand_o
            eval_high[gs:ge] = cand_h
            eval_low[gs:ge] = cand_l
            eval_close[gs:ge] = cand_c
            d_s, s_s = _compute_discontinuity_and_segments(ctx.date_ordinals[gs:ge], cand_c)
            eval_disc[gs:ge] = d_s
            eval_seg[gs:ge] = s_s
            applied_stocks += 1

    del factors
    if applied_stocks == 0:
        return False

    ctx.eval_open = eval_open
    ctx.eval_high = eval_high
    ctx.eval_low = eval_low
    ctx.eval_close = eval_close
    ctx.eval_disc = eval_disc
    ctx.eval_seg = eval_seg
    ctx.eval_bar_is_entry_limit_up, ctx.eval_bar_is_exit_limit_down = _compute_limit_masks(
        ctx.stock_codes, eval_open, eval_high, eval_low, eval_close, eval_seg
    )
    return True


def _populate_ctx_benchmark(
    ctx: PrecomputedKlineContext,
    daily_bench_by_h: dict[int, dict[str, float]] | None,
) -> None:
    """Attach horizon-keyed benchmark arrays onto ctx in-place."""
    bench_by_h_code: dict[int, np.ndarray] = {}
    if daily_bench_by_h and ctx.unique_dates_iso:
        n_dates = len(ctx.unique_dates_iso)
        date_to_code = {d_s: idx for idx, d_s in enumerate(ctx.unique_dates_iso)}
        for h, dmap in daily_bench_by_h.items():
            b_arr = np.full(n_dates, np.nan, dtype=np.float64)
            for d_s, val in dmap.items():
                ci = date_to_code.get(d_s)
                if ci is not None and val is not None and math.isfinite(float(val)):
                    b_arr[ci] = float(val)
            bench_by_h_code[int(h)] = b_arr
    ctx.bench_by_h_code = bench_by_h_code


def compute_equal_weight_benchmark_from_ctx(
    ctx: PrecomputedKlineContext,
    *,
    eval_start_iso: str | None = None,
    eval_end_iso: str | None = None,
    horizons: Sequence[int] = CALIBRATION_HORIZONS,
    use_adjusted: bool = False,
) -> tuple[dict[str, Any], dict[int, dict[str, float]]]:
    """Compute equal-weight liquid 4-digit equity benchmark directly from ctx NumPy arrays.

    Bit-exact parity with strategy_regression.compute_equal_weight_benchmark without
    allocating ForwardPriceIndex.
    """
    all_dates = ctx.unique_dates_iso
    n_dates = len(all_dates)
    has_1d = 1 in horizons

    n_rows = ctx.n_rows
    stock_slices: list[tuple[str, int, int]] = []
    if n_rows > 0:
        stk_changed = np.empty(n_rows, dtype=bool)
        stk_changed[0] = True
        if n_rows > 1:
            stk_changed[1:] = ctx.stock_codes[1:] != ctx.stock_codes[:-1]
        stk_starts = np.flatnonzero(stk_changed)
        stk_ends = np.append(stk_starts[1:], n_rows)
        for gs, ge in zip(stk_starts.tolist(), stk_ends.tolist()):
            if ge - gs >= 2:
                sid = ctx.unique_stocks[int(ctx.stock_codes[gs])]
                stock_slices.append((sid, gs, ge))
        stock_slices.sort(key=lambda item: item[0])

    start_code = bisect_left(all_dates, eval_start_iso) if eval_start_iso is not None else None
    end_code = bisect_right(all_dates, eval_end_iso) if eval_end_iso is not None else None

    def _collect(min_vol: float) -> tuple[
        dict[int, np.ndarray],
        dict[int, np.ndarray],
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
    ]:
        sum_by_h = {h: np.zeros(n_dates, dtype=np.float64) for h in horizons}
        cnt_by_h = {h: np.zeros(n_dates, dtype=np.int64) for h in horizons}
        ctc_sum = np.zeros(n_dates, dtype=np.float64)
        ctc_cnt = np.zeros(n_dates, dtype=np.int64)
        gap_sum = np.zeros(n_dates, dtype=np.float64)
        gap_cnt = np.zeros(n_dates, dtype=np.int64)
        if n_dates == 0 or not stock_slices:
            return sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt

        for _sid, gs, ge in stock_slices:
            m = ge - gs
            d_codes_s = ctx.date_codes[gs:ge]
            lo = int(np.searchsorted(d_codes_s, start_code, side="left")) if start_code is not None else 0
            hi = int(np.searchsorted(d_codes_s, end_code, side="left")) if end_code is not None else m
            if hi > m - 1:
                hi = m - 1
            if lo >= hi:
                continue

            raw_o = ctx.raw_open[gs:ge]
            raw_h = ctx.raw_high[gs:ge]
            raw_l = ctx.raw_low[gs:ge]
            raw_c = ctx.raw_close[gs:ge]
            vols = ctx.raw_vol[gs:ge]
            eval_o = ctx.eval_open[gs:ge] if use_adjusted else raw_o
            eval_h = ctx.eval_high[gs:ge] if use_adjusted else raw_h
            eval_l = ctx.eval_low[gs:ge] if use_adjusted else raw_l
            eval_c = ctx.eval_close[gs:ge] if use_adjusted else raw_c
            disc, seg = _compute_discontinuity_and_segments(ctx.date_ordinals[gs:ge], eval_c)

            eo_n = eval_o[lo + 1 : hi + 1]
            eh_n = eval_h[lo + 1 : hi + 1]
            el_n = eval_l[lo + 1 : hi + 1]
            ec_t = eval_c[lo:hi]
            seg_t = seg[lo:hi]
            seg_n = seg[lo + 1 : hi + 1]

            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                eo_r8 = _py_round_array(eo_n, 8)
                lim_up = (
                    np.isfinite(eo_n)
                    & np.isfinite(ec_t)
                    & (ec_t > 0.0)
                    & (eo_r8 >= ec_t * 1.095)
                    & (eh_n == el_n)
                )
                base_ok = (
                    (vols[lo:hi] >= min_vol)
                    & (~disc[lo:hi])
                    & (seg_n == seg_t)
                    & (~lim_up)
                    & np.isfinite(eo_n)
                    & (eo_n > 0.0)
                    & (eo_r8 > 0.0)
                )
                if not base_ok.any():
                    continue

                t_abs = np.flatnonzero(base_ok) + lo
                d_codes = d_codes_s[t_abs]
                entry_o = eval_o[t_abs + 1]
                seg_valid = seg[t_abs]

                for h in horizons:
                    x_abs = t_abs + h
                    in_b = x_abs < m
                    if not in_b.any():
                        continue
                    x_sub = x_abs[in_b]
                    ex_c = eval_c[x_sub]
                    ok_h = (seg[x_sub] == seg_valid[in_b]) & np.isfinite(ex_c) & (ex_c > 0.0)
                    if not ok_h.any():
                        continue
                    c_h = d_codes[in_b][ok_h]
                    eo_h = entry_o[in_b][ok_h]
                    ec_h = ex_c[ok_h]
                    rets = (ec_h / eo_h - 1.0) * 100.0
                    fin_r = np.isfinite(rets)
                    if fin_r.any():
                        sum_by_h[h][c_h[fin_r]] += rets[fin_r]
                        cnt_by_h[h][c_h[fin_r]] += 1
                    if has_1d and h == 1:
                        sig_c = eval_c[t_abs[in_b][ok_h]]
                        ok_sc = np.isfinite(sig_c) & (sig_c > 0.0)
                        if ok_sc.any():
                            c_1 = c_h[ok_sc]
                            sc_1 = sig_c[ok_sc]
                            ctc_vals = (ec_h[ok_sc] / sc_1 - 1.0) * 100.0
                            fin_ctc = np.isfinite(ctc_vals)
                            if fin_ctc.any():
                                ctc_sum[c_1[fin_ctc]] += ctc_vals[fin_ctc]
                                ctc_cnt[c_1[fin_ctc]] += 1
                            gap_vals = (eo_h[ok_sc] / sc_1 - 1.0) * 100.0
                            fin_gap = np.isfinite(gap_vals)
                            if fin_gap.any():
                                gap_sum[c_1[fin_gap]] += gap_vals[fin_gap]
                                gap_cnt[c_1[fin_gap]] += 1
        return sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt

    sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt = _collect(500.0)
    universe_rule = "tw_4digit_liquid_volume_ge_500_non_discontinuous_non_limit_locked_open_next_open_gross"
    if all(int(cnt_by_h[h].sum()) == 0 for h in horizons):
        sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt = _collect(1e-9)
        universe_rule = "tw_4digit_volume_gt_0_non_discontinuous_non_limit_locked_open_next_open_gross_fallback"

    def _safe_arr_mean(arr: np.ndarray) -> float | None:
        fin = arr[np.isfinite(arr)]
        if fin.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            val = float(fin.mean())
            if not math.isfinite(val):
                val = float((fin / float(fin.size)).sum())
            return val if math.isfinite(val) else None

    def _safe_arr_median(arr: np.ndarray) -> float | None:
        fin = arr[np.isfinite(arr)]
        if fin.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            m_abs = float(np.max(np.abs(fin)))
            if m_abs > 1e150 and math.isfinite(m_abs):
                val = float(np.median(fin / m_abs)) * m_abs
            else:
                val = float(np.median(fin))
            return val if math.isfinite(val) else None

    daily_bench_by_h: dict[int, dict[str, float]] = {}
    summary_horizons: dict[str, dict[str, Any]] = {}
    for h in horizons:
        cnts = cnt_by_h[h]
        nz_idx = np.flatnonzero(cnts > 0)
        if nz_idx.size > 0:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                means = sum_by_h[h][nz_idx] / cnts[nz_idx]
            fin_m_mask = np.isfinite(means)
            nz_fin = nz_idx[fin_m_mask]
            means_fin = means[fin_m_mask]
            sizes = cnts[nz_fin]
            daily_means = {all_dates[int(ci)]: float(mv) for ci, mv in zip(nz_fin, means_fin)}
            entry: dict[str, Any] = {
                "date_count": int(nz_fin.size),
                "avg_universe_size": _clean_float(float(sizes.mean()), 1) if sizes.size > 0 else None,
                "avg_return_pct": _clean_float(_safe_arr_mean(means_fin), 3),
                "median_return_pct": _clean_float(_safe_arr_median(means_fin), 3),
                "win_rate_pct": _clean_float(float((means_fin > 0.0).mean() * 100.0), 2) if means_fin.size > 0 else None,
            }
        else:
            daily_means = {}
            entry = {
                "date_count": 0,
                "avg_universe_size": None,
                "avg_return_pct": None,
                "median_return_pct": None,
                "win_rate_pct": None,
            }
        daily_bench_by_h[h] = daily_means
        if h == 1:
            ctc_nz = np.flatnonzero(ctc_cnt > 0)
            gap_nz = np.flatnonzero(gap_cnt > 0)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                entry["close_to_close_pct"] = (
                    _clean_float(_safe_arr_mean(ctc_sum[ctc_nz] / ctc_cnt[ctc_nz]), 3)
                    if ctc_nz.size > 0
                    else None
                )
                entry["overnight_gap_pct"] = (
                    _clean_float(_safe_arr_mean(gap_sum[gap_nz] / gap_cnt[gap_nz]), 3)
                    if gap_nz.size > 0
                    else None
                )
            entry["open_to_close_pct"] = entry["avg_return_pct"]
        summary_horizons[f"{h}d"] = entry

    return {"universe_rule": universe_rule, "horizons": summary_horizons}, daily_bench_by_h


def simulate_grid_trades(
    ctx: PrecomputedKlineContext,
    mask: np.ndarray | pd.Series,
    *,
    config_id: str,
    coord: tuple[int, ...],
    direction: str,
    primary_horizon: int,
    stop_pct: float,
    target_pct: float,
    cooldown_days: int,
    exit_policy: str,
    params: dict[str, Any] | None = None,
    use_adjusted: bool = False,
) -> GridTradeBundle:
    """Vectorized managed-exit simulator with bit-exact parity to strategy_lab._managed_exit_arrays_core."""
    n = ctx.n_rows
    mask_b = np.asarray(mask, dtype=bool)
    empty_i32 = np.empty(0, dtype=np.int32)
    empty_f64 = np.empty(0, dtype=np.float64)
    empty_b = np.empty(0, dtype=bool)
    skipped = {
        "limit_locked": 0,
        "exit_limit_down_locked": 0,
        "insufficient_future": 0,
        "discontinuity_quarantine": 0,
        "invalid_entry": 0,
    }
    if n == 0 or mask_b.size != n or not mask_b.any():
        return GridTradeBundle(
            config_id=config_id,
            coord=coord,
            direction=direction,
            primary_horizon=int(primary_horizon),
            exit_policy=exit_policy,
            stop_pct=float(stop_pct),
            target_pct=float(target_pct),
            cooldown_days=int(cooldown_days),
            params=dict(params or {}),
            signal_row_idx=empty_i32,
            exit_row_idx=empty_i32,
            signal_date_codes=empty_i32,
            exit_date_codes=empty_i32,
            stock_codes=empty_i32,
            years=empty_i32,
            net_returns=empty_f64,
            gross_returns=empty_f64,
            holding_bars=empty_i32,
            exit_limit_down=empty_b,
            skipped_counts=skipped,
        )

    h_prim = max(1, int(primary_horizon))
    is_long = direction != "avoid"
    e_o = ctx.eval_open if use_adjusted else ctx.raw_open
    e_h = ctx.eval_high if use_adjusted else ctx.raw_high
    e_l = ctx.eval_low if use_adjusted else ctx.raw_low
    e_c = ctx.eval_close if use_adjusted else ctx.raw_close
    e_disc = ctx.eval_disc if use_adjusted else ctx.raw_disc
    e_seg = ctx.eval_seg if use_adjusted else ctx.raw_seg

    def _empty_bundle() -> GridTradeBundle:
        return GridTradeBundle(
            config_id=config_id,
            coord=coord,
            direction=direction,
            primary_horizon=h_prim,
            exit_policy=exit_policy,
            stop_pct=float(stop_pct),
            target_pct=float(target_pct),
            cooldown_days=int(cooldown_days),
            params=dict(params or {}),
            signal_row_idx=empty_i32,
            exit_row_idx=empty_i32,
            signal_date_codes=empty_i32,
            exit_date_codes=empty_i32,
            stock_codes=empty_i32,
            years=empty_i32,
            net_returns=empty_f64,
            gross_returns=empty_f64,
            holding_bars=empty_i32,
            exit_limit_down=empty_b,
            skipped_counts=skipped,
        )

    sig_pos_all = np.flatnonzero(mask_b)
    # 1. Causal entry filtering observable strictly at <= entry_idx = cand + 1
    has_entry = (sig_pos_all + 1) < n
    same_stock_entry = np.zeros(sig_pos_all.size, dtype=bool)
    same_stock_entry[has_entry] = (
        ctx.stock_codes[sig_pos_all[has_entry] + 1] == ctx.stock_codes[sig_pos_all[has_entry]]
    )
    ok_entry_bar = has_entry & same_stock_entry
    skipped["insufficient_future"] += int((~ok_entry_bar).sum())
    cand = sig_pos_all[ok_entry_bar]
    if cand.size == 0:
        return _empty_bundle()

    ok_seg_entry = (~e_disc[cand]) & (e_seg[cand + 1] == e_seg[cand])
    skipped["discontinuity_quarantine"] += int((~ok_seg_entry).sum())
    cand = cand[ok_seg_entry]

    if cand.size > 0:
        entry_idx_c = cand + 1
        entry_o_raw = e_o[entry_idx_c]
        entry_o_chk = _py_round_array(entry_o_raw, 8)
        ok_entry = (
            np.isfinite(entry_o_raw)
            & (entry_o_raw > 0.0)
            & np.isfinite(entry_o_chk)
            & (entry_o_chk > 0.0)
            & np.isfinite(ctx.raw_vol[entry_idx_c])
            & (ctx.raw_vol[entry_idx_c] > 0.0)
        )
        skipped["invalid_entry"] += int((~ok_entry).sum())
        cand = cand[ok_entry]

    bar_lim_up = (
        ctx.eval_bar_is_entry_limit_up
        if (use_adjusted and ctx.eval_bar_is_entry_limit_up is not None)
        else ctx.bar_is_entry_limit_up
    )
    bar_exit_ld = (
        ctx.eval_bar_is_exit_limit_down
        if (use_adjusted and ctx.eval_bar_is_exit_limit_down is not None)
        else ctx.bar_is_exit_limit_down
    )

    if cand.size > 0 and is_long:
        lim_up = bar_lim_up[cand]
        skipped["limit_locked"] += int(lim_up.sum())
        cand = cand[~lim_up]

    if cand.size == 0:
        return _empty_bundle()

    # 2. Causal per-stock cooldown filter BEFORE inspecting any holding bar > entry_idx
    # (matches strategy_lab.py:1341 signal_idx - last_entered_idx <= cooldown; future
    # discontinuities after entry can never retroactively free an earlier cooldown slot).
    cd = int(cooldown_days)
    if cd > 0:
        cand_list = cand.tolist()
        s_codes = ctx.stock_codes[cand].tolist()
        kept: list[int] = []
        last_sc = -1
        last_pos = -10_000_000
        for pos, sc in zip(cand_list, s_codes):
            if sc != last_sc:
                last_sc = sc
                last_pos = pos
                kept.append(pos)
            elif pos - last_pos > cd:
                last_pos = pos
                kept.append(pos)
        sig_idx = np.asarray(kept, dtype=np.int32)
    else:
        sig_idx = cand.astype(np.int32, copy=False)

    # 3. Holding-period evaluation with step-by-step causal continuity checks
    if direction == "avoid" or exit_policy == "avoidance_horizon":
        has_prim = (sig_idx + h_prim) < n
        same_stock_prim = np.zeros(sig_idx.size, dtype=bool)
        same_stock_prim[has_prim] = (
            ctx.stock_codes[sig_idx[has_prim] + h_prim] == ctx.stock_codes[sig_idx[has_prim]]
        )
        ok_future = has_prim & same_stock_prim
        skipped["insufficient_future"] += int((~ok_future).sum())
        sig_idx = sig_idx[ok_future]
        if sig_idx.size > 0:
            ok_span_seg = e_seg[sig_idx + h_prim] == e_seg[sig_idx]
            skipped["discontinuity_quarantine"] += int((~ok_span_seg).sum())
            sig_idx = sig_idx[ok_span_seg]
        if sig_idx.size == 0:
            return _empty_bundle()
        entry_idx = sig_idx + 1
        entry_o = _py_round_array(e_o[entry_idx], 8)
        exit_row = (sig_idx + h_prim).astype(np.int32)
        holding = np.full(sig_idx.size, h_prim, dtype=np.int32)
        exit_px = e_c[exit_row]
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            gross_ret = -((exit_px / entry_o - 1.0) * 100.0)
        net_ret = gross_ret.copy()
        fin_ret = np.isfinite(gross_ret) & np.isfinite(net_ret)
        if not fin_ret.all():
            skipped["invalid_entry"] += int((~fin_ret).sum())
            if not fin_ret.any():
                return _empty_bundle()
            sig_idx = sig_idx[fin_ret]
            exit_row = exit_row[fin_ret]
            holding = holding[fin_ret]
            gross_ret = gross_ret[fin_ret]
            net_ret = net_ret[fin_ret]
        exit_ld = np.zeros(sig_idx.size, dtype=bool)
    else:
        entry_idx = sig_idx + 1
        entry_o = _py_round_array(e_o[entry_idx], 8)
        uses_bracket = exit_policy == "bracket_trailing"
        has_target = uses_bracket and float(target_pct) > 0.0
        slip_buy = 1.0 + SLIPPAGE_BPS_PER_SIDE / 10000.0
        slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            stop = entry_o * (1.0 - float(stop_pct) / 100.0)
            target = entry_o * (1.0 + float(target_pct) / 100.0) if has_target else None
            trailing_trigger = entry_o * 1.08 if uses_bracket else None
            trailing_floor = entry_o * 1.01 if uses_bracket else None
            bounds_ok = np.isfinite(stop) & (stop > 0.0) & np.isfinite(entry_o * slip_buy)
            if has_target and target is not None:
                bounds_ok &= np.isfinite(target) & (target > 0.0)
            if uses_bracket and trailing_trigger is not None and trailing_floor is not None:
                bounds_ok &= np.isfinite(trailing_trigger) & np.isfinite(trailing_floor)
        if not bounds_ok.all():
            skipped["invalid_entry"] += int((~bounds_ok).sum())
            if not bounds_ok.any():
                return _empty_bundle()
            sig_idx = sig_idx[bounds_ok]
            entry_idx = entry_idx[bounds_ok]
            entry_o = entry_o[bounds_ok]
            stop = stop[bounds_ok]
            if target is not None:
                target = target[bounds_ok]
            if trailing_trigger is not None:
                trailing_trigger = trailing_trigger[bounds_ok]
            if trailing_floor is not None:
                trailing_floor = trailing_floor[bounds_ok]

        k = sig_idx.size
        exit_row = np.full(k, -1, dtype=np.int32)
        holding = np.full(k, h_prim, dtype=np.int32)
        exit_px = np.full(k, np.nan, dtype=np.float64)
        sig_stock = ctx.stock_codes[sig_idx]
        sig_seg = e_seg[sig_idx]
        peak = entry_o.copy()

        active = np.ones(k, dtype=bool)
        dropped = np.zeros(k, dtype=bool)

        for step in range(h_prim):
            act_idx = np.flatnonzero(active)
            if act_idx.size == 0:
                break
            bar_pos = entry_idx[act_idx] + step

            # Step-by-step causal continuity checks on still-active trades only
            # (step == 0 is entry_idx, already validated at causal entry).
            if step > 0:
                in_bounds = bar_pos < n
                same_stk = np.zeros(act_idx.size, dtype=bool)
                same_stk[in_bounds] = ctx.stock_codes[bar_pos[in_bounds]] == sig_stock[act_idx[in_bounds]]
                bad_fut = ~(in_bounds & same_stk)
                if bad_fut.any():
                    bf_i = act_idx[bad_fut]
                    dropped[bf_i] = True
                    active[bf_i] = False
                    skipped["insufficient_future"] += int(bf_i.size)
                    rem_fut = ~bad_fut
                    if not rem_fut.any():
                        continue
                    act_idx = act_idx[rem_fut]
                    bar_pos = bar_pos[rem_fut]

                bad_seg = e_seg[bar_pos] != sig_seg[act_idx]
                if bad_seg.any():
                    bs_i = act_idx[bad_seg]
                    dropped[bs_i] = True
                    active[bs_i] = False
                    skipped["discontinuity_quarantine"] += int(bs_i.size)
                    rem_seg = ~bad_seg
                    if not rem_seg.any():
                        continue
                    act_idx = act_idx[rem_seg]
                    bar_pos = bar_pos[rem_seg]

            bo = e_o[bar_pos]
            bh = e_h[bar_pos]
            bl = e_l[bar_pos]
            st = stop[act_idx]

            # Priority 1: gap_stop
            hit_gap = bo <= st
            if hit_gap.any():
                g_i = act_idx[hit_gap]
                exit_px[g_i] = bo[hit_gap]
                exit_row[g_i] = bar_pos[hit_gap]
                holding[g_i] = step + 1
                active[g_i] = False

            rem_mask = ~hit_gap
            if not rem_mask.any():
                continue

            # Priority 2: stop_first_same_bar & risk_stop / trailing_stop (both exit at stop)
            hit_stop = rem_mask & (bl <= st)
            if hit_stop.any():
                s_i = act_idx[hit_stop]
                exit_px[s_i] = st[hit_stop]
                exit_row[s_i] = bar_pos[hit_stop]
                holding[s_i] = step + 1
                active[s_i] = False

            rem_mask = rem_mask & (~hit_stop)
            if not rem_mask.any():
                continue

            # Priority 3: target (bracket_trailing only)
            if has_target and target is not None:
                tg = target[act_idx]
                hit_tgt = rem_mask & (bh >= tg)
                if hit_tgt.any():
                    t_i = act_idx[hit_tgt]
                    exit_px[t_i] = tg[hit_tgt]
                    exit_row[t_i] = bar_pos[hit_tgt]
                    holding[t_i] = step + 1
                    active[t_i] = False
                rem_mask = rem_mask & (~hit_tgt)
                if not rem_mask.any():
                    continue

            # Priority 4: End-of-bar peak & trailing stop update (effective NEXT bar)
            if uses_bracket and trailing_trigger is not None and trailing_floor is not None:
                surv = act_idx[rem_mask]
                surv_h = bh[rem_mask]
                new_peak = np.maximum(peak[surv], surv_h)
                peak[surv] = new_peak
                trig = new_peak >= trailing_trigger[surv]
                if trig.any():
                    tr_i = surv[trig]
                    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                        tr_stop = np.maximum(trailing_floor[tr_i], new_peak[trig] * 0.93)
                    fin_tr = np.isfinite(tr_stop)
                    if fin_tr.any():
                        stop[tr_i[fin_tr]] = np.maximum(stop[tr_i[fin_tr]], tr_stop[fin_tr])

        # Remaining still-active trades passed every clean-bar check 0..h_prim-1 -> time_stop
        if active.any():
            ts_i = np.flatnonzero(active)
            ts_row = sig_idx[ts_i] + h_prim
            exit_row[ts_i] = ts_row
            exit_px[ts_i] = e_c[ts_row]
            holding[ts_i] = h_prim
            active[ts_i] = False

        if dropped.any():
            keep_mask = ~dropped
            if not keep_mask.any():
                return _empty_bundle()
            sig_idx = sig_idx[keep_mask]
            entry_o = entry_o[keep_mask]
            exit_row = exit_row[keep_mask]
            exit_px = exit_px[keep_mask]
            holding = holding[keep_mask]

        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            ratio = exit_px / entry_o
            gross_ret = (ratio - 1.0) * 100.0
            net_ret = (ratio * (slip_sell / slip_buy) - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
        fin_ret = np.isfinite(gross_ret) & np.isfinite(net_ret)
        if not fin_ret.all():
            skipped["invalid_entry"] += int((~fin_ret).sum())
            if not fin_ret.any():
                return _empty_bundle()
            sig_idx = sig_idx[fin_ret]
            exit_row = exit_row[fin_ret]
            holding = holding[fin_ret]
            gross_ret = gross_ret[fin_ret]
            net_ret = net_ret[fin_ret]
        exit_ld = bar_exit_ld[exit_row]
        skipped["exit_limit_down_locked"] = int(exit_ld.sum())

    return GridTradeBundle(
        config_id=config_id,
        coord=coord,
        direction=direction,
        primary_horizon=h_prim,
        exit_policy=exit_policy,
        stop_pct=float(stop_pct),
        target_pct=float(target_pct),
        cooldown_days=cd,
        params=dict(params or {}),
        signal_row_idx=sig_idx,
        exit_row_idx=exit_row,
        signal_date_codes=ctx.date_codes[sig_idx],
        exit_date_codes=ctx.date_codes[exit_row],
        stock_codes=ctx.stock_codes[sig_idx],
        years=ctx.years[sig_idx],
        net_returns=net_ret,
        gross_returns=gross_ret,
        holding_bars=holding,
        exit_limit_down=exit_ld,
        skipped_counts=skipped,
    )


def _extract_sleeve_daily(
    net_returns: np.ndarray,
    exit_date_codes: np.ndarray,
    holding_bars: np.ndarray | None,
    default_horizon: float,
) -> np.ndarray:
    """Compute equal-notional per-active-exit-day sleeve return vector matching M1."""
    valid = np.isfinite(net_returns) & (exit_date_codes >= 0)
    if not valid.any():
        return np.empty(0, dtype=np.float64)
    r = net_returns[valid]
    c = exit_date_codes[valid]
    h_div = max(1.0, float(default_horizon))
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        if holding_bars is not None:
            hb = np.asarray(holding_bars, dtype=np.float64)[valid]
            hb_fin = hb[np.isfinite(hb) & (hb > 0.0)]
            if hb_fin.size > 0:
                hb_m = float(hb_fin.mean())
                if not math.isfinite(hb_m):
                    hb_m = float((hb_fin / float(hb_fin.size)).sum())
                if math.isfinite(hb_m) and hb_m > 0.0:
                    h_div = max(1.0, hb_m)
        max_c = int(c.max())
        if max_c < 50_000:
            cnts = np.bincount(c, minlength=max_c + 1)
            nz = cnts > 0
            exit_days = int(nz.sum())
            if exit_days == 0:
                return np.empty(0, dtype=np.float64)
            k_bar = float(r.size) / float(exit_days)
            denom = h_div * k_bar
            if not math.isfinite(denom) or denom <= 0.0:
                return np.empty(0, dtype=np.float64)
            daily_vals = np.bincount(c, weights=r / denom, minlength=max_c + 1)[nz]
        else:
            _, inv = np.unique(c, return_inverse=True)
            exit_days = int(inv.max()) + 1 if inv.size > 0 else 0
            if exit_days == 0:
                return np.empty(0, dtype=np.float64)
            k_bar = float(r.size) / float(exit_days)
            denom = h_div * k_bar
            if not math.isfinite(denom) or denom <= 0.0:
                return np.empty(0, dtype=np.float64)
            daily_vals = np.bincount(inv, weights=r / denom)
        return daily_vals[np.isfinite(daily_vals)]


def _safe_daily_sharpe(sd: np.ndarray) -> float | None:
    arr = sd[np.isfinite(sd)]
    if arr.size < 2:
        return None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        scale = float(np.max(np.abs(arr)))
        if not math.isfinite(scale) or scale <= 0.0:
            return None
        u = arr / scale
        std_u = float(np.std(u, ddof=1))
        if not math.isfinite(std_u) or std_u <= 1e-12:
            return None
        sr = float(u.mean()) / std_u
        return sr if math.isfinite(sr) else None


def _yearly_consistency_from_arrays(
    net_returns: np.ndarray,
    years: np.ndarray,
) -> tuple[int, int]:
    valid = np.isfinite(net_returns)
    if not valid.any():
        return 0, 0
    r = net_returns[valid]
    y = years[valid]
    uniq_y, inv = np.unique(y, return_inverse=True)
    y_cnt = np.maximum(1, np.bincount(inv)).astype(np.float64)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        y_mean = np.bincount(inv, weights=r / y_cnt[inv])
    return int((y_mean > 0.0).sum()), int(uniq_y.size)


def _empty_oos_flat_metrics(
    *,
    variant_id: str | None = None,
    direction: str = "long",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "sample_count": 0,
        "status": "insufficient",
        "win_rate_pct": None,
        "win_rate_ci95": [None, None],
        "avg_gross_return_pct": None,
        "avg_return_pct": None,
        "avg_net_return_pct": None,
        "median_net_return_pct": None,
        "p10_net_return_pct": None,
        "worst_net_return_pct": None,
        "benchmark_return_pct": None,
        "excess_return_pct": None,
        "profit_factor": None,
        "payoff_ratio": None,
        "daily_t_stat": None,
        "exit_day_count": 0,
        "sleeve_max_drawdown_pct": None,
        "annualized_sharpe": None,
        "annualized_sortino": None,
        "stress_avg_net_return_pct": None,
        "stress_pass": None if direction == "avoid" else False,
        "avg_holding_days": None,
        "positive_years": 0,
        "years_tested": 0,
        "distinct_stocks": 0,
        "exit_limit_down_locked": 0,
    }
    if variant_id is not None:
        out["variant_id"] = variant_id
    return out


def _summarize_oos_arrays(
    ctx: PrecomputedKlineContext,
    net_returns: np.ndarray,
    gross_returns: np.ndarray,
    exit_date_codes: np.ndarray,
    signal_date_codes: np.ndarray,
    stock_codes: np.ndarray,
    years: np.ndarray,
    holding_bars: np.ndarray,
    primary_horizons: np.ndarray,
    exit_limit_down: np.ndarray,
    *,
    direction: str,
    variant_id: str | None = None,
) -> tuple[dict[str, Any], np.ndarray]:
    """Compute exact flat OOS metrics dict + daily sleeve vector for DSR."""
    if net_returns.size == 0:
        return _empty_oos_flat_metrics(variant_id=variant_id, direction=direction), np.empty(0, dtype=np.float64)

    # Per-trade horizon-matched benchmark values
    bench_vals = np.full(net_returns.size, np.nan, dtype=np.float64)
    uniq_h = np.unique(primary_horizons)
    for h_val in uniq_h.tolist():
        h_int = int(h_val)
        b_arr = ctx.bench_by_h_code.get(h_int)
        if b_arr is None or b_arr.size == 0:
            continue
        m_h = primary_horizons == h_int
        sc_h = signal_date_codes[m_h]
        in_r = (sc_h >= 0) & (sc_h < b_arr.size)
        if in_r.any():
            idx_m = np.flatnonzero(m_h)[in_r]
            bench_vals[idx_m] = b_arr[sc_h[in_r]]

    exit_iso = [ctx.unique_dates_iso[int(c)] if 0 <= int(c) < len(ctx.unique_dates_iso) else None for c in exit_date_codes]
    sig_iso = [ctx.unique_dates_iso[int(c)] if 0 <= int(c) < len(ctx.unique_dates_iso) else None for c in signal_date_codes]
    avg_h = float(np.mean(holding_bars)) if holding_bars.size > 0 else 1.0

    m = compute_horizon_metrics(
        net_returns,
        gross_returns,
        exit_iso,
        sig_iso,
        strategy_direction=direction,
        horizon_days=max(1.0, avg_h),
        benchmark_values=bench_vals,
        holding_bars=holding_bars,
    )
    pos_y, tot_y = _yearly_consistency_from_arrays(net_returns, years)
    distinct_stocks = int(np.unique(stock_codes).size) if stock_codes.size > 0 else 0
    avg_net = m.get("avg_net_return_pct")
    out: dict[str, Any] = {
        "sample_count": int(m["sample_count"]),
        "status": "ready" if int(m["sample_count"]) >= 30 else "insufficient",
        "win_rate_pct": m["win_rate_pct"],
        "win_rate_ci95": m["win_rate_ci95"],
        "avg_gross_return_pct": m["avg_gross_return_pct"],
        "avg_return_pct": avg_net,
        "avg_net_return_pct": avg_net,
        "median_net_return_pct": m["median_net_return_pct"],
        "p10_net_return_pct": m["p10_net_return_pct"],
        "worst_net_return_pct": m["worst_net_return_pct"],
        "benchmark_return_pct": m["benchmark_return_pct"],
        "excess_return_pct": m["excess_return_pct"],
        "profit_factor": m["profit_factor"],
        "payoff_ratio": m["payoff_ratio"],
        "daily_t_stat": m["daily_t_stat"],
        "exit_day_count": int(m["exit_day_count"]),
        "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
        "annualized_sharpe": m["annualized_sharpe"],
        "annualized_sortino": m["annualized_sortino"],
        "stress_avg_net_return_pct": m["stress_avg_net_return_pct"],
        "stress_pass": m["stress_pass"],
        "avg_holding_days": _clean_float(avg_h, 2),
        "positive_years": pos_y,
        "years_tested": tot_y,
        "distinct_stocks": distinct_stocks,
        "exit_limit_down_locked": int(exit_limit_down.sum()) if exit_limit_down.size > 0 else 0,
    }
    if variant_id is not None:
        out["variant_id"] = variant_id

    sleeve_daily = _extract_sleeve_daily(net_returns, exit_date_codes, holding_bars, avg_h)
    return out, sleeve_daily


def _fold_train_score(
    ctx: PrecomputedKlineContext,
    bundle: GridTradeBundle,
    train_mask: np.ndarray,
) -> float:
    """Fast O(N) training fold selection score using strategy_lab._robust_selection_score."""
    n_tr = int(train_mask.sum())
    if n_tr < 30:
        return -1e9
    r_net = bundle.net_returns[train_mask]
    r_grs = bundle.gross_returns[train_mask]
    ex_c = bundle.exit_date_codes[train_mask]
    sg_c = bundle.signal_date_codes[train_mask]
    hb = bundle.holding_bars[train_mask]
    yrs = bundle.years[train_mask]
    is_long_arr = np.full(n_tr, bundle.direction != "avoid", dtype=bool)
    avg_h = float(np.mean(hb)) if hb.size > 0 else float(bundle.primary_horizon)
    bench_arr = ctx.bench_by_h_code.get(bundle.primary_horizon)
    m = _compute_horizon_metrics_from_codes(
        r_net,
        r_grs,
        ex_c,
        sg_c,
        is_long_arr,
        strategy_direction=bundle.direction,
        horizon_days=max(1.0, avg_h),
        bench_by_code=bench_arr,
    )
    pos_y, tot_y = _yearly_consistency_from_arrays(r_net, yrs)
    # Bridge key-name mismatch: _robust_selection_score reads avg_return_pct, years_tested, positive_years
    m["avg_return_pct"] = m.get("avg_net_return_pct")
    m["years_tested"] = tot_y
    m["positive_years"] = pos_y
    return float(strategy_lab._robust_selection_score(m))


def _run_nested_walk_forward_grid(
    ctx: PrecomputedKlineContext,
    grid_bundles: list[GridTradeBundle],
    *,
    base_bundle: GridTradeBundle | None,
    direction: str,
) -> dict[str, Any]:
    """Run strict expanding nested walk-forward (exit_date < Y-01-01, train n >= 30) on a grid."""
    # Calendar-year fold schedule derived strictly from ctx trading calendar (never future signal years)
    all_years = sorted(set(int(y) for y in np.unique(ctx.years).tolist())) if ctx.years.size > 0 else []

    bundle_by_id = {b.config_id: b for b in grid_bundles}
    trial_daily_sharpes: list[float] = []
    for b in grid_bundles:
        sd = _extract_sleeve_daily(b.net_returns, b.exit_date_codes, b.holding_bars, float(b.primary_horizon))
        if sd.size >= 10:
            sr_val = _safe_daily_sharpe(sd)
            if sr_val is not None:
                trial_daily_sharpes.append(sr_val)

    if len(all_years) < 2:
        base_oos = _empty_oos_flat_metrics(
            variant_id=base_bundle.config_id if base_bundle is not None else None,
            direction=direction,
        )
        cal_oos = _empty_oos_flat_metrics(direction=direction)
        return {
            "baseline": base_oos,
            "calibrated": cal_oos,
            "calibrated_params": {
                "latest_config_id": None,
                "modal_config_id": None,
                "selection_stability_pct": None,
                "primary_horizon": None,
                "exit_policy": None,
                "stop_pct": None,
                "target_pct": None,
                "cooldown_days": None,
                "filter_tier": None,
                "extra_params": {},
            },
            "selections_by_year": [],
            "selected_test_years": [],
            "plateau_stability": compute_plateau_stability({}, None, direction=direction),
            "sleeve_daily": np.empty(0, dtype=np.float64),
            "trial_daily_sharpes": trial_daily_sharpes,
        }

    cal_net: list[np.ndarray] = []
    cal_grs: list[np.ndarray] = []
    cal_exc: list[np.ndarray] = []
    cal_sgc: list[np.ndarray] = []
    cal_stk: list[np.ndarray] = []
    cal_yrs: list[np.ndarray] = []
    cal_hb: list[np.ndarray] = []
    cal_ph: list[np.ndarray] = []
    cal_ld: list[np.ndarray] = []

    base_net: list[np.ndarray] = []
    base_grs: list[np.ndarray] = []
    base_exc: list[np.ndarray] = []
    base_sgc: list[np.ndarray] = []
    base_stk: list[np.ndarray] = []
    base_yrs: list[np.ndarray] = []
    base_hb: list[np.ndarray] = []
    base_ph: list[np.ndarray] = []
    base_ld: list[np.ndarray] = []

    selections_by_year: list[dict[str, Any]] = []
    selected_test_years: list[int] = []
    selected_cids: list[str] = []

    for test_year in all_years[1:]:
        cutoff_iso = f"{test_year:04d}-01-01"
        cutoff_code = bisect_left(ctx.unique_dates_iso, cutoff_iso)
        best_score = -1e9
        best_cid: str | None = None
        best_train_n = 0

        for b in grid_bundles:
            # STRICT anti-leakage boundary: exit_date < Y-01-01
            tr_mask = b.exit_date_codes < cutoff_code
            tr_n = int(tr_mask.sum())
            if tr_n < 30:
                continue
            sc = _fold_train_score(ctx, b, tr_mask)
            if sc > -1e8:
                if best_cid is None or sc > best_score or (sc == best_score and b.config_id < best_cid):
                    best_score = sc
                    best_cid = b.config_id
                    best_train_n = tr_n

        if best_cid is None:
            continue

        winner = bundle_by_id[best_cid]
        selected_test_years.append(test_year)
        selected_cids.append(best_cid)

        w_test = winner.years == test_year
        if w_test.any():
            cal_net.append(winner.net_returns[w_test])
            cal_grs.append(winner.gross_returns[w_test])
            cal_exc.append(winner.exit_date_codes[w_test])
            cal_sgc.append(winner.signal_date_codes[w_test])
            cal_stk.append(winner.stock_codes[w_test])
            cal_yrs.append(winner.years[w_test])
            cal_hb.append(winner.holding_bars[w_test])
            cal_ph.append(np.full(int(w_test.sum()), winner.primary_horizon, dtype=np.int32))
            cal_ld.append(winner.exit_limit_down[w_test])

        if base_bundle is not None:
            b_test = base_bundle.years == test_year
            if b_test.any():
                base_net.append(base_bundle.net_returns[b_test])
                base_grs.append(base_bundle.gross_returns[b_test])
                base_exc.append(base_bundle.exit_date_codes[b_test])
                base_sgc.append(base_bundle.signal_date_codes[b_test])
                base_stk.append(base_bundle.stock_codes[b_test])
                base_yrs.append(base_bundle.years[b_test])
                base_hb.append(base_bundle.holding_bars[b_test])
                base_ph.append(np.full(int(b_test.sum()), base_bundle.primary_horizon, dtype=np.int32))
                base_ld.append(base_bundle.exit_limit_down[b_test])

        w_test_ret = _clean_float(float(winner.net_returns[w_test].mean()), 3) if w_test.any() else None
        selections_by_year.append(
            {
                "test_year": int(test_year),
                "train_cutoff_exclusive": cutoff_iso,
                "selected_config_id": best_cid,
                "selected_coord": list(winner.coord),
                "train_sample_count": best_train_n,
                "train_selection_score": _clean_float(best_score, 4),
                "test_sample_count": int(w_test.sum()),
                "test_avg_net_return_pct": w_test_ret,
            }
        )

    def _concat_f64(parts: list[np.ndarray]) -> np.ndarray:
        return np.concatenate(parts) if parts else np.empty(0, dtype=np.float64)

    def _concat_i32(parts: list[np.ndarray]) -> np.ndarray:
        return np.concatenate(parts) if parts else np.empty(0, dtype=np.int32)

    def _concat_b(parts: list[np.ndarray]) -> np.ndarray:
        return np.concatenate(parts) if parts else np.empty(0, dtype=bool)

    cal_oos, cal_sleeve = _summarize_oos_arrays(
        ctx,
        _concat_f64(cal_net),
        _concat_f64(cal_grs),
        _concat_i32(cal_exc),
        _concat_i32(cal_sgc),
        _concat_i32(cal_stk),
        _concat_i32(cal_yrs),
        _concat_i32(cal_hb),
        _concat_i32(cal_ph),
        _concat_b(cal_ld),
        direction=direction,
    )
    if base_bundle is not None:
        base_oos, _ = _summarize_oos_arrays(
            ctx,
            _concat_f64(base_net),
            _concat_f64(base_grs),
            _concat_i32(base_exc),
            _concat_i32(base_sgc),
            _concat_i32(base_stk),
            _concat_i32(base_yrs),
            _concat_i32(base_hb),
            _concat_i32(base_ph),
            _concat_b(base_ld),
            direction=direction,
            variant_id=base_bundle.config_id,
        )
    else:
        base_oos = _empty_oos_flat_metrics(direction=direction)

    # Latest and modal selected config metadata + post-selection L1 plateau evaluation on same OOS years
    if selected_cids:
        latest_cid = selected_cids[-1]
        cid_counts = Counter(selected_cids)
        modal_cid, modal_cnt = sorted(cid_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        stability_pct = _clean_float(modal_cnt / float(len(selected_cids)) * 100.0, 1)
        latest_b = bundle_by_id[latest_cid]
        center_coord = latest_b.coord

        sel_yr_set = set(selected_test_years)
        grid_oos_by_coord: dict[tuple[int, ...], dict[str, Any]] = {}
        for b in grid_bundles:
            # Only need center & L1 neighbors on the exact same OOS test years
            if b.coord != center_coord and sum(abs(a - c) for a, c in zip(b.coord, center_coord)) != 1:
                continue
            m_oos = np.isin(b.years, list(sel_yr_set))
            if not m_oos.any():
                grid_oos_by_coord[b.coord] = {
                    "config_id": b.config_id,
                    "sample_count": 0,
                    "avg_net_return_pct": None,
                    "profit_factor": None,
                    "win_rate_pct": None,
                    "stress_pass": None if direction == "avoid" else False,
                }
            else:
                n_o = int(m_oos.sum())
                hb_o = b.holding_bars[m_oos]
                avg_h_o = float(np.mean(hb_o)) if hb_o.size > 0 else float(b.primary_horizon)
                mo = _compute_horizon_metrics_from_codes(
                    b.net_returns[m_oos],
                    b.gross_returns[m_oos],
                    b.exit_date_codes[m_oos],
                    b.signal_date_codes[m_oos],
                    np.full(n_o, direction != "avoid", dtype=bool),
                    strategy_direction=direction,
                    horizon_days=max(1.0, avg_h_o),
                    bench_by_code=ctx.bench_by_h_code.get(b.primary_horizon),
                )
                mo["config_id"] = b.config_id
                grid_oos_by_coord[b.coord] = mo

        plateau = compute_plateau_stability(
            grid_oos_by_coord,
            center_coord,
            direction=direction,
            min_sample=30,
            min_pass_ratio=0.50,
            retention_floor_ratio=0.50,
        )
        calibrated_params = {
            "latest_config_id": latest_cid,
            "modal_config_id": modal_cid,
            "selection_stability_pct": stability_pct,
            "primary_horizon": latest_b.primary_horizon,
            "exit_policy": latest_b.exit_policy,
            "stop_pct": latest_b.stop_pct,
            "target_pct": latest_b.target_pct,
            "cooldown_days": latest_b.cooldown_days,
            "filter_tier": latest_b.params.get("filter_tier"),
            "extra_params": {k: v for k, v in latest_b.params.items() if k != "filter_tier"},
        }
    else:
        plateau = compute_plateau_stability({}, None, direction=direction)
        calibrated_params = {
            "latest_config_id": None,
            "modal_config_id": None,
            "selection_stability_pct": None,
            "primary_horizon": None,
            "exit_policy": None,
            "stop_pct": None,
            "target_pct": None,
            "cooldown_days": None,
            "filter_tier": None,
            "extra_params": {},
        }

    return {
        "baseline": base_oos,
        "calibrated": cal_oos,
        "calibrated_params": calibrated_params,
        "selections_by_year": selections_by_year,
        "selected_test_years": selected_test_years,
        "plateau_stability": plateau,
        "sleeve_daily": cal_sleeve,
        "trial_daily_sharpes": trial_daily_sharpes,
    }


def _compute_delta_dict(baseline: dict[str, Any], calibrated: dict[str, Any]) -> dict[str, Any]:
    def _diff(key: str, digits: int = 3) -> float | None:
        bv = baseline.get(key)
        cv = calibrated.get(key)
        if bv is None or cv is None:
            return None
        try:
            d = float(cv) - float(bv)
        except (TypeError, ValueError):
            return None
        return _clean_float(d, digits)

    return {
        "avg_return_pct": _diff("avg_net_return_pct", 3),
        "excess_return_pct": _diff("excess_return_pct", 3),
        "profit_factor": _diff("profit_factor", 3),
        "daily_t_stat": _diff("daily_t_stat", 3),
        "win_rate_pct": _diff("win_rate_pct", 2),
        "sleeve_max_drawdown_pct": _diff("sleeve_max_drawdown_pct", 3),
        "annualized_sharpe": _diff("annualized_sharpe", 3),
        "positive_years": int(calibrated.get("positive_years") or 0) - int(baseline.get("positive_years") or 0),
    }


# ---------------------------------------------------------------------------
# Strategy Lab 9-Family 3D Grid Specifications & Calibration
# ---------------------------------------------------------------------------


def _build_family_grid_specs(
    family: str,
    features: pd.DataFrame,
    base_masks: dict[str, pd.Series],
) -> tuple[pd.Series, list[dict[str, Any]]]:
    """Return (immutable_base_mask, list_of_grid_config_specs) for one Strategy Lab family."""
    base_id = FAMILY_BASE_VARIANT_ID[family]
    base_mask = base_masks[base_id].fillna(False)

    disc = (
        ~features["research_discontinuity"].fillna(False).astype(bool)
        if "research_discontinuity" in features.columns
        else pd.Series(True, index=features.index)
    )
    liquid = (features["volume"].fillna(0) >= 500) & disc
    research_liquid = liquid & (features["median20_traded_value_million"] >= 20.0)
    specs: list[dict[str, Any]] = []

    if family == "breakout":
        f0 = base_mask
        f1 = (
            base_mask
            & (features["median20_traded_value_million"] >= 20.0)
            & (features["close"] > features["ma60"])
            & (features["ma20"] > features["ma60"])
            & (features["day_return_pct"] <= 5.0)
            & (features["ma20_gap_pct"] <= 10.0)
            & (features["trend_regime"] != "bear")
        )
        horizons = (10, 20, 30)
        exits = (
            ("bracket_trailing", 6.0, 12.0, "bracket_6_12"),
            ("time_or_emergency_stop", 14.0, 0.0, "emerg_14"),
            ("time_or_emergency_stop", 20.0, 0.0, "emerg_20"),
        )
        filters = (("base", f0), ("trend_no_chase", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"breakout_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "boll_squeeze":
        f0 = (
            research_liquid
            & (features["prev_boll_width_pct"] < 8.0)
            & (features["close"] > features["boll_upper"])
            & (features["ma20_slope_pct"] > 0.0)
            & (features["close"] > features["ma60"])
            & (features["ma20"] > features["ma60"])
            & (features["trend_regime"] != "bear")
        )
        f1 = (
            research_liquid
            & (features["prev_boll_width_pct"] < 12.0)
            & (features["close"] > features["boll_upper"])
            & (features["ma20_slope_pct"] > 0.0)
            & (features["close"] > features["ma60"])
            & (features["ma20"] > features["ma60"])
            & features["volume_ratio"].between(1.20, 3.50)
            & features["day_return_pct"].between(0.5, 5.5)
            & (features["trend_regime"] != "bear")
        )
        horizons = (10, 20, 30)
        exits = (
            ("time_or_emergency_stop", 12.0, 0.0, "emerg_12"),
            ("time_or_emergency_stop", 18.0, 0.0, "emerg_18"),
        )
        filters = (("squeeze_lt8", f0), ("squeeze_lt12_vol", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"boll_squeeze_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "ma20_pullback":
        f0 = base_mask
        f1 = (
            base_mask
            & (features["ma60"] > features["ma120"])
            & (features["median20_traded_value_million"] >= 20.0)
            & (features["signed_volume20"] > 0.0)
            & (features["trend_regime"] != "bear")
        )
        horizons = (10, 20, 30)
        exits = (
            ("bracket_trailing", 5.0, 8.0, "bracket_5_8"),
            ("time_or_emergency_stop", 12.0, 0.0, "emerg_12"),
            ("time_or_emergency_stop", 18.0, 0.0, "emerg_18"),
        )
        filters = (("base", f0), ("long_trend_sv", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"ma20_pullback_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "floor_reversal":
        f0 = base_mask
        f1 = (
            base_mask
            & (features["median20_traded_value_million"] >= 20.0)
            & (features["close"] > features["prior20_low"] * 0.92)
        )
        horizons = (5, 20, 30)
        exits = (
            ("bracket_trailing", 5.0, 6.0, "bracket_5_6"),
            ("time_or_emergency_stop", 12.0, 0.0, "emerg_12"),
            ("time_or_emergency_stop", 18.0, 0.0, "emerg_18"),
        )
        filters = (("base", f0), ("liquid_floor", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"floor_reversal_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "distribution_warning":
        f0 = base_mask
        f1 = base_mask & ((features["close"] < features["ma5"]) | (features["trend_regime"] != "bull"))
        horizons = (3, 5, 10)
        liq_floors = ((0.0, "all_liq"), (20.0, "tv20m"))
        filters = (("base", f0), ("ma5_or_nonbull", f1))
        for i0, h in enumerate(horizons):
            for i1, (tv_min, l_lbl) in enumerate(liq_floors):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    eff_mask = f_mask if tv_min <= 0.0 else (f_mask & (features["median20_traded_value_million"] >= tv_min))
                    specs.append({
                        "config_id": f"distribution_warning_h{h}_{l_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": eff_mask,
                        "primary_horizon": h,
                        "exit_policy": "avoidance_horizon",
                        "stop_pct": 0.0,
                        "target_pct": 0.0,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl, "min_median20_tv_million": tv_min},
                    })

    elif family == "persistent_momentum":
        f0 = base_mask
        f1 = (
            base_mask
            & (features["ret126_market_pct"] >= 0.85)
            & (features["trend_regime"] != "bear")
            & features["day_return_pct"].between(-4.0, 5.0)
        )
        horizons = (20, 30, 40)
        exits = (
            ("bracket_trailing", 8.0, 16.0, "bracket_8_16"),
            ("time_or_emergency_stop", 15.0, 0.0, "emerg_15"),
            ("time_or_emergency_stop", 22.0, 0.0, "emerg_22"),
        )
        filters = (("base", f0), ("regime_top15", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"persistent_momentum_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "signed_volume_continuation":
        f0 = base_mask
        f1 = (
            base_mask
            & (features["signed_volume20"] >= 0.30)
            & (features["median20_traded_value_million"] >= 20.0)
            & (features["trend_regime"] != "bear")
        )
        horizons = (20, 30, 40)
        exits = (
            ("bracket_trailing", 7.0, 14.0, "bracket_7_14"),
            ("time_or_emergency_stop", 15.0, 0.0, "emerg_15"),
            ("time_or_emergency_stop", 22.0, 0.0, "emerg_22"),
        )
        filters = (("base", f0), ("sv30_liquid", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"signed_volume_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "trend_filtered_reversion":
        f0 = base_mask
        f1 = base_mask & (features["ret5_pct"] <= -5.0)
        horizons = (10, 20, 30)
        exits = (
            ("time_or_emergency_stop", 8.0, 0.0, "emerg_8"),
            ("time_or_emergency_stop", 14.0, 0.0, "emerg_14"),
        )
        filters = (("dip_3_10", f0), ("dip_5_10", f1))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"trend_reversion_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    elif family == "annual_high_proximity":
        # Preserve float64 for close / annual_high252
        prox = features["close"].to_numpy(dtype=np.float64) / np.where(
            features["annual_high252"].to_numpy(dtype=np.float64) > 0.0,
            features["annual_high252"].to_numpy(dtype=np.float64),
            np.nan,
        )
        f0 = base_mask
        f1 = base_mask & pd.Series((prox >= 0.97) & (prox <= 1.0), index=features.index)
        f2 = base_mask & pd.Series((prox >= 0.98) & (prox <= 1.0), index=features.index)
        horizons = (20, 30, 40)
        exits = (
            ("time_or_emergency_stop", 12.0, 0.0, "emerg_12"),
            ("time_or_emergency_stop", 18.0, 0.0, "emerg_18"),
        )
        filters = (("prox_95", f0), ("prox_97", f1), ("prox_98", f2))
        for i0, h in enumerate(horizons):
            for i1, (ep, st, tg, e_lbl) in enumerate(exits):
                for i2, (f_lbl, f_mask) in enumerate(filters):
                    specs.append({
                        "config_id": f"annual_high_h{h}_{e_lbl}_{f_lbl}",
                        "coord": (i0, i1, i2),
                        "mask": f_mask,
                        "primary_horizon": h,
                        "exit_policy": ep,
                        "stop_pct": st,
                        "target_pct": tg,
                        "cooldown_days": h,
                        "params": {"filter_tier": f_lbl},
                    })

    return base_mask, specs


# ---------------------------------------------------------------------------
# Trailing PIT industry_relative_strength & market_view_calibration
# ---------------------------------------------------------------------------


def compute_industry_relative_strength(
    features: pd.DataFrame,
    ctx: PrecomputedKlineContext,
    industry_map: dict[str, str | None],
) -> tuple[np.ndarray, np.ndarray, dict[str, float]]:
    """Compute vectorized leave-one-out trailing PIT industry_relative_strength [-100, +100].

    Returns (irs_score_arr, delta_ret20_arr, coverage_stats).
    - Strictly uses same-day trailing returns ret20_pct and ret60_pct (<= t),
      masking quarantined rows.
    - Requires >= 3 active non-quarantined stocks in the same industry on date t;
      otherwise falls back cleanly to leave-one-out market-wide peer mean (>= 3 stocks).
    - Handles missing/NULL/empty/unknown stock_basic.industry gracefully.
    """
    n = ctx.n_rows
    if n == 0:
        return (
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            {"industry_peer_coverage_pct": 0.0, "market_fallback_pct": 0.0},
        )

    # Normalize industry labels and retain industries with >= 3 total stocks
    invalid_labels = {"", "未知", "其他", "none", "null", "n/a", "nan"}
    clean_ind_by_stock: list[str | None] = []
    ind_stock_counts: Counter[str] = Counter()
    for sid in ctx.unique_stocks:
        raw = industry_map.get(sid)
        lbl = str(raw).strip() if raw is not None else ""
        if not lbl or lbl.lower() in invalid_labels:
            clean_ind_by_stock.append(None)
        else:
            clean_ind_by_stock.append(lbl)
            ind_stock_counts[lbl] += 1

    valid_inds = sorted(lbl for lbl, cnt in ind_stock_counts.items() if cnt >= 3)
    ind_to_id = {lbl: idx for idx, lbl in enumerate(valid_inds)}
    n_inds = len(valid_inds)
    stock_ind_code = np.asarray(
        [ind_to_id.get(lbl, -1) if lbl is not None else -1 for lbl in clean_ind_by_stock],
        dtype=np.int32,
    )
    row_ind = stock_ind_code[ctx.stock_codes]

    n_dates = len(ctx.unique_dates_iso)
    d_codes = ctx.date_codes
    not_disc = ~ctx.raw_disc

    def _loo_excess(ret_arr: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        fin = not_disc & np.isfinite(ret_arr)
        out = np.full(n, np.nan, dtype=np.float64)
        used_ind = np.zeros(n, dtype=bool)
        used_mkt = np.zeros(n, dtype=bool)
        if not fin.any():
            return out, used_ind, used_mkt

        # Market-wide LOO peer mean per date (scale-safe to prevent overflow sign inversion)
        f_idx = np.flatnonzero(fin)
        fd = d_codes[f_idx]
        fr = ret_arr[f_idx]
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            max_abs = float(np.max(np.abs(fr))) if fr.size > 0 else 0.0
            scale_loo = max_abs if (math.isfinite(max_abs) and max_abs > 1e100) else 1.0
            r_work = (ret_arr / scale_loo) if scale_loo != 1.0 else ret_arr
            mkt_cnt = np.bincount(fd, minlength=n_dates)
            mkt_sum = np.bincount(fd, weights=r_work[f_idx], minlength=n_dates)

            # Industry-wide LOO peer mean per (date, industry)
            if n_inds > 0:
                has_ind = fin & (row_ind >= 0)
                if has_ind.any():
                    hi_idx = np.flatnonzero(has_ind)
                    key = d_codes[hi_idx].astype(np.int64) * n_inds + row_ind[hi_idx].astype(np.int64)
                    n_keys = n_dates * n_inds
                    ind_cnt = np.bincount(key, minlength=n_keys)
                    ind_sum = np.bincount(key, weights=r_work[hi_idx], minlength=n_keys)
                    c_row = ind_cnt[key]
                    ok_ind = c_row >= 3
                    if ok_ind.any():
                        ok_rows = hi_idx[ok_ind]
                        peer_mean = (ind_sum[key[ok_ind]] - r_work[ok_rows]) / (c_row[ok_ind] - 1.0)
                        diff_u = r_work[ok_rows] - peer_mean
                        if scale_loo != 1.0:
                            raw_d = diff_u * scale_loo
                            out[ok_rows] = np.where(np.isfinite(raw_d), raw_d, np.sign(diff_u) * 1e308)
                        else:
                            out[ok_rows] = diff_u
                        used_ind[ok_rows] = True

            # Fallback to market LOO wherever industry LOO was not available
            need_mkt = fin & (~used_ind)
            if need_mkt.any():
                nm_idx = np.flatnonzero(need_mkt)
                nm_d = d_codes[nm_idx]
                mc = mkt_cnt[nm_d]
                ok_m = mc >= 3
                if ok_m.any():
                    ok_rows = nm_idx[ok_m]
                    peer_mean = (mkt_sum[nm_d[ok_m]] - r_work[ok_rows]) / (mc[ok_m] - 1.0)
                    diff_u = r_work[ok_rows] - peer_mean
                    if scale_loo != 1.0:
                        raw_d = diff_u * scale_loo
                        out[ok_rows] = np.where(np.isfinite(raw_d), raw_d, np.sign(diff_u) * 1e308)
                    else:
                        out[ok_rows] = diff_u
                    used_mkt[ok_rows] = True

        return out, used_ind, used_mkt

    ret20 = features["ret20_pct"].to_numpy(dtype=np.float64, copy=False) if "ret20_pct" in features.columns else np.full(n, np.nan)
    ret60 = features["ret60_pct"].to_numpy(dtype=np.float64, copy=False) if "ret60_pct" in features.columns else np.full(n, np.nan)

    delta20, ui20, um20 = _loo_excess(ret20)
    delta60, ui60, um60 = _loo_excess(ret60)

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        irs20 = np.clip(delta20 / 12.0 * 100.0, -100.0, 100.0)
        irs60 = np.clip(delta60 / 25.0 * 100.0, -100.0, 100.0)

    f20 = np.isfinite(irs20)
    f60 = np.isfinite(irs60)
    irs_score = np.full(n, np.nan, dtype=np.float64)
    both = f20 & f60
    only20 = f20 & (~f60)
    only60 = (~f20) & f60
    irs_score[both] = 0.5 * (irs20[both] + irs60[both])
    irs_score[only20] = irs20[only20]
    irs_score[only60] = irs60[only60]

    valid_total = int((f20 | f60).sum())
    ind_cov_n = int((ui20 | ui60).sum())
    mkt_fb_n = int(((um20 | um60) & ~(ui20 | ui60)).sum())
    cov_stats = {
        "industry_peer_coverage_pct": _clean_float(ind_cov_n / float(valid_total) * 100.0, 2) if valid_total > 0 else 0.0,
        "market_fallback_pct": _clean_float(mkt_fb_n / float(valid_total) * 100.0, 2) if valid_total > 0 else 0.0,
    }
    return irs_score, delta20, cov_stats


_MARKET_VIEW_WEIGHT_GRID: tuple[tuple[str, tuple[float, float, float, float, float]], ...] = (
    # (config_id, (trend, industry_relative_strength, signed_volume, annual_high_proximity, volatility))
    ("mv_baseline", (0.70, 0.00, 0.30, 0.00, 0.00)),
    ("mv_declared_3f", (0.50, 0.29, 0.21, 0.00, 0.00)),
    ("mv_equal_5f", (0.20, 0.20, 0.20, 0.20, 0.20)),
    ("mv_trend_heavy", (0.60, 0.20, 0.20, 0.00, 0.00)),
    ("mv_irs_heavy", (0.25, 0.50, 0.25, 0.00, 0.00)),
    ("mv_sv_heavy", (0.25, 0.25, 0.50, 0.00, 0.00)),
    ("mv_ahp_heavy", (0.15, 0.15, 0.15, 0.55, 0.00)),
    ("mv_vol_heavy", (0.10, 0.15, 0.15, 0.10, 0.50)),
    ("mv_ahp_vol_defensive", (0.00, 0.10, 0.10, 0.40, 0.40)),
    ("mv_ahp_vol_pure", (0.00, 0.00, 0.00, 0.50, 0.50)),
    ("mv_ahp_dvol_60_40", (0.00, 0.00, 0.00, 0.60, 0.40)),
    ("mv_irs_ahp_vol", (0.00, 0.30, 0.00, 0.35, 0.35)),
    ("mv_sv_ahp_vol", (0.00, 0.00, 0.30, 0.35, 0.35)),
    ("mv_irs_sv_ahp", (0.00, 0.35, 0.30, 0.35, 0.00)),
    ("mv_irs_vol", (0.00, 0.45, 0.00, 0.00, 0.55)),
    ("mv_sv_vol", (0.00, 0.00, 0.45, 0.00, 0.55)),
    ("mv_trend_ahp", (0.45, 0.00, 0.00, 0.55, 0.00)),
    ("mv_trend_vol", (0.45, 0.00, 0.00, 0.00, 0.55)),
    ("mv_trend_irs_ahp", (0.30, 0.30, 0.00, 0.40, 0.00)),
    ("mv_trend_irs_vol", (0.30, 0.30, 0.00, 0.00, 0.40)),
    ("mv_balanced_no_trend", (0.00, 0.25, 0.25, 0.25, 0.25)),
    ("mv_ahp_tilt_vol", (0.00, 0.00, 0.00, 0.65, 0.35)),
    ("mv_vol_tilt_ahp", (0.00, 0.00, 0.00, 0.35, 0.65)),
    ("mv_quality_leader", (0.10, 0.20, 0.10, 0.35, 0.25)),
    ("mv_flow_leader", (0.15, 0.25, 0.30, 0.20, 0.10)),
    ("mv_low_vol_only", (0.00, 0.00, 0.00, 0.30, 0.70)),
)
_MV_FACTOR_NAMES: tuple[str, ...] = (
    "trend",
    "industry_relative_strength",
    "signed_volume",
    "annual_high_proximity",
    "volatility",
)


def _calibrate_market_view(
    features: pd.DataFrame,
    ctx: PrecomputedKlineContext,
    mv_hist: dict[str, np.ndarray],
    irs_score: np.ndarray,
    irs_cov_stats: dict[str, float],
    *,
    use_adjusted: bool,
) -> tuple[dict[str, Any], np.ndarray]:
    """Expanding yearly walk-forward weight calibration for market_view (strict max_exit_ord < Y-01-01).

    Uses downside semi-volatility20 + 0.75-centered annual_high_proximity, selects
    candidates by composite economic return spread (5d & 20d Q5-Q1) plus Newey-West
    lag-adjusted RankIC IR, and records cross-trial IC-IR variance and effective N
    for unbiased Deflated Sharpe evaluation.
    """
    n = ctx.n_rows
    n_dates = len(ctx.unique_dates_iso)
    if n == 0 or n_dates < 20 or not mv_hist:
        return {
            "status": "insufficient",
            "primary_horizon": "5d",
            "trial_count": 0,
            "factor_diagnostics": {},
            "baseline_weights": dict(zip(_MV_FACTOR_NAMES, _MARKET_VIEW_WEIGHT_GRID[0][1])),
            "calibrated_weights": None,
            "baseline": None,
            "calibrated": None,
            "delta": None,
            "selections_by_year": [],
            "nw_effective_n": None,
            "trial_ic_ir_variance": None,
            "two_sided_p_value": None,
            "fdr_q_value": None,
            "deflated_sharpe_prob": None,
            "passes_bonferroni_t": False,
            "promotion_decision": "diagnostic_only",
            "reason_codes": ["insufficient_market_view_history"],
            "pit_caveats": [],
        }, np.empty(0, dtype=np.float64)

    e_o = ctx.eval_open if use_adjusted else ctx.raw_open
    e_c = ctx.eval_close if use_adjusted else ctx.raw_close
    e_disc = ctx.eval_disc if use_adjusted else ctx.raw_disc
    e_seg = ctx.eval_seg if use_adjusted else ctx.raw_seg

    # 5 trailing PIT factors in [-100, +100], NaN on missing or quarantined rows
    f_trend = np.asarray(mv_hist.get("trend_score", np.full(n, np.nan)), dtype=np.float64).copy()
    f_sv = np.asarray(mv_hist.get("signed_volume_score", np.full(n, np.nan)), dtype=np.float64).copy()
    f_irs = irs_score.copy()

    # annual_high_proximity (float64, centered at strategy_lab.ANNUAL_HIGH_PROXIMITY_CENTER)
    ah252 = features["annual_high252"].to_numpy(dtype=np.float64, copy=False) if "annual_high252" in features.columns else np.full(n, np.nan)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ratio_ah = np.where((ah252 > 0.0) & (~e_disc), ctx.raw_close / ah252, np.nan)
        f_ahp = np.where(
            np.isfinite(ratio_ah),
            np.clip(
                (ratio_ah - strategy_lab.ANNUAL_HIGH_PROXIMITY_CENTER)
                / strategy_lab.ANNUAL_HIGH_PROXIMITY_HALF_WIDTH
                * 100.0,
                -100.0,
                100.0,
            ),
            np.nan,
        )

    # volatility (defensive low downside semi-volatility centered cross-sectional rank per date)
    if "downside_volatility20" in features.columns:
        vol20 = features["downside_volatility20"].to_numpy(dtype=np.float64, copy=False)
    elif "volatility20" in features.columns:
        vol20 = features["volatility20"].to_numpy(dtype=np.float64, copy=False)
    else:
        vol20 = np.full(n, np.nan)
    f_vol = np.full(n, np.nan, dtype=np.float64)

    # Sort row indices by date_code ONCE for fast O(N) per-date cross-sections
    date_order = np.argsort(ctx.date_codes, kind="mergesort")
    d_sorted = ctx.date_codes[date_order]
    d_bounds = np.searchsorted(d_sorted, np.arange(n_dates + 1, dtype=np.int32))

    # Populate low-downside-volatility centered rank per date
    for dc in range(n_dates):
        s_i, e_i = int(d_bounds[dc]), int(d_bounds[dc + 1])
        if e_i - s_i < 2:
            continue
        rows_d = date_order[s_i:e_i]
        v_d = vol20[rows_d]
        ok_v = (~e_disc[rows_d]) & np.isfinite(v_d)
        m_v = int(ok_v.sum())
        if m_v < 2:
            continue
        ok_rows = rows_d[ok_v]
        vals = v_d[ok_v]
        ord_v = vals.argsort(kind="mergesort")
        sa = vals[ord_v]
        ranks = np.empty(m_v, dtype=np.float64)
        eq_adj = sa[1:] == sa[:-1]
        if not eq_adj.any():
            ranks[ord_v] = np.arange(1.0, m_v + 1.0, dtype=np.float64)
        else:
            diff = np.empty(m_v + 1, dtype=bool)
            diff[0] = True
            diff[m_v] = True
            diff[1:m_v] = ~eq_adj
            bnds = np.flatnonzero(diff)
            st_b = bnds[:-1]
            en_b = bnds[1:]
            avg_r = 0.5 * (st_b + en_b + 1.0)
            ranks[ord_v] = np.repeat(avg_r, en_b - st_b)
        f_vol[ok_rows] = (1.0 - 2.0 * (ranks - 1.0) / float(m_v - 1)) * 100.0

    # Mask quarantined rows across all 5 factors
    for arr_f in (f_trend, f_irs, f_sv, f_ahp, f_vol):
        arr_f[e_disc] = np.nan

    factors = (f_trend, f_irs, f_sv, f_ahp, f_vol)
    fin_flags = tuple(np.isfinite(a) for a in factors)

    # Precompute forward open-to-close returns for horizons (1, 5, 10, 20)
    mv_horizons = (1, 5, 10, 20)
    fwd_ret_by_h: dict[int, np.ndarray] = {}
    idx_all = np.arange(n, dtype=np.int32)
    for h in mv_horizons:
        ret_h = np.full(n, np.nan, dtype=np.float64)
        valid_pos = idx_all + h < n
        vp = idx_all[valid_pos]
        same_stk = ctx.stock_codes[vp + h] == ctx.stock_codes[vp]
        vp = vp[same_stk]
        if vp.size > 0:
            mv_bar_lim_up = (
                ctx.eval_bar_is_entry_limit_up
                if (use_adjusted and ctx.eval_bar_is_entry_limit_up is not None)
                else ctx.bar_is_entry_limit_up
            )
            ok_s = (
                (~e_disc[vp])
                & (e_seg[vp + h] == e_seg[vp])
                & (ctx.raw_vol[vp] >= 500.0)
                & (ctx.raw_vol[vp + 1] > 0.0)
                & (~mv_bar_lim_up[vp])
                & np.isfinite(e_o[vp + 1])
                & (e_o[vp + 1] > 0.0)
                & np.isfinite(e_c[vp + h])
                & (e_c[vp + h] > 0.0)
            )
            ok_vp = vp[ok_s]
            if ok_vp.size > 0:
                with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                    raw_r = (e_c[ok_vp + h] / e_o[ok_vp + 1] - 1.0) * 100.0
                    ret_h[ok_vp] = np.where(np.isfinite(raw_r), raw_r, np.nan)
        fwd_ret_by_h[h] = ret_h

    # Strict calendar-gap-only anti-leakage boundaries per date: max_exit_ord_5d & max_exit_ord_20d.
    # Breaks ONLY on stock_changed or calendar gap > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS.
    max_gap_days = int(strategy_lab.RESEARCH_MAX_CONSECUTIVE_GAP_DAYS)
    gap_break = np.empty(n, dtype=bool)
    gap_break[0] = True
    if n > 1:
        gap_break[1:] = (
            (ctx.stock_codes[1:] != ctx.stock_codes[:-1])
            | ((ctx.date_ordinals[1:] - ctx.date_ordinals[:-1]) > max_gap_days)
        )
    gap_seg = np.cumsum(gap_break, dtype=np.int32) - 1
    seg_starts = np.flatnonzero(gap_break)
    seg_ends = np.empty_like(seg_starts)
    if seg_starts.size > 1:
        seg_ends[:-1] = seg_starts[1:] - 1
    seg_ends[-1] = n - 1
    seg_end_ord_by_seg = ctx.date_ordinals[seg_ends]

    def _build_max_exit_ord(horizon_bars: int) -> np.ndarray:
        worst_ord = (seg_end_ord_by_seg[gap_seg] + max_gap_days).astype(np.int32, copy=True)
        if n > horizon_bars:
            same_gap = gap_seg[:-horizon_bars] == gap_seg[horizon_bars:]
            idx_same = np.flatnonzero(same_gap)
            if idx_same.size > 0:
                worst_ord[idx_same] = ctx.date_ordinals[idx_same + horizon_bars]
        out_ord = np.full(n_dates, np.iinfo(np.int32).max, dtype=np.int32)
        for dc in range(n_dates):
            s_i, e_i = int(d_bounds[dc]), int(d_bounds[dc + 1])
            if e_i > s_i:
                out_ord[dc] = int(worst_ord[date_order[s_i:e_i]].max())
        return out_ord

    max_exit_ord_5d = _build_max_exit_ord(5)
    max_exit_ord_20d = _build_max_exit_ord(20)
    del gap_break, gap_seg, seg_starts, seg_ends, seg_end_ord_by_seg
    date_years = np.fromiter((int(d_s[:4]) for d_s in ctx.unique_dates_iso), dtype=np.int32, count=n_dates)

    # Pre-zero NaN entries once so _composite_score avoids per-config np.where allocations.
    clean_factors = tuple(np.where(fin_f, f_arr, 0.0) for f_arr, fin_f in zip(factors, fin_flags))
    fin_floats = tuple(fin_f.astype(np.float64) for fin_f in fin_flags)

    # Helper: compute composite renormalized score for a weight vector (never zero-filling missing factors)
    def _composite_score(weights: tuple[float, float, float, float, float]) -> np.ndarray:
        num = np.zeros(n, dtype=np.float64)
        den = np.zeros(n, dtype=np.float64)
        for w, cf, ff in zip(weights, clean_factors, fin_floats):
            if w <= 0.0:
                continue
            num += w * cf
            den += w * ff
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(den > 1e-12, num / den, np.nan)

    ret5 = fwd_ret_by_h[5]
    ret20 = fwd_ret_by_h[20]

    def _build_date_ret_slices(ret_arr: np.ndarray) -> list[tuple[int, np.ndarray, np.ndarray]]:
        r_fin = np.isfinite(ret_arr)
        slices: list[tuple[int, np.ndarray, np.ndarray]] = []
        for dc in range(n_dates):
            s_i, e_i = int(d_bounds[dc]), int(d_bounds[dc + 1])
            if e_i - s_i < 5:
                continue
            rows_d = date_order[s_i:e_i]
            m_r = r_fin[rows_d]
            if int(m_r.sum()) < 5:
                continue
            rd = rows_d[m_r]
            slices.append((dc, rd, ret_arr[rd]))
        return slices

    ret5_slices = _build_date_ret_slices(ret5)
    ret5_y20_slices = [ret20[rd] for _, rd, _ in ret5_slices]
    ret5_y20_fin = [np.isfinite(y20) for y20 in ret5_y20_slices]
    ret5_y20_all_fin = [bool(m20.all()) for m20 in ret5_y20_fin]

    def _daily_stats_for_score(
        score_arr: np.ndarray,
        ret_arr: np.ndarray,
        pre_slices: list[tuple[int, np.ndarray, np.ndarray]] | None = None,
        *,
        compute_sp20: bool = False,
    ) -> dict[str, np.ndarray]:
        p_ic = np.full(n_dates, np.nan, dtype=np.float64)
        s_ic = np.full(n_dates, np.nan, dtype=np.float64)
        top_q = np.full(n_dates, np.nan, dtype=np.float64)
        bot_q = np.full(n_dates, np.nan, dtype=np.float64)
        spd = np.full(n_dates, np.nan, dtype=np.float64)
        sp20 = np.full(n_dates, np.nan, dtype=np.float64) if compute_sp20 else None
        bull_r = np.full(n_dates, np.nan, dtype=np.float64)
        bear_r = np.full(n_dates, np.nan, dtype=np.float64)
        bb_spd = np.full(n_dates, np.nan, dtype=np.float64)
        dir_hits = np.zeros(n_dates, dtype=np.int64)
        dir_cnt = np.zeros(n_dates, dtype=np.int64)

        slices = pre_slices if pre_slices is not None else _build_date_ret_slices(ret_arr)
        for s_idx, (dc, rd, y_all) in enumerate(slices):
            x_all = score_arr[rd]
            m_s = np.isfinite(x_all)
            all_x_fin = bool(m_s.all())
            if not all_x_fin:
                if int(m_s.sum()) < 5:
                    continue
                x = x_all[m_s]
                y = y_all[m_s]
            else:
                x = x_all
                y = y_all
            pv, sv, qt = _daily_ic_and_quintiles(x, y, min_cross_section=5)
            if pv is not None:
                p_ic[dc] = pv
            if sv is not None:
                s_ic[dc] = sv
            if qt is not None:
                top_q[dc], bot_q[dc], spd[dc] = qt
            if sp20 is not None:
                y20_all = ret5_y20_slices[s_idx]
                if all_x_fin and ret5_y20_all_fin[s_idx]:
                    x20, y20 = x, y20_all
                else:
                    m20 = (m_s & ret5_y20_fin[s_idx]) if not all_x_fin else ret5_y20_fin[s_idx]
                    if int(m20.sum()) >= 5:
                        x20, y20 = x_all[m20], y20_all[m20]
                    else:
                        x20 = None
                        y20 = None
                if x20 is not None:
                    m_cnt = int(x20.size)
                    k_q = max(1, m_cnt // 5)
                    idx_hi = np.argpartition(x20, m_cnt - k_q)[m_cnt - k_q :]
                    idx_lo = np.argpartition(x20, k_q - 1)[:k_q]
                    sp20[dc] = float(y20[idx_hi].mean()) - float(y20[idx_lo].mean())
            bm = x > 0.0
            sm = x < 0.0
            n_b = int(bm.sum())
            n_s = int(sm.sum())
            if n_b > 0:
                bull_r[dc] = float(np.dot(bm, y)) / float(n_b)
            if n_s > 0:
                bear_r[dc] = float(np.dot(sm, y)) / float(n_s)
            if n_b > 0 and n_s > 0:
                bb_spd[dc] = bull_r[dc] - bear_r[dc]
            nz_cnt = n_b + n_s
            if nz_cnt > 0:
                dir_cnt[dc] = nz_cnt
                dir_hits[dc] = int(((bm & (y > 0.0)) | (sm & (y < 0.0))).sum())
        res_d: dict[str, np.ndarray] = {
            "pearson": p_ic,
            "spearman": s_ic,
            "top_q": top_q,
            "bot_q": bot_q,
            "spread": spd,
            "bull_r": bull_r,
            "bear_r": bear_r,
            "bb_spread": bb_spd,
            "dir_hits": dir_hits,
            "dir_cnt": dir_cnt,
        }
        if sp20 is not None:
            res_d["spread_20d"] = sp20
        return res_d

    daily_by_cid: dict[str, dict[str, np.ndarray]] = {}
    daily20_spread_by_cid: dict[str, np.ndarray] = {}
    score_by_cid: dict[str, np.ndarray] = {}
    for cid, w_vec in _MARKET_VIEW_WEIGHT_GRID:
        sc_arr = _composite_score(w_vec)
        st_cid = _daily_stats_for_score(sc_arr, ret5, pre_slices=ret5_slices, compute_sp20=True)
        daily_by_cid[cid] = st_cid
        daily20_spread_by_cid[cid] = st_cid["spread_20d"]
        if cid == "mv_baseline":
            score_by_cid[cid] = sc_arr

    # Expanding yearly walk-forward across trading calendar years (independent of future IC existence)
    uniq_years = sorted(set(int(y) for y in date_years.tolist()))

    if len(uniq_years) < 2:
        return {
            "status": "insufficient",
            "primary_horizon": "5d",
            "trial_count": len(_MARKET_VIEW_WEIGHT_GRID),
            "factor_diagnostics": {},
            "baseline_weights": dict(zip(_MV_FACTOR_NAMES, _MARKET_VIEW_WEIGHT_GRID[0][1])),
            "calibrated_weights": None,
            "baseline": None,
            "calibrated": None,
            "delta": None,
            "selections_by_year": [],
            "nw_effective_n": None,
            "trial_ic_ir_variance": None,
            "two_sided_p_value": None,
            "fdr_q_value": None,
            "deflated_sharpe_prob": None,
            "passes_bonferroni_t": False,
            "promotion_decision": "diagnostic_only",
            "reason_codes": ["oos_years_insufficient"],
            "pit_caveats": [
                "leave_one_out_industry_relative_strength_uses_stock_basic_industry",
                "missing_chip_valuation_theme_factors_not_zero_filled",
            ],
        }, np.empty(0, dtype=np.float64)

    w_map = dict(_MARKET_VIEW_WEIGHT_GRID)
    selections_by_year: list[dict[str, Any]] = []
    oos_date_mask = np.zeros(n_dates, dtype=bool)
    cal_daily_p = np.full(n_dates, np.nan, dtype=np.float64)
    cal_daily_s = np.full(n_dates, np.nan, dtype=np.float64)
    cal_daily_tq = np.full(n_dates, np.nan, dtype=np.float64)
    cal_daily_bq = np.full(n_dates, np.nan, dtype=np.float64)
    cal_daily_sp = np.full(n_dates, np.nan, dtype=np.float64)
    cal_daily_bb = np.full(n_dates, np.nan, dtype=np.float64)
    cal_dir_hits = np.zeros(n_dates, dtype=np.int64)
    cal_dir_cnt = np.zeros(n_dates, dtype=np.int64)

    selected_cid_by_year: dict[int, str] = {}

    for test_year in uniq_years[1:]:
        cutoff_iso = f"{test_year:04d}-01-01"
        cutoff_ord = date(test_year, 1, 1).toordinal()
        # STRICT anti-leakage: every stock's worst-case calendar exit on training date d must be < Y-01-01
        tr_dates_5d = max_exit_ord_5d < cutoff_ord
        tr_dates_20d = max_exit_ord_20d < cutoff_ord

        best_key: tuple[int, float, float, str] | None = None
        best_cid: str | None = None
        best_tr_days = 0
        best_tr_ir = 0.0
        best_tr_ic = 0.0

        for cid, _ in _MARKET_VIEW_WEIGHT_GRID:
            d_cid = daily_by_cid[cid]
            s_arr = d_cid["spearman"]
            tr_vals = s_arr[tr_dates_5d & np.isfinite(s_arr)]
            n_tr = int(tr_vals.size)
            if n_tr < 20:
                continue
            ic_mean = float(tr_vals.mean())
            _, nw_ir, _ = _newey_west_ic_stats(tr_vals, max_lag=5)
            ir_eff = float(nw_ir) if (nw_ir is not None and math.isfinite(nw_ir)) else 0.0

            sp5_arr = d_cid["spread"]
            sp5_vals = sp5_arr[tr_dates_5d & np.isfinite(sp5_arr)]
            sp5_mean = float(sp5_vals.mean()) if sp5_vals.size >= 10 else 0.0

            bb_arr = d_cid["bb_spread"]
            bb_vals = bb_arr[tr_dates_5d & np.isfinite(bb_arr)]
            bb_mean = float(bb_vals.mean()) if bb_vals.size >= 10 else 0.0

            sp20_arr = daily20_spread_by_cid[cid]
            sp20_vals = sp20_arr[tr_dates_20d & np.isfinite(sp20_arr)]
            sp20_mean = float(sp20_vals.mean()) if sp20_vals.size >= 20 else 0.0

            # Economic composite: NW-adjusted 5d RankIC-IR + 5d & 20d Q5-Q1 return spread.
            # Prefer candidates that are positive on all three directional axes (IC, Q5-Q1, Bull-Bear).
            econ_tier = 1 if (ic_mean > 0.0 and sp5_mean > 0.0 and bb_mean > 0.0) else 0
            composite = ir_eff + 0.50 * sp5_mean + 0.35 * sp20_mean
            key = (econ_tier, composite, ic_mean, cid)
            if best_key is None or (key[0], key[1], key[2]) > (best_key[0], best_key[1], best_key[2]) or (
                key[0] == best_key[0] and key[1] == best_key[1] and key[2] == best_key[2] and cid < best_key[3]
            ):
                best_key = key
                best_cid = cid
                best_tr_days = n_tr
                best_tr_ir = ir_eff
                best_tr_ic = ic_mean

        if best_cid is None:
            continue

        selected_cid_by_year[test_year] = best_cid
        te_dates = date_years == test_year
        oos_date_mask |= te_dates

        wd = daily_by_cid[best_cid]
        cal_daily_p[te_dates] = wd["pearson"][te_dates]
        cal_daily_s[te_dates] = wd["spearman"][te_dates]
        cal_daily_tq[te_dates] = wd["top_q"][te_dates]
        cal_daily_bq[te_dates] = wd["bot_q"][te_dates]
        cal_daily_sp[te_dates] = wd["spread"][te_dates]
        cal_daily_bb[te_dates] = wd["bb_spread"][te_dates]
        cal_dir_hits[te_dates] = wd["dir_hits"][te_dates]
        cal_dir_cnt[te_dates] = wd["dir_cnt"][te_dates]

        te_s = wd["spearman"][te_dates & np.isfinite(wd["spearman"])]
        selections_by_year.append(
            {
                "test_year": int(test_year),
                "train_cutoff_exclusive": cutoff_iso,
                "selected_config_id": best_cid,
                "selected_weights": dict(zip(_MV_FACTOR_NAMES, w_map[best_cid])),
                "train_ic_days": best_tr_days,
                "train_spearman_rank_ic": _clean_float(best_tr_ic, 4),
                "train_ic_ir": _clean_float(best_tr_ir, 4),
                "test_ic_days": int(te_s.size),
                "test_spearman_rank_ic": _clean_float(float(te_s.mean()), 4) if te_s.size > 0 else None,
            }
        )

    def _summarize_mv_panel(
        p_arr: np.ndarray,
        s_arr: np.ndarray,
        tq_arr: np.ndarray,
        bq_arr: np.ndarray,
        sp_arr: np.ndarray,
        bb_arr: np.ndarray,
        dh_arr: np.ndarray,
        dc_arr: np.ndarray,
        mask_d: np.ndarray,
        *,
        nw_lag: int = 5,
    ) -> dict[str, Any]:
        ms = mask_d & np.isfinite(s_arr)
        mp = mask_d & np.isfinite(p_arr)
        mq = mask_d & np.isfinite(sp_arr)
        mb = mask_d & np.isfinite(bb_arr)
        s_v = s_arr[ms]
        p_v = p_arr[mp]
        tq_v = tq_arr[mq]
        bq_v = bq_arr[mq]
        sp_v = sp_arr[mq]
        bb_v = bb_arr[mb]
        ic_days = int(s_v.size)
        spearman = float(s_v.mean()) if ic_days > 0 else None
        pearson = float(p_v.mean()) if p_v.size > 0 else None
        ic_ir: float | None = None
        naive_ic_t: float | None = None
        nw_ic_t: float | None = None
        nw_eff_n: float | None = None
        if ic_days >= 2:
            sd = float(np.std(s_v, ddof=1))
            if sd > 1e-12:
                ic_ir = float(s_v.mean()) / sd
                naive_ic_t = ic_ir * math.sqrt(float(ic_days))
            nw_t, _, eff_n = _newey_west_ic_stats(s_v, max_lag=nw_lag)
            nw_ic_t = nw_t if nw_t is not None else naive_ic_t
            nw_eff_n = eff_n
        tot_dc = int(dc_arr[mask_d].sum())
        tot_dh = int(dh_arr[mask_d].sum())
        hit_rate = (tot_dh / float(tot_dc) * 100.0) if tot_dc > 0 else None
        spread_hit = (float((sp_v > 0.0).mean()) * 100.0) if sp_v.size > 0 else None

        pos_y = 0
        tot_y = 0
        for yr in sorted(set(int(y) for y in date_years[ms].tolist())):
            ys = s_arr[ms & (date_years == yr)]
            if ys.size > 0:
                tot_y += 1
                if float(ys.mean()) > 0.0:
                    pos_y += 1

        return {
            "ic_day_count": ic_days,
            "pearson_ic": _clean_float(pearson, 4),
            "spearman_rank_ic": _clean_float(spearman, 4),
            "ic_ir": _clean_float(ic_ir, 4),
            "ic_t_stat": _clean_float(nw_ic_t, 3),
            "naive_ic_t_stat": _clean_float(naive_ic_t, 3),
            "nw_effective_n": _clean_float(nw_eff_n, 2),
            "top_quintile_return_pct": _clean_float(float(tq_v.mean()), 3) if tq_v.size > 0 else None,
            "bottom_quintile_return_pct": _clean_float(float(bq_v.mean()), 3) if bq_v.size > 0 else None,
            "top_bottom_spread_pct": _clean_float(float(sp_v.mean()), 3) if sp_v.size > 0 else None,
            "bull_bear_spread_pct": _clean_float(float(bb_v.mean()), 3) if bb_v.size > 0 else None,
            "hit_rate_pct": _clean_float(hit_rate, 2),
            "spread_hit_rate_pct": _clean_float(spread_hit, 2),
            "positive_years": pos_y,
            "years_tested": tot_y,
        }

    base_d = daily_by_cid["mv_baseline"]
    base_summary = _summarize_mv_panel(
        base_d["pearson"], base_d["spearman"], base_d["top_q"], base_d["bot_q"],
        base_d["spread"], base_d["bb_spread"], base_d["dir_hits"], base_d["dir_cnt"], oos_date_mask,
        nw_lag=5,
    )
    cal_summary = _summarize_mv_panel(
        cal_daily_p, cal_daily_s, cal_daily_tq, cal_daily_bq,
        cal_daily_sp, cal_daily_bb, cal_dir_hits, cal_dir_cnt, oos_date_mask,
        nw_lag=5,
    )

    # Cross-trial empirical IC-IR variance across all market_view weight-grid trials on OOS dates
    mv_trial_irs: list[float] = []
    for cid, _ in _MARKET_VIEW_WEIGHT_GRID:
        s_cid = daily_by_cid[cid]["spearman"]
        vals = s_cid[oos_date_mask & np.isfinite(s_cid)]
        if vals.size >= 20:
            sd_c = float(np.std(vals, ddof=1))
            if math.isfinite(sd_c) and sd_c > 1e-12:
                ir_c = float(vals.mean()) / sd_c
                if math.isfinite(ir_c):
                    mv_trial_irs.append(ir_c)
    trial_ic_ir_var: float | None = None
    if len(mv_trial_irs) >= 2:
        v_mv = float(np.var(np.asarray(mv_trial_irs, dtype=np.float64), ddof=1))
        if math.isfinite(v_mv) and v_mv > 0.0:
            trial_ic_ir_var = v_mv

    # Multi-horizon breakdown (1d, 5d, 10d, 20d) for baseline and stitched calibrated OOS score
    cal_oos_score = np.full(n, np.nan, dtype=np.float64)
    if selected_cid_by_year:
        for cid_u in set(selected_cid_by_year.values()):
            sc_u = score_by_cid.get(cid_u)
            if sc_u is None:
                sc_u = _composite_score(w_map[cid_u])
            yrs_u = [yr for yr, c in selected_cid_by_year.items() if c == cid_u]
            m_u = np.isin(ctx.years, yrs_u)
            cal_oos_score[m_u] = sc_u[m_u]

    base_by_h: dict[str, dict[str, Any]] = {}
    cal_by_h: dict[str, dict[str, Any]] = {}
    base_sc = score_by_cid["mv_baseline"]
    h_keys = ("ic_day_count", "pearson_ic", "spearman_rank_ic", "ic_ir", "top_bottom_spread_pct", "bull_bear_spread_pct", "hit_rate_pct")
    for h in mv_horizons:
        hk = f"{h}d"
        if h == 5:
            base_by_h[hk] = {k: base_summary[k] for k in h_keys}
            cal_by_h[hk] = {k: cal_summary[k] for k in h_keys}
        else:
            bd_h = _daily_stats_for_score(base_sc, fwd_ret_by_h[h])
            cd_h = _daily_stats_for_score(cal_oos_score, fwd_ret_by_h[h])
            bs_h = _summarize_mv_panel(
                bd_h["pearson"], bd_h["spearman"], bd_h["top_q"], bd_h["bot_q"],
                bd_h["spread"], bd_h["bb_spread"], bd_h["dir_hits"], bd_h["dir_cnt"],
                oos_date_mask, nw_lag=h,
            )
            cs_h = _summarize_mv_panel(
                cd_h["pearson"], cd_h["spearman"], cd_h["top_q"], cd_h["bot_q"],
                cd_h["spread"], cd_h["bb_spread"], cd_h["dir_hits"], cd_h["dir_cnt"],
                oos_date_mask, nw_lag=h,
            )
            base_by_h[hk] = {k: bs_h[k] for k in h_keys}
            cal_by_h[hk] = {k: cs_h[k] for k in h_keys}

    base_summary["by_horizon"] = base_by_h
    cal_summary["by_horizon"] = cal_by_h

    # Standalone per-factor diagnostics on OOS dates
    factor_diag: dict[str, Any] = {}
    for fname, f_arr in zip(_MV_FACTOR_NAMES, factors):
        fd = _daily_stats_for_score(f_arr, ret5, pre_slices=ret5_slices)
        fs = _summarize_mv_panel(
            fd["pearson"], fd["spearman"], fd["top_q"], fd["bot_q"],
            fd["spread"], fd["bb_spread"], fd["dir_hits"], fd["dir_cnt"],
            oos_date_mask, nw_lag=5,
        )
        cov_pct = _clean_float(float(np.isfinite(f_arr).mean()) * 100.0, 2) if n > 0 else 0.0
        entry: dict[str, Any] = {
            "coverage_pct": cov_pct,
            "ic_day_count": fs["ic_day_count"],
            "spearman_rank_ic": fs["spearman_rank_ic"],
            "ic_ir": fs["ic_ir"],
            "top_bottom_spread_pct": fs["top_bottom_spread_pct"],
            "bull_bear_spread_pct": fs["bull_bear_spread_pct"],
            "hit_rate_pct": fs["hit_rate_pct"],
        }
        if fname == "industry_relative_strength":
            entry["industry_peer_coverage_pct"] = irs_cov_stats["industry_peer_coverage_pct"]
            entry["market_fallback_pct"] = irs_cov_stats["market_fallback_pct"]
        factor_diag[fname] = entry

    latest_w = dict(zip(_MV_FACTOR_NAMES, w_map[selections_by_year[-1]["selected_config_id"]])) if selections_by_year else None
    delta = {
        "spearman_rank_ic": _clean_float(cal_summary["spearman_rank_ic"] - base_summary["spearman_rank_ic"], 4)
        if cal_summary["spearman_rank_ic"] is not None and base_summary["spearman_rank_ic"] is not None
        else None,
        "ic_ir": _clean_float(cal_summary["ic_ir"] - base_summary["ic_ir"], 4)
        if cal_summary["ic_ir"] is not None and base_summary["ic_ir"] is not None
        else None,
        "top_bottom_spread_pct": _clean_float(cal_summary["top_bottom_spread_pct"] - base_summary["top_bottom_spread_pct"], 3)
        if cal_summary["top_bottom_spread_pct"] is not None and base_summary["top_bottom_spread_pct"] is not None
        else None,
        "bull_bear_spread_pct": _clean_float(cal_summary["bull_bear_spread_pct"] - base_summary["bull_bear_spread_pct"], 3)
        if cal_summary["bull_bear_spread_pct"] is not None and base_summary["bull_bear_spread_pct"] is not None
        else None,
        "hit_rate_pct": _clean_float(cal_summary["hit_rate_pct"] - base_summary["hit_rate_pct"], 2)
        if cal_summary["hit_rate_pct"] is not None and base_summary["hit_rate_pct"] is not None
        else None,
    }

    oos_daily_ic_vec = cal_daily_s[oos_date_mask & np.isfinite(cal_daily_s)]
    insufficient_reasons: list[str] = []
    if cal_summary["years_tested"] < 2:
        insufficient_reasons.append("oos_years_insufficient")
    if cal_summary["ic_day_count"] < 20:
        insufficient_reasons.append("oos_ic_days_insufficient")
    status = "ready" if not insufficient_reasons else "insufficient"

    return {
        "status": status,
        "primary_horizon": "5d",
        "trial_count": len(_MARKET_VIEW_WEIGHT_GRID),
        "factor_diagnostics": factor_diag,
        "baseline_weights": dict(zip(_MV_FACTOR_NAMES, _MARKET_VIEW_WEIGHT_GRID[0][1])),
        "calibrated_weights": latest_w,
        "baseline": base_summary,
        "calibrated": cal_summary,
        "delta": delta,
        "selections_by_year": selections_by_year,
        "nw_effective_n": cal_summary.get("nw_effective_n"),
        "trial_ic_ir_variance": _clean_float(trial_ic_ir_var, 6),
        "two_sided_p_value": None,
        "fdr_q_value": None,
        "deflated_sharpe_prob": None,
        "passes_bonferroni_t": False,
        "promotion_decision": "diagnostic_only",
        "reason_codes": insufficient_reasons,
        "pit_caveats": [
            "leave_one_out_industry_relative_strength_uses_stock_basic_industry",
            "missing_chip_valuation_theme_factors_not_zero_filled",
        ],
    }, oos_daily_ic_vec


# ---------------------------------------------------------------------------
# Predeclared Better Taiwan Candidate Strategies (6 Candidates x 2x2x2 Grids)
# ---------------------------------------------------------------------------


def augment_candidate_features(
    features: pd.DataFrame,
    ctx: PrecomputedKlineContext,
    delta_ret20: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute strictly trailing PIT auxiliary features for the 6 predeclared candidate strategies."""
    n = ctx.n_rows
    if n == 0:
        empty = np.empty(0, dtype=np.float64)
        return {
            "volatility20_market_pct": empty,
            "atr14_pct": empty,
            "atr14_pct_med60": empty,
            "boll_width_med60": empty,
            "downside_vol20_market_pct": empty,
            "upper_shadow_ratio": empty,
            "industry_rs_20d": empty,
            "industry_rs_pct": empty,
        }

    # Reconstruct contiguous segment key (matching strategy_lab.py:742-759)
    stock_changed = np.empty(n, dtype=bool)
    stock_changed[0] = True
    if n > 1:
        stock_changed[1:] = ctx.stock_codes[1:] != ctx.stock_codes[:-1]
    seg_changed = stock_changed | ctx.raw_disc
    seg_key_series = pd.Series(np.cumsum(seg_changed, dtype=np.int32), index=features.index)

    def _seg_shift_1(arr: np.ndarray) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        if n > 1:
            same = ~seg_changed[1:]
            out[1:] = np.where(same, arr[:-1], np.nan)
        out[seg_changed] = np.nan
        return out

    # 1. Cross-sectional percentile ranks by date
    vol20_s = features["volatility20"].where(~ctx.raw_disc) if "volatility20" in features.columns else pd.Series(np.nan, index=features.index)
    vol20_pct = vol20_s.groupby(features["date"]).rank(pct=True, method="average").to_numpy(dtype=np.float64)

    # 2. atr14_pct & 1-bar-shifted trailing 60d median strictly within segment (min_periods=40)
    atr14 = features["atr14"].to_numpy(dtype=np.float64, copy=False) if "atr14" in features.columns else np.full(n, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        atr14_pct = np.where((ctx.raw_close > 0.0) & (~ctx.raw_disc), atr14 / ctx.raw_close * 100.0, np.nan)
    atr14_prev = _seg_shift_1(atr14_pct)
    atr14_med60 = strategy_lab._series_rolling(
        pd.Series(atr14_prev, index=features.index, dtype=np.float64),
        seg_key_series,
        60,
        40,
        "median",
    ).to_numpy(dtype=np.float64)

    # 3. Trailing 60d median of prev_boll_width_pct strictly within segment (min_periods=40)
    pbw = (
        features["prev_boll_width_pct"].where(~ctx.raw_disc).to_numpy(dtype=np.float64, copy=True)
        if "prev_boll_width_pct" in features.columns
        else np.full(n, np.nan)
    )
    pbw[seg_changed] = np.nan
    boll_med60 = strategy_lab._series_rolling(
        pd.Series(pbw, index=features.index, dtype=np.float64),
        seg_key_series,
        60,
        40,
        "median",
    ).to_numpy(dtype=np.float64)

    # 4. Trailing 20d downside RMS volatility strictly within segment & cross-sectional rank
    day_ret = features["day_return_pct"].to_numpy(dtype=np.float64, copy=False) if "day_return_pct" in features.columns else np.full(n, np.nan)
    neg_sq = np.where((~seg_changed) & (~ctx.raw_disc) & np.isfinite(day_ret), np.minimum(0.0, day_ret) ** 2, np.nan)
    dvol20 = np.sqrt(
        strategy_lab._series_rolling(
            pd.Series(neg_sq, index=features.index, dtype=np.float64),
            seg_key_series,
            20,
            15,
            "mean",
        ).to_numpy(dtype=np.float64)
    )
    dvol20_pct = (
        pd.Series(dvol20, index=features.index)
        .groupby(features["date"])
        .rank(pct=True, method="average")
        .to_numpy(dtype=np.float64)
    )

    # 5. Upper shadow ratio
    body_top = np.maximum(ctx.raw_open, ctx.raw_close)
    bar_rng = np.maximum(ctx.raw_high - ctx.raw_low, 1e-9)
    upper_shadow = np.where(~ctx.raw_disc, np.clip((ctx.raw_high - body_top) / bar_rng, 0.0, 1.0), np.nan)

    # 6. PIT industry_rs_20d & cross-sectional rank
    irs20_s = pd.Series(delta_ret20, index=features.index).where(~ctx.raw_disc)
    irs_pct = irs20_s.groupby(features["date"]).rank(pct=True, method="average").to_numpy(dtype=np.float64)

    return {
        "volatility20_market_pct": vol20_pct,
        "atr14_pct": atr14_pct,
        "atr14_pct_med60": atr14_med60,
        "boll_width_med60": boll_med60,
        "downside_vol20_market_pct": dvol20_pct,
        "upper_shadow_ratio": upper_shadow,
        "industry_rs_20d": delta_ret20,
        "industry_rs_pct": irs_pct,
    }


_CANDIDATE_META: tuple[tuple[str, str, str, str, str], ...] = (
    ("low_vol_52w_leader", "低波動年度高點領漲", "annual_high_proximity", "long", "time_or_emergency_stop"),
    ("industry_rs_trend_leader", "產業相對強弱趨勢領漲", "signed_volume_continuation", "long", "time_or_emergency_stop"),
    ("vcp_liquidity_breakout", "波動收斂流動性突破 (VCP)", "boll_squeeze", "long", "time_or_emergency_stop"),
    ("trend_pullback_vol_dryup_hold20", "長多量縮拉回趨勢持有", "ma20_pullback", "long", "time_or_emergency_stop"),
    ("multi_horizon_momentum_quality", "多週期高品質動能", "persistent_momentum", "long", "time_or_emergency_stop"),
    ("overextended_volume_climax_avoid", "高檔爆量上影警示 (避險)", "distribution_warning", "avoid", "avoidance_horizon"),
)


def _evaluate_candidate_strategies(
    features: pd.DataFrame,
    ctx: PrecomputedKlineContext,
    aux: dict[str, np.ndarray],
    *,
    use_adjusted: bool,
) -> tuple[list[dict[str, Any]], list[np.ndarray], list[float], int]:
    """Evaluate all 6 predeclared Taiwan candidate strategies (8-point 2x2x2 grids each)."""
    if ctx.n_rows == 0:
        out_empty: list[dict[str, Any]] = []
        for cid, disp, ref_fam, direction, ep in _CANDIDATE_META:
            empty_oos = _empty_oos_flat_metrics(direction=direction)
            out_empty.append(
                {
                    "strategy_id": cid,
                    "display_name": disp,
                    "reference_family": ref_fam,
                    "direction": direction,
                    "exit_policy": ep,
                    "status": "insufficient",
                    "grid_trial_count": 0,
                    "oos_metrics": empty_oos,
                    "sample_count": 0,
                    "avg_return_pct": None,
                    "avg_net_return_pct": None,
                    "excess_return_pct": None,
                    "profit_factor": None,
                    "daily_t_stat": None,
                    "stress_pass": None if direction == "avoid" else False,
                    "positive_years": 0,
                    "years_tested": 0,
                    "calibrated_params": None,
                    "selections_by_year": [],
                    "plateau_stability": compute_plateau_stability({}, None, direction=direction),
                    "two_sided_p_value": None,
                    "fdr_q_value": None,
                    "deflated_sharpe_prob": None,
                    "passes_bonferroni_t": False,
                    "promotion_decision": "diagnostic_only",
                    "reason_codes": ["oos_sample_insufficient"],
                }
            )
        return out_empty, [np.empty(0, dtype=np.float64)] * len(_CANDIDATE_META), [], 0

    disc = ctx.raw_disc
    vol = ctx.raw_vol
    close = ctx.raw_close
    open_p = ctx.raw_open
    med_tv = features["median20_traded_value_million"].to_numpy(dtype=np.float64, copy=False)
    ma20 = features["ma20"].to_numpy(dtype=np.float64, copy=False)
    ma60 = features["ma60"].to_numpy(dtype=np.float64, copy=False)
    ma120 = features["ma120"].to_numpy(dtype=np.float64, copy=False)
    ma120_20 = features["ma120_20d_ago"].to_numpy(dtype=np.float64, copy=False)
    ah252 = features["annual_high252"].to_numpy(dtype=np.float64, copy=False)
    ma20_slope = features["ma20_slope_pct"].to_numpy(dtype=np.float64, copy=False)
    ma20_gap = features["ma20_gap_pct"].to_numpy(dtype=np.float64, copy=False)
    day_ret = features["day_return_pct"].to_numpy(dtype=np.float64, copy=False)
    ret5 = features["ret5_pct"].to_numpy(dtype=np.float64, copy=False)
    ret60 = features["ret60_pct"].to_numpy(dtype=np.float64, copy=False)
    ret126_pct = features["ret126_market_pct"].to_numpy(dtype=np.float64, copy=False)
    pos_m6 = features["positive_months_6"].to_numpy(dtype=np.float64, copy=False)
    sv20 = features["signed_volume20"].to_numpy(dtype=np.float64, copy=False)
    vol_ratio = features["volume_ratio"].to_numpy(dtype=np.float64, copy=False)
    prior60_hi = features["prior60_high"].to_numpy(dtype=np.float64, copy=False)
    pbw = features["prev_boll_width_pct"].to_numpy(dtype=np.float64, copy=False)
    non_bear = (features["trend_regime"].to_numpy() != "bear")

    base_liq20 = (~disc) & (vol >= 500.0) & (med_tv >= 20.0)
    base_liq30 = (~disc) & (vol >= 500.0) & (med_tv >= 30.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        prox252 = np.where(ah252 > 0.0, close / ah252, np.nan)

    results: list[dict[str, Any]] = []
    sleeves: list[np.ndarray] = []
    all_trial_sharpes: list[float] = []
    total_cand_trials = 0

    for cand_id, disp, ref_fam, direction, exit_policy in _CANDIDATE_META:
        grid_bundles: list[GridTradeBundle] = []

        if cand_id == "low_vol_52w_leader":
            for i0, prox_min in enumerate((0.94, 0.96)):
                for i1, vol_max in enumerate((0.50, 0.65)):
                    m_base = (
                        base_liq30
                        & (prox252 >= prox_min)
                        & (prox252 <= 1.0)
                        & (close > ma60)
                        & (ma60 > ma120)
                        & (aux["volatility20_market_pct"] <= vol_max)
                        & (day_ret <= 6.0)
                    )
                    for i2, h in enumerate((20, 30)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_p{int(prox_min*100)}_v{int(vol_max*100)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=15.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"prox_min": prox_min, "vol_pct_max": vol_max, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        elif cand_id == "industry_rs_trend_leader":
            for i0, rs_min in enumerate((0.70, 0.80)):
                for i1, sv_min in enumerate((0.10, 0.20)):
                    m_base = (
                        base_liq20
                        & (aux["industry_rs_pct"] >= rs_min)
                        & (aux["industry_rs_20d"] > 0.0)
                        & (close > ma20)
                        & (ma20 > ma60)
                        & (ma20_slope > 0.0)
                        & (sv20 >= sv_min)
                        & non_bear
                        & (day_ret >= -3.0)
                        & (day_ret <= 5.5)
                    )
                    for i2, h in enumerate((15, 20)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_rs{int(rs_min*100)}_sv{int(sv_min*100)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=15.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"rs_min": rs_min, "sv_min": sv_min, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        elif cand_id == "vcp_liquidity_breakout":
            for i0, atr_ratio in enumerate((0.85, 0.95)):
                for i1, vr_min in enumerate((1.20, 1.50)):
                    m_base = (
                        base_liq20
                        & (aux["atr14_pct"] <= atr_ratio * aux["atr14_pct_med60"])
                        & (pbw <= aux["boll_width_med60"])
                        & (close >= prior60_hi * 0.99)
                        & (close > ma60)
                        & (ma20_slope > 0.0)
                        & (vol_ratio >= vr_min)
                        & (day_ret >= 0.5)
                        & (day_ret <= 5.5)
                        & non_bear
                    )
                    for i2, h in enumerate((20, 30)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_atr{int(atr_ratio*100)}_vr{int(vr_min*100)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=15.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"atr_ratio": atr_ratio, "vr_min": vr_min, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        elif cand_id == "trend_pullback_vol_dryup_hold20":
            for i0, gap_max in enumerate((2.0, 3.5)):
                for i1, vd_max in enumerate((0.80, 0.95)):
                    m_base = (
                        base_liq20
                        & (close > ma60)
                        & (ma60 > ma120)
                        & (ma120 > ma120_20)
                        & (ma20_slope > 0.0)
                        & (ma20_gap >= -2.5)
                        & (ma20_gap <= gap_max)
                        & (vol_ratio <= vd_max)
                        & (sv20 > 0.0)
                        & (day_ret > -4.0)
                    )
                    for i2, h in enumerate((20, 30)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_g{int(gap_max*10)}_vd{int(vd_max*100)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=15.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"gap_max": gap_max, "vd_max": vd_max, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        elif cand_id == "multi_horizon_momentum_quality":
            for i0, mom_min in enumerate((0.75, 0.85)):
                for i1, dvol_max in enumerate((0.55, 0.70)):
                    m_base = (
                        base_liq20
                        & (ret60 > 0.0)
                        & (ret126_pct >= mom_min)
                        & (pos_m6 >= 4.0)
                        & (close > ma60)
                        & (aux["downside_vol20_market_pct"] <= dvol_max)
                        & (day_ret >= -4.0)
                        & (day_ret <= 5.0)
                    )
                    for i2, h in enumerate((20, 30)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_m{int(mom_min*100)}_dv{int(dvol_max*100)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=15.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"mom_min": mom_min, "dvol_max": dvol_max, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        elif cand_id == "overextended_volume_climax_avoid":
            for i0, ret5_min in enumerate((10.0, 12.0)):
                for i1, vc_min in enumerate((1.8, 2.2)):
                    m_base = (
                        base_liq20
                        & ((ret5 >= ret5_min) | (ma20_gap >= 15.0))
                        & (vol_ratio >= vc_min)
                        & ((close < open_p) | (aux["upper_shadow_ratio"] >= 0.40))
                    )
                    for i2, h in enumerate((5, 10)):
                        grid_bundles.append(
                            simulate_grid_trades(
                                ctx, m_base,
                                config_id=f"{cand_id}_r{int(ret5_min)}_vc{int(vc_min*10)}_h{h}",
                                coord=(i0, i1, i2),
                                direction=direction,
                                primary_horizon=h,
                                stop_pct=0.0,
                                target_pct=0.0,
                                cooldown_days=h,
                                exit_policy=exit_policy,
                                params={"ret5_min": ret5_min, "vc_min": vc_min, "horizon": h},
                                use_adjusted=use_adjusted,
                            )
                        )

        wf = _run_nested_walk_forward_grid(ctx, grid_bundles, base_bundle=None, direction=direction)
        oos = wf["calibrated"]
        total_cand_trials += len(grid_bundles)
        all_trial_sharpes.extend(wf["trial_daily_sharpes"])
        sleeves.append(wf["sleeve_daily"])

        results.append(
            {
                "strategy_id": cand_id,
                "display_name": disp,
                "reference_family": ref_fam,
                "direction": direction,
                "exit_policy": exit_policy,
                "status": oos["status"],
                "grid_trial_count": len(grid_bundles),
                "oos_metrics": oos,
                "sample_count": oos["sample_count"],
                "avg_return_pct": oos["avg_return_pct"],
                "avg_net_return_pct": oos["avg_net_return_pct"],
                "excess_return_pct": oos["excess_return_pct"],
                "profit_factor": oos["profit_factor"],
                "daily_t_stat": oos["daily_t_stat"],
                "stress_pass": oos["stress_pass"],
                "positive_years": oos["positive_years"],
                "years_tested": oos["years_tested"],
                "calibrated_params": wf["calibrated_params"],
                "selections_by_year": wf["selections_by_year"],
                "plateau_stability": wf["plateau_stability"],
                "two_sided_p_value": None,
                "fdr_q_value": None,
                "deflated_sharpe_prob": None,
                "passes_bonferroni_t": False,
                "promotion_decision": "diagnostic_only",
                "reason_codes": [],
            }
        )
        # Drop bundles immediately before next candidate to keep RAM flat
        del grid_bundles

    return results, sleeves, all_trial_sharpes, total_cand_trials


# ---------------------------------------------------------------------------
# 12-Screener Single-Pass In-Memory Calibration
# ---------------------------------------------------------------------------


def _screener_forward_outcome(
    price_index: ForwardPriceIndex,
    sid: str,
    d_iso: str,
    horizon: int,
    direction: str,
    use_adjusted: bool,
) -> tuple[float, float, str] | None:
    """Return (net_return_pct, gross_return_pct, exit_date_iso) for one screener signal, or None."""
    ser = price_index.get(sid)
    if ser is None:
        return None
    idx = ser.date_to_idx.get(d_iso)
    if idx is None or idx + horizon >= len(ser.dates):
        return None
    adj_on = use_adjusted and ser.adjusted_applied
    e_o = ser.eval_opens if adj_on else ser.opens
    e_h = ser.eval_highs if adj_on else ser.highs
    e_l = ser.eval_lows if adj_on else ser.lows
    e_c = ser.eval_closes if adj_on else ser.closes
    disc = ser.eval_discontinuity if adj_on else ser.discontinuity
    seg = ser.eval_segment_id if adj_on else ser.segment_id
    if disc[idx] or seg[idx + horizon] != seg[idx]:
        return None
    entry_idx = idx + 1
    eo = float(e_o[entry_idx])
    eh = float(e_h[entry_idx])
    el = float(e_l[entry_idx])
    prev_c = float(e_c[idx])
    if not math.isfinite(eo) or eo <= 0.0 or round(eo, 8) <= 0.0 or ser.volumes[entry_idx] <= 0.0:
        return None
    is_long = direction != "avoid"
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        if is_long and math.isfinite(prev_c) and prev_c > 0.0 and eh == el:
            lim_bound = prev_c * 1.095
            if math.isfinite(lim_bound) and round(eo, 8) >= lim_bound:
                return None
        ec = float(e_c[idx + horizon])
        if not (math.isfinite(ec) and ec > 0.0):
            return None
        exit_iso = ser.dates[idx + horizon]
        ratio = ec / eo
        if not math.isfinite(ratio):
            return None
        if not is_long:
            ret = -((ratio - 1.0) * 100.0)
            if not math.isfinite(ret):
                return None
            return ret, ret, exit_iso
        gross = (ratio - 1.0) * 100.0
        slip_buy = 1.0 + SLIPPAGE_BPS_PER_SIDE / 10000.0
        slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0
        net = (ratio * (slip_sell / slip_buy) - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
        if not (math.isfinite(net) and math.isfinite(gross)):
            return None
        return net, gross, exit_iso


def _unavailable_screener_entry(
    sid: str,
    primary_horizon: int,
    reason: str,
    pit_caveats: list[str] | None = None,
) -> dict[str, Any]:
    disp, _, direction = STRATEGY_METADATA[sid]
    empty = _empty_oos_flat_metrics(direction=direction)
    return {
        "strategy_id": sid,
        "display_name": disp,
        "direction": direction,
        "primary_horizon": f"{primary_horizon}d",
        "status": "unavailable",
        "reason": reason,
        "evaluation_mode": "unavailable",
        "evaluated_trading_days": 0,
        "evaluated_dates": 0,
        "total_window_dates": 0,
        "sampling_stride": 1,
        "split_date": None,
        "sample_depth_warning": (
            f"Only 0 trading days evaluated (< {MIN_SCREENER_PROMOTION_DAYS} trading-day minimum): "
            f"unavailable ({reason}); forced to diagnostic_only."
        ),
        "grid_trial_count": 0,
        "baseline": empty,
        "calibrated": empty,
        "baseline_params": None,
        "calibrated_params": None,
        "delta": _compute_delta_dict(empty, empty),
        "baseline_cross_sectional": None,
        "calibrated_cross_sectional": None,
        "plateau_stability": compute_plateau_stability({}, None, direction=direction),
        "two_sided_p_value": None,
        "fdr_q_value": None,
        "deflated_sharpe_prob": None,
        "passes_bonferroni_t": False,
        "promotion_decision": "diagnostic_only",
        "reason_codes": ["unavailable_or_missing_data", "sample_depth_below_250_trading_days"],
        "pit_caveats": list(pit_caveats or []),
    }


def _evaluate_screener_grid(
    sid: str,
    *,
    primary_horizon: int,
    eval_dates: list[date],
    total_window_dates: int,
    sampling_stride: int,
    grid_configs: list[dict[str, Any]],
    # Each config has: config_id, coord, params, records: list[(d_iso, stock_id, dir, score, include_primary)]
    price_index: ForwardPriceIndex,
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
    pit_caveats: list[str],
) -> tuple[dict[str, Any], np.ndarray, list[float]]:
    """Run anti-leakage chronological split or yearly WF across a screener's 6-point grid."""
    disp, _, direction = STRATEGY_METADATA[sid]
    eval_isos = [d.isoformat() for d in eval_dates]
    n_eval_days = len(eval_isos)
    depth_warning = (
        f"Evaluated on {n_eval_days} trading days (< {MIN_SCREENER_PROMOTION_DAYS} trading-day minimum; "
        f"total available window={total_window_dates}d, stride={sampling_stride}); "
        "results are diagnostic_only and cannot be promoted."
        if n_eval_days < MIN_SCREENER_PROMOTION_DAYS
        else None
    )

    if n_eval_days < 2:
        entry = _unavailable_screener_entry(sid, primary_horizon, "insufficient_evaluated_dates", pit_caveats)
        entry["evaluated_trading_days"] = n_eval_days
        entry["evaluated_dates"] = n_eval_days
        entry["total_window_dates"] = total_window_dates
        entry["sampling_stride"] = sampling_stride
        entry["sample_depth_warning"] = depth_warning or entry["sample_depth_warning"]
        return entry, np.empty(0, dtype=np.float64), []

    bench_map = daily_bench_by_h.get(primary_horizon, {})

    # Pre-resolve forward outcomes for all unique (stock_id, d_iso, trade_dir) pairs ONCE
    outcome_cache: dict[tuple[str, str, str], tuple[float, float, str] | None] = {}
    for cfg in grid_configs:
        for d_iso, st_id, t_dir, _sc, _inc in cfg["records"]:
            key = (st_id, d_iso, t_dir)
            if key not in outcome_cache:
                outcome_cache[key] = _screener_forward_outcome(
                    price_index, st_id, d_iso, primary_horizon, t_dir, use_adjusted
                )

    # Convert each config's primary records to compact tuple arrays
    resolved_by_cid: dict[str, dict[str, Any]] = {}
    for cfg in grid_configs:
        s_dates: list[str] = []
        e_dates: list[str] = []
        s_stocks: list[str] = []
        t_dirs: list[str] = []
        nets: list[float] = []
        grss: list[float] = []
        ic_dates: list[str] = []
        ic_scores: list[float] = []
        ic_rets: list[float] = []
        for d_iso, st_id, t_dir, sc, inc_p in cfg["records"]:
            oc = outcome_cache.get((st_id, d_iso, t_dir))
            if oc is None:
                continue
            net_r, grs_r, ex_iso = oc
            if inc_p:
                s_dates.append(d_iso)
                e_dates.append(ex_iso)
                s_stocks.append(st_id)
                t_dirs.append(t_dir)
                nets.append(net_r)
                grss.append(grs_r)
            if sc is not None and not isinstance(sc, bool):
                sc_f = float(sc)
                if math.isfinite(sc_f):
                    ic_dates.append(d_iso)
                    ic_score = -sc_f if direction == "avoid" else sc_f
                    ic_scores.append(ic_score)
                    # Use signed gross forward stock return for cross-sectional IC
                    raw_fwd = -grs_r if t_dir == "avoid" else grs_r
                    ic_rets.append(raw_fwd)
        resolved_by_cid[cfg["config_id"]] = {
            "cfg": cfg,
            "s_dates": np.asarray(s_dates, dtype=object),
            "e_dates": np.asarray(e_dates, dtype=object),
            "s_stocks": np.asarray(s_stocks, dtype=object),
            "t_dirs": np.asarray(t_dirs, dtype=object),
            "nets": np.asarray(nets, dtype=np.float64),
            "grss": np.asarray(grss, dtype=np.float64),
            "ic_dates": ic_dates,
            "ic_scores": ic_scores,
            "ic_rets": ic_rets,
        }

    def _score_subset(res: dict[str, Any], mask: np.ndarray) -> tuple[dict[str, Any], np.ndarray]:
        if not mask.any():
            return _empty_oos_flat_metrics(direction=direction), np.empty(0, dtype=np.float64)
        n_r = res["nets"][mask]
        g_r = res["grss"][mask]
        ed = res["e_dates"][mask]
        sd = res["s_dates"][mask]
        td = res["t_dirs"][mask]
        st = res["s_stocks"][mask]
        m = compute_horizon_metrics(
            n_r, g_r, ed, sd,
            trade_directions=td,
            strategy_direction=direction,
            horizon_days=float(primary_horizon),
            benchmark_by_date=bench_map,
        )
        yrs = np.asarray([int(str(x)[:4]) for x in sd], dtype=np.int32)
        pos_y, tot_y = _yearly_consistency_from_arrays(n_r, yrs)
        avg_net = m.get("avg_net_return_pct")
        flat = {
            "sample_count": int(m["sample_count"]),
            "status": "ready" if int(m["sample_count"]) >= 30 else "insufficient",
            "win_rate_pct": m["win_rate_pct"],
            "win_rate_ci95": m["win_rate_ci95"],
            "avg_gross_return_pct": m["avg_gross_return_pct"],
            "avg_return_pct": avg_net,
            "avg_net_return_pct": avg_net,
            "median_net_return_pct": m["median_net_return_pct"],
            "p10_net_return_pct": m["p10_net_return_pct"],
            "worst_net_return_pct": m["worst_net_return_pct"],
            "benchmark_return_pct": m["benchmark_return_pct"],
            "excess_return_pct": m["excess_return_pct"],
            "profit_factor": m["profit_factor"],
            "payoff_ratio": m["payoff_ratio"],
            "daily_t_stat": m["daily_t_stat"],
            "exit_day_count": int(m["exit_day_count"]),
            "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
            "annualized_sharpe": m["annualized_sharpe"],
            "annualized_sortino": m["annualized_sortino"],
            "stress_avg_net_return_pct": m["stress_avg_net_return_pct"],
            "stress_pass": m["stress_pass"],
            "avg_holding_days": float(primary_horizon),
            "positive_years": pos_y,
            "years_tested": tot_y,
            "distinct_stocks": int(len(set(st.tolist()))),
            "exit_limit_down_locked": 0,
        }
        # Daily sleeve vector
        _, inv = np.unique(np.asarray(ed, dtype="<U10"), return_inverse=True)
        d_sums = np.bincount(inv, weights=n_r)
        k_bar = float(n_r.size) / float(max(1, d_sums.size))
        sleeve = d_sums / (float(primary_horizon) * k_bar)
        return flat, sleeve

    def _summarize_cs_by_date(
        by_date: dict[str, tuple[list[float], list[float]]],
    ) -> dict[str, Any] | None:
        if not by_date:
            return None
        p_ics: list[float] = []
        s_ics: list[float] = []
        tqs: list[float] = []
        bqs: list[float] = []
        sps: list[float] = []
        for xs, ys in by_date.values():
            pv, sv, qt = _daily_ic_and_quintiles(
                np.asarray(xs, dtype=np.float64),
                np.asarray(ys, dtype=np.float64),
                min_cross_section=5,
            )
            if pv is not None:
                p_ics.append(pv)
            if sv is not None:
                s_ics.append(sv)
            if qt is not None:
                tqs.append(qt[0])
                bqs.append(qt[1])
                sps.append(qt[2])
        if not s_ics and not p_ics:
            return None
        ic_ir = None
        if len(s_ics) >= 2:
            sd = float(np.std(s_ics, ddof=1))
            if sd > 1e-12:
                ic_ir = float(np.mean(s_ics)) / sd
        return {
            "ic_day_count": len(s_ics),
            "pearson_ic": _clean_float(float(np.mean(p_ics)), 4) if p_ics else None,
            "spearman_rank_ic": _clean_float(float(np.mean(s_ics)), 4) if s_ics else None,
            "ic_ir": _clean_float(ic_ir, 4),
            "top_bottom_spread_pct": _clean_float(float(np.mean(sps)), 3) if sps else None,
        }

    def _cs_on_dates(res: dict[str, Any], allowed_dates: set[str]) -> dict[str, Any] | None:
        if not res["ic_dates"]:
            return None
        by_date: dict[str, tuple[list[float], list[float]]] = {}
        for d_s, sc, rt in zip(res["ic_dates"], res["ic_scores"], res["ic_rets"]):
            if d_s in allowed_dates:
                xs, ys = by_date.setdefault(d_s, ([], []))
                xs.append(sc)
                ys.append(rt)
        return _summarize_cs_by_date(by_date)

    def _cs_stitched(cid_by_yr: dict[str, str], allowed_dates: set[str]) -> dict[str, Any] | None:
        by_date: dict[str, tuple[list[float], list[float]]] = {}
        for yr_s, cid_y in cid_by_yr.items():
            res_y = resolved_by_cid[cid_y]
            if not res_y["ic_dates"]:
                continue
            for d_s, sc, rt in zip(res_y["ic_dates"], res_y["ic_scores"], res_y["ic_rets"]):
                if d_s[:4] == yr_s and d_s in allowed_dates:
                    xs, ys = by_date.setdefault(d_s, ([], []))
                    xs.append(sc)
                    ys.append(rt)
        return _summarize_cs_by_date(by_date)

    # Chronological 50/50 split-sample (or yearly WF when >= 250 evaluated days and >= 2 years)
    distinct_years = sorted(set(int(d[:4]) for d in eval_isos))
    use_yearly_wf = n_eval_days >= MIN_SCREENER_PROMOTION_DAYS and len(distinct_years) >= 2
    base_cfg = grid_configs[0]
    base_cid = base_cfg["config_id"]
    trial_sharpes: list[float] = []
    for res in resolved_by_cid.values():
        nets_arr = np.asarray(res["nets"], dtype=np.float64)
        fin_n = np.isfinite(nets_arr)
        if int(fin_n.sum()) >= 5:
            ed_fin = np.asarray(res["e_dates"], dtype="<U10")[fin_n]
            r_fin = nets_arr[fin_n]
            _, inv = np.unique(ed_fin, return_inverse=True)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                sc_r = float(np.max(np.abs(r_fin))) if r_fin.size > 0 else 0.0
                if sc_r > 0.0 and math.isfinite(sc_r):
                    ds = np.bincount(inv, weights=r_fin / sc_r)
                    if ds.size >= 5:
                        sr_val = _safe_daily_sharpe(ds)
                        if sr_val is not None:
                            trial_sharpes.append(sr_val)

    sel_cid_by_yr: dict[str, str] = {}
    if use_yearly_wf:
        eval_mode = "walk_forward"
        split_date_iso = None
        sel_cids: list[str] = []
        oos_dates_set: set[str] = set()
        # Collect per-year OOS indices
        cal_parts: list[tuple[dict[str, Any], np.ndarray]] = []
        base_parts: list[tuple[dict[str, Any], np.ndarray]] = []
        for yr in distinct_years[1:]:
            cut = f"{yr:04d}-01-01"
            best_cid = base_cid
            best_sc = -1e9
            for cfg in grid_configs:
                res = resolved_by_cid[cfg["config_id"]]
                tr_m = np.asarray([str(x) < cut for x in res["e_dates"]], dtype=bool)
                if int(tr_m.sum()) < 30:
                    continue
                tm, _ = _score_subset(res, tr_m)
                sc = float(strategy_lab._robust_selection_score(tm))
                if sc > best_sc:
                    best_sc = sc
                    best_cid = cfg["config_id"]
            sel_cids.append(best_cid)
            yr_str = f"{yr:04d}"
            sel_cid_by_yr[yr_str] = best_cid
            oos_dates_set.update(d for d in eval_isos if d[:4] == yr_str)
            wr = resolved_by_cid[best_cid]
            cal_parts.append((wr, np.asarray([str(x)[:4] == yr_str for x in wr["s_dates"]], dtype=bool)))
            br = resolved_by_cid[base_cid]
            base_parts.append((br, np.asarray([str(x)[:4] == yr_str for x in br["s_dates"]], dtype=bool)))

        def _stitch(parts: list[tuple[dict[str, Any], np.ndarray]]) -> tuple[dict[str, Any], np.ndarray]:
            merged = {
                "nets": np.concatenate([r["nets"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=np.float64),
                "grss": np.concatenate([r["grss"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=np.float64),
                "e_dates": np.concatenate([r["e_dates"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=object),
                "s_dates": np.concatenate([r["s_dates"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=object),
                "t_dirs": np.concatenate([r["t_dirs"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=object),
                "s_stocks": np.concatenate([r["s_stocks"][m] for r, m in parts if m.any()]) if any(m.any() for _, m in parts) else np.empty(0, dtype=object),
            }
            return _score_subset(merged, np.ones(merged["nets"].size, dtype=bool))

        base_oos, _ = _stitch(base_parts)
        cal_oos, cal_sleeve = _stitch(cal_parts)
        winner_cid = sel_cids[-1] if sel_cids else base_cid
    else:
        eval_mode = "split_sample"
        split_date_iso = eval_isos[n_eval_days // 2]
        oos_dates_set = {d for d in eval_isos if d >= split_date_iso}

        # Select best config strictly on train: signal_date < split_date AND exit_date < split_date
        winner_cid = base_cid
        best_tr_score = -1e9
        min_tr_n = 10
        for cfg in grid_configs:
            res = resolved_by_cid[cfg["config_id"]]
            tr_m = np.asarray(
                [str(sd) < split_date_iso and str(ed) < split_date_iso for sd, ed in zip(res["s_dates"], res["e_dates"])],
                dtype=bool,
            )
            tr_n = int(tr_m.sum())
            if tr_n < min_tr_n:
                continue
            tm, _ = _score_subset(res, tr_m)
            avg_r = _metric_avg_return(tm)
            sc = (avg_r if avg_r is not None else -99.0) * (tr_n / (tr_n + 20.0))
            if sc > best_tr_score:
                best_tr_score = sc
                winner_cid = cfg["config_id"]

        br = resolved_by_cid[base_cid]
        bm_oos = np.asarray([str(x) >= split_date_iso for x in br["s_dates"]], dtype=bool)
        base_oos, _ = _score_subset(br, bm_oos)

        wr = resolved_by_cid[winner_cid]
        wm_oos = np.asarray([str(x) >= split_date_iso for x in wr["s_dates"]], dtype=bool)
        cal_oos, cal_sleeve = _score_subset(wr, wm_oos)

    # Plateau stability across grid on OOS dates
    winner_cfg = next(c for c in grid_configs if c["config_id"] == winner_cid)
    grid_oos_map: dict[tuple[int, ...], dict[str, Any]] = {}
    for cfg in grid_configs:
        res = resolved_by_cid[cfg["config_id"]]
        m_o = np.asarray([str(x) in oos_dates_set for x in res["s_dates"]], dtype=bool)
        mo, _ = _score_subset(res, m_o)
        mo["config_id"] = cfg["config_id"]
        grid_oos_map[cfg["coord"]] = mo

    min_nb_sample = 30 if use_yearly_wf else 10
    plateau = compute_plateau_stability(
        grid_oos_map,
        winner_cfg["coord"],
        direction=direction,
        min_sample=min_nb_sample,
        min_pass_ratio=0.50,
        retention_floor_ratio=0.50,
    )

    base_cs = _cs_on_dates(resolved_by_cid[base_cid], oos_dates_set)
    cal_cs = (
        _cs_stitched(sel_cid_by_yr, oos_dates_set)
        if use_yearly_wf
        else _cs_on_dates(resolved_by_cid[winner_cid], oos_dates_set)
    )

    status = "ready" if cal_oos["sample_count"] >= 30 else "insufficient"
    entry = {
        "strategy_id": sid,
        "display_name": disp,
        "direction": direction,
        "primary_horizon": f"{primary_horizon}d",
        "status": status,
        "reason": None,
        "evaluation_mode": eval_mode,
        "evaluated_trading_days": n_eval_days,
        "evaluated_dates": n_eval_days,
        "total_window_dates": total_window_dates,
        "sampling_stride": sampling_stride,
        "split_date": split_date_iso,
        "sample_depth_warning": depth_warning,
        "grid_trial_count": len(grid_configs),
        "baseline": base_oos,
        "calibrated": cal_oos,
        "baseline_params": base_cfg["params"],
        "calibrated_params": winner_cfg["params"],
        "delta": _compute_delta_dict(base_oos, cal_oos),
        "baseline_cross_sectional": base_cs,
        "calibrated_cross_sectional": cal_cs,
        "plateau_stability": plateau,
        "two_sided_p_value": None,
        "fdr_q_value": None,
        "deflated_sharpe_prob": None,
        "passes_bonferroni_t": False,
        "promotion_decision": "diagnostic_only",
        "reason_codes": [],
        "pit_caveats": list(pit_caveats),
    }
    return entry, cal_sleeve, trial_sharpes


def _calibrate_screeners_phase1(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    price_index: ForwardPriceIndex,
    equity_sids: set[str],
    *,
    as_of_d: date,
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, np.ndarray],
    list[float],
    int,
    ForwardPriceIndex,
    list[Any],
]:
    """Run screeners 1-11 (no features/mv_hist needed) and extract compact ETF-only price index."""
    kline_cols = table_columns.get("kline_technical", set())
    has_kd_cols = {"kd_k", "kd_d"} <= kline_cols
    has_ma20_cols = {"ma20", "ma20_slope_pct"} <= kline_cols

    end_iso = as_of_d.isoformat()
    all_eq_dates_set: set[date] = set()
    active_window_sids: set[str] = set()
    for sid in equity_sids:
        ser = price_index.get(sid)
        if ser is None:
            continue
        hi = bisect_right(ser.dates, end_iso)
        if hi > 0:
            active_window_sids.add(sid)
            for d_iso in ser.dates[:hi]:
                all_eq_dates_set.add(date.fromisoformat(d_iso))
    all_kline_dates = sorted(all_eq_dates_set)
    anchor_pos = {d: idx for idx, d in enumerate(all_kline_dates)}
    anchor_len = len(all_kline_dates)
    window_universe_size = max(1, len(active_window_sids))
    start_iso = all_kline_dates[0].isoformat() if all_kline_dates else "1900-01-01"

    cached_db = _CachedReadOnlySession(
        db,
        max_entries=128,
        max_rows_per_query=20_000,
        max_total_rows=100_000,
    )
    inst_dates = set(
        _distinct_table_dates(cached_db, "institutional_daily", existing_tables, where_extra="AND date <= :ed", params={"ed": end_iso})
    )
    chip_dates = set(
        _distinct_table_dates(cached_db, "daily_chip", existing_tables, where_extra="AND date <= :ed", params={"ed": end_iso})
    )
    tdcc_dates_all = _distinct_table_dates(
        cached_db, "custodian_shareholders", existing_tables, where_extra="AND date < :ed", params={"ed": end_iso}
    )
    trust_dates_all = _distinct_table_dates(
        cached_db, "institutional_daily", existing_tables, where_extra="AND name = 'Investment_Trust' AND date <= :ed", params={"ed": end_iso}
    )
    flow_union = inst_dates | chip_dates
    flow_anchor_dates = [d for d in all_kline_dates if d in flow_union]
    flow_anchor_pos = {d: idx for idx, d in enumerate(flow_anchor_dates)} if flow_anchor_dates else anchor_pos
    flow_anchor_len = len(flow_anchor_dates) if flow_anchor_dates else anchor_len

    results: dict[str, dict[str, Any]] = {}
    sleeves: dict[str, np.ndarray] = {}
    all_trial_sharpes: list[float] = []
    total_trials = 0

    # Shared per-date caches
    seven_raw_cache: dict[str, list[dict[str, Any]]] = {}
    hr_raw_cache: dict[str, list[dict[str, Any]]] = {}
    val_cache: dict[str, dict[str, dict[str, Any]]] = {}

    def _get_seven_relaxed(d: date) -> list[dict[str, Any]]:
        di = d.isoformat()
        if di not in seven_raw_cache:
            seven_raw_cache[di] = screening_seven_factors(
                cached_db, d, min_volume=500, consecutive_days=3,
                use_branch=("daily_chip" in existing_tables), strict_recency=True,
            )
        return seven_raw_cache[di]

    def _get_hr_relaxed(d: date) -> list[dict[str, Any]]:
        di = d.isoformat()
        if di not in hr_raw_cache:
            if (
                "custodian_shareholders" in existing_tables
                and "institutional_daily" in existing_tables
                and has_kd_cols
                and len(tdcc_dates_all) >= 2
                and d > tdcc_dates_all[1]
            ):
                hr_raw_cache[di] = screening_high_risk(
                    cached_db, d, lookback_short=5, rise_threshold_pct=8.0,
                    min_volume=500, use_branch_for_main=("daily_chip" in existing_tables),
                    strict_recency=True, strict_pit=True,
                )
            else:
                hr_raw_cache[di] = []
        return hr_raw_cache[di]

    def _get_val(d: date) -> dict[str, dict[str, Any]]:
        di = d.isoformat()
        if di not in val_cache:
            val_cache[di] = evaluate_valuation_pit(cached_db, d)
        return val_cache[di]

    def _record_screener(
        sid: str,
        entry: dict[str, Any],
        slv: np.ndarray,
        t_sh: list[float],
    ) -> None:
        nonlocal total_trials
        results[sid] = entry
        sleeves[sid] = slv
        all_trial_sharpes.extend(t_sh)
        total_trials += int(entry.get("grid_trial_count") or 0)

    # 1. rising_storm (long, 5d)
    missing = [t for t in ("stock_basic", "kline_technical", "institutional_daily", "custodian_shareholders") if t not in existing_tables]
    if missing or not has_kd_cols:
        _record_screener("rising_storm", _unavailable_screener_entry("rising_storm", 5, f"missing_schema:{','.join(missing) or 'kd'}"), np.empty(0), [])
    else:
        act = [d for d in all_kline_dates if d in flow_union]
        if not act:
            _record_screener("rising_storm", _unavailable_screener_entry("rising_storm", 5, "no_flow_data"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _HEAVY_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            use_br = "daily_chip" in existing_tables
            pool_by_d = {
                d.isoformat(): [it for it in screening_rising_storm(cached_db, d, min_volume=500, use_branch_for_main=use_br, strict_recency=True, strict_pit=True) if str(it["stock_id"]) in equity_sids]
                for d in ev_d
            }
            cfgs: list[dict[str, Any]] = []
            # Index 0 MUST be baseline: (min_volume=1000, min_ranking_score=0.0)
            specs_rs = [
                ("rs_v1000_s0", (1, 0), 1000, 0.0),
                ("rs_v500_s0", (0, 0), 500, 0.0),
                ("rs_v2000_s0", (2, 0), 2000, 0.0),
                ("rs_v500_s55", (0, 1), 500, 55.0),
                ("rs_v1000_s55", (1, 1), 1000, 55.0),
                ("rs_v2000_s55", (2, 1), 2000, 55.0),
            ]
            for cid, coord, mv, ms in specs_rs:
                recs = []
                for di, items in pool_by_d.items():
                    for it in items:
                        sc = float(it.get("ranking_score") or 0.0)
                        if float(it.get("volume") or 0.0) >= mv and sc >= ms:
                            recs.append((di, str(it["stock_id"]), "long", sc, True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_volume": mv, "min_ranking_score": ms}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("rising_storm", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["strict_recency_and_tdcc_lag_applied"])
            _record_screener("rising_storm", e, slv, sh)

    # 2. high_risk (avoid, 5d, required=3 LOCKED!)
    if missing or not has_kd_cols or len(tdcc_dates_all) < 2:
        _record_screener("high_risk", _unavailable_screener_entry("high_risk", 5, "missing_schema_or_tdcc_snapshots", ["avoidance_metric_zero_short_costs"]), np.empty(0), [])
    else:
        act = [d for d in all_kline_dates if d > tdcc_dates_all[1]]
        if not act:
            _record_screener("high_risk", _unavailable_screener_entry("high_risk", 5, "no_dates_after_second_tdcc", ["avoidance_metric_zero_short_costs"]), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _HEAVY_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool_by_d = {d.isoformat(): [it for it in _get_hr_relaxed(d) if str(it["stock_id"]) in equity_sids] for d in ev_d}
            specs_hr = [
                ("hr_r10_v1000", (1, 0), 10.0, 1000),
                ("hr_r8_v1000", (0, 0), 8.0, 1000),
                ("hr_r12_v1000", (2, 0), 12.0, 1000),
                ("hr_r8_v2000", (0, 1), 8.0, 2000),
                ("hr_r10_v2000", (1, 1), 10.0, 2000),
                ("hr_r12_v2000", (2, 1), 12.0, 2000),
            ]
            cfgs = []
            for cid, coord, r_thr, mv in specs_hr:
                recs = []
                for di, items in pool_by_d.items():
                    for it in items:
                        if float(it.get("volume") or 0.0) < mv:
                            continue
                        rp = it.get("rise_pct")
                        c_rise = (float(rp) >= r_thr) if rp is not None else None
                        sc_cnt = sum(1 for c in (c_rise, it.get("cond_main_sell"), it.get("cond_retail_buy"), it.get("cond_cust_up")) if c is True)
                        # required=3 is strictly immutable per PROJECT.md Guardrails!
                        if sc_cnt >= 3:
                            recs.append((di, str(it["stock_id"]), "avoid", float(it.get("ranking_score") or sc_cnt), True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"rise_threshold_pct": r_thr, "min_volume": mv, "required": 3}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("high_risk", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["avoidance_metric_zero_short_costs", "required_3_locked"])
            _record_screener("high_risk", e, slv, sh)

    # 3. triple_confirmation (long, 10d, pit_strict=True)
    miss_tc = [t for t in ("stock_basic", "kline_technical", "institutional_daily", "monthly_revenue", "quarterly_eps", "stock_theme_cache") if t not in existing_tables]
    if miss_tc or not has_ma20_cols or len(trust_dates_all) < 2:
        _record_screener("triple_confirmation", _unavailable_screener_entry("triple_confirmation", 10, f"missing_schema_or_trust:{','.join(miss_tc)}"), np.empty(0), [])
    else:
        trust_ords = [td.toordinal() for td in trust_dates_all]
        act = []
        for d in all_kline_dates:
            if d < trust_dates_all[1]:
                continue
            pos = bisect_right(trust_ords, d.toordinal()) - 1
            if pos < 1 or (d.toordinal() - trust_ords[pos]) > 12:
                continue
            di = d.isoformat()
            if any((ser := price_index.get(s)) is not None and ser.date_to_idx.get(di, -1) >= 79 for s in (price_index.active_sids_by_date.get(di, set()) & equity_sids)):
                act.append(d)
        if not act:
            _record_screener("triple_confirmation", _unavailable_screener_entry("triple_confirmation", 10, "no_eligible_triple_confirmation_dates"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _HEAVY_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool_by_d = {
                d.isoformat(): [
                    it for it in screening_triple_confirmation(
                        cached_db, as_of=d, min_volume=1000, breakout_lookback=100, min_industry_breadth=0.25, pit_strict=True
                    ) if str(it["stock_id"]) in equity_sids
                ]
                for d in ev_d
            }
            specs_tc = [
                ("tc_b35_v1500", (1, 0), 0.35, 1500),
                ("tc_b25_v1500", (0, 0), 0.25, 1500),
                ("tc_b45_v1500", (2, 0), 0.45, 1500),
                ("tc_b25_v2500", (0, 1), 0.25, 2500),
                ("tc_b35_v2500", (1, 1), 0.35, 2500),
                ("tc_b45_v2500", (2, 1), 0.45, 2500),
            ]
            cfgs = []
            for cid, coord, mb, mv in specs_tc:
                recs = []
                for di, items in pool_by_d.items():
                    for it in items:
                        if float(it.get("volume") or 0.0) >= mv and float(it.get("industry_breadth") or 0.0) >= mb:
                            recs.append((di, str(it["stock_id"]), "long", float(it.get("ranking_score") or 0.0), True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_industry_breadth": mb, "min_volume": mv}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("triple_confirmation", primary_horizon=10, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["pit_strict_revenue_and_eps_lags", "undated_stock_theme_cache"])
            _record_screener("triple_confirmation", e, slv, sh)

    # 4 & 5. seven_factors & generate_signal (shared dates & relaxed cache)
    miss_7 = [t for t in ("stock_basic", "kline_technical", "institutional_daily") if t not in existing_tables]
    if miss_7 or not has_kd_cols:
        _record_screener("seven_factors", _unavailable_screener_entry("seven_factors", 5, "missing_schema_or_kd"), np.empty(0), [])
        _record_screener("generate_signal", _unavailable_screener_entry("generate_signal", 5, "missing_schema_or_kd"), np.empty(0), [])
    else:
        if flow_union:
            sg_act = [d for d in all_kline_dates if d in flow_union]
        else:
            kd_d = set(_distinct_table_dates(cached_db, "kline_technical", existing_tables, where_extra="AND date BETWEEN :sd AND :ed AND kd_k IS NOT NULL AND kd_d IS NOT NULL", params={"sd": start_iso, "ed": end_iso}))
            sg_act = [d for d in all_kline_dates if d in kd_d]
        if not sg_act:
            _record_screener("seven_factors", _unavailable_screener_entry("seven_factors", 5, "no_flow_or_kd_dates"), np.empty(0), [])
            _record_screener("generate_signal", _unavailable_screener_entry("generate_signal", 5, "no_flow_or_kd_dates"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(sg_act, window_universe_size, _HEAVY_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool7 = {d.isoformat(): [it for it in _get_seven_relaxed(d) if str(it["stock_id"]) in equity_sids] for d in ev_d}
            # seven_factors grid
            specs_7 = [
                ("sf_b1_v1000", (0, 0), 1, 1000),
                ("sf_b2_v1000", (1, 0), 2, 1000),
                ("sf_b3_v1000", (2, 0), 3, 1000),
                ("sf_b1_v2000", (0, 1), 1, 2000),
                ("sf_b2_v2000", (1, 1), 2, 2000),
                ("sf_b3_v2000", (2, 1), 3, 2000),
            ]
            cfgs = []
            for cid, coord, mb, mv in specs_7:
                recs = []
                for di, items in pool7.items():
                    for it in items:
                        if float(it.get("volume") or 0.0) < mv:
                            continue
                        cb = int(it.get("count_bull") or 0)
                        cr = int(it.get("count_bear") or 0)
                        recs.append((di, str(it["stock_id"]), "long", float(cb - cr), cb >= mb))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_bull_count": mb, "min_volume": mv}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("seven_factors", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(sg_act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["strict_recency_applied"])
            _record_screener("seven_factors", e, slv, sh)

            # generate_signal grid (reusing pool7 + hr_raw_cache + inst_nets)
            gen_raw_by_d: dict[str, list[dict[str, Any]]] = {}
            for d in ev_d:
                di = d.isoformat()
                hr_10 = {
                    str(x["stock_id"])
                    for x in _get_hr_relaxed(d)
                    if str(x["stock_id"]) in equity_sids
                    and float(x.get("volume") or 0.0) >= 1000
                    and sum(1 for c in ((float(x["rise_pct"]) >= 10.0) if x.get("rise_pct") is not None else None, x.get("cond_main_sell"), x.get("cond_retail_buy"), x.get("cond_cust_up")) if c is True) >= 3
                }
                inst_nets = _bulk_institutional_nets_exact_windows(cached_db, d, (1, 5, 10), strict_recency=True)
                rows_d = []
                for it in pool7[di]:
                    if float(it.get("volume") or 0.0) < 1000:
                        continue
                    s_id = str(it["stock_id"])
                    nets = inst_nets.get(s_id, {})
                    # Exact parity with screening_engine._kd_cross & bulk_kd_cross (>= 2 valid KD bars in (as_of - 42d, as_of])
                    kd_val = it.get("kd")
                    rows_d.append({
                        "stock_id": s_id,
                        "in_hr": s_id in hr_10,
                        "cb": int(it.get("count_bull") or 0),
                        "cr": int(it.get("count_bear") or 0),
                        "m1": nets.get(1),
                        "m5": nets.get(5),
                        "m10": nets.get(10),
                        "kd": kd_val,
                    })
                gen_raw_by_d[di] = rows_d

            specs_gs = [
                ("gs_sb5_obs_all", (1, 0), 5, "all"),
                ("gs_sb4_obs_all", (0, 0), 4, "all"),
                ("gs_sb4_obs_b2", (0, 1), 4, "bull_ge_2"),
                ("gs_sb5_obs_b2", (1, 1), 5, "bull_ge_2"),
                ("gs_sb4_no_obs", (0, 2), 4, "exclude_observe"),
                ("gs_sb5_no_obs", (1, 2), 5, "exclude_observe"),
            ]
            cfgs = []
            for cid, coord, sb_min, obs_mode in specs_gs:
                recs = []
                for di, rows_d in gen_raw_by_d.items():
                    for r in rows_d:
                        if r["in_hr"] or r["cr"] >= 5:
                            lbl = "strong_sell"
                        elif r["cb"] >= sb_min:
                            lbl = "strong_buy"
                        elif r["m1"] and r["m5"] and r["m10"] and r["m1"] > 0 and r["m5"] > 0 and r["m10"] > 0 and r["kd"] == "golden":
                            lbl = "normal_buy"
                        elif obs_mode == "all" and (r["cb"] >= 1 or (r["m1"] and r["m1"] > 0)):
                            lbl = "observe_buy"
                        elif obs_mode == "bull_ge_2" and r["cb"] >= 2:
                            lbl = "observe_buy"
                        elif r["m1"] is not None and r["m5"] is not None and r["m1"] < 0 and r["m5"] < 0 and r["kd"] == "death":
                            lbl = "normal_sell"
                        else:
                            lbl = "neutral"
                        sc, side, inc_p, _ = _GENERATE_SIGNAL_SPEC[lbl]
                        recs.append((di, r["stock_id"], side, sc, inc_p))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"strong_buy_bull_min": sb_min, "observe_buy_mode": obs_mode}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("generate_signal", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(sg_act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["bulk_pit_parity_with_seven_factors"])
            _record_screener("generate_signal", e, slv, sh)

    seven_raw_cache.clear()
    hr_raw_cache.clear()

    # 6. pattern_rankings (directional, 5d) — streamed one stock at a time to cap peak RAM
    if "stock_basic" not in existing_tables or "kline_technical" not in existing_tables:
        _record_screener("pattern_rankings", _unavailable_screener_entry("pattern_rankings", 5, "missing_stock_basic_or_kline"), np.empty(0), [])
    else:
        eligible_sids: list[str] = []
        elig_date_isos: set[str] = set()
        for s_id in sorted(equity_sids):
            ser = price_index.get(s_id)
            if ser is None:
                continue
            en = bisect_right(ser.dates, end_iso)
            if en < 40:
                continue
            eligible_sids.append(s_id)
            elig_date_isos.update(ser.dates[39:en])
        elig_p = [d for d in all_kline_dates if d.isoformat() in elig_date_isos]
        del elig_date_isos
        if not elig_p:
            _record_screener("pattern_rankings", _unavailable_screener_entry("pattern_rankings", 5, "insufficient_kline_40_bars"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(elig_p, min(len(eligible_sids), window_universe_size), _PATTERN_STOCK_DATE_BUDGET, None, hard_max_dates=_PATTERN_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=anchor_pos, anchor_len=anchor_len)
            ev_d_isos = [d.isoformat() for d in ev_d]
            iso_wk = {d_i: f"{date.fromisoformat(d_i).isocalendar()[0]}-W{date.fromisoformat(d_i).isocalendar()[1]:02d}" for d_i in price_index.all_dates_iso}
            # Detect all patterns ONCE per (sid, d), streaming one stock at a time so bars/wruns stay ~1 MB
            pat_tuples_by_d: dict[str, list[tuple[str, str, float, float, float]]] = {di: [] for di in ev_d_isos}
            for s_id in eligible_sids:
                ser = price_index.get(s_id)
                if ser is None:
                    continue
                en = bisect_right(ser.dates, end_iso)
                if en < 40:
                    continue
                d2i = ser.date_to_idx
                hit_eis: list[tuple[str, int]] = []
                for di in ev_d_isos:
                    idx_di = d2i.get(di)
                    if idx_di is not None and 39 <= idx_di < en:
                        hit_eis.append((di, idx_di + 1))
                if not hit_eis:
                    continue
                max_ei = max(ei for _, ei in hit_eis)
                b_all = [
                    {
                        "date": ser.dates[i],
                        "open": float(ser.opens[i]),
                        "high": float(ser.highs[i]),
                        "low": float(ser.lows[i]),
                        "close": float(ser.closes[i]),
                        "volume": int(ser.volumes[i]),
                    }
                    for i in range(max_ei)
                ]
                ws, we, wb = _precompute_weekly_runs(b_all, iso_wk)
                for di, ei in hit_eis:
                    s1050 = max(0, ei - 1050)
                    d240 = b_all[max(s1050, ei - 240) : ei]
                    w200 = _slice_precomputed_weekly_bars(b_all, ws, we, wb, s1050, ei)
                    day_tuples = pat_tuples_by_d[di]
                    for bars_tf in (d240, w200):
                        if len(bars_tf) < 40:
                            continue
                        try:
                            pats = detect_all_rule(bars_tf)
                        except Exception:
                            continue
                        for p in pats:
                            p_dir, _ = pattern_ranker._rank_bucket_key(p)
                            if p_dir not in {"bullish", "bearish"}:
                                continue
                            day_tuples.append((
                                s_id,
                                p_dir,
                                float(pattern_ranker._score_pattern(p)),
                                float(p.get("confidence") or 0.0),
                                float(pattern_ranker._success_rate_weight(p)),
                            ))
                del b_all, ws, we, wb

            specs_pat = [
                ("pat_45_40_15", (0, 0), (0.45, 0.40, 0.15)),
                ("pat_60_25_15", (1, 0), (0.60, 0.25, 0.15)),
                ("pat_30_55_15", (0, 1), (0.30, 0.55, 0.15)),
                ("pat_40_30_30", (1, 1), (0.40, 0.30, 0.30)),
                ("pat_50_40_10", (2, 0), (0.50, 0.40, 0.10)),
                ("pat_35_35_30", (2, 1), (0.35, 0.35, 0.30)),
            ]
            cfgs = []
            for cid, coord, (w_s, w_c, w_r) in specs_pat:
                recs = []
                for di, tuples in pat_tuples_by_d.items():
                    bull_acc: dict[str, float] = {}
                    bear_acc: dict[str, float] = {}
                    for s_id, p_dir, sc_v, cf_v, sr_v in tuples:
                        w_sc = sc_v * w_s + cf_v * w_c + sr_v * w_r
                        if p_dir == "bullish":
                            bull_acc[s_id] = bull_acc.get(s_id, 0.0) + w_sc
                        else:
                            bear_acc[s_id] = bear_acc.get(s_id, 0.0) + w_sc
                    top_bull = sorted(bull_acc.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
                    top_bear = sorted(bear_acc.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
                    # Pass score=None on portfolio legs so ONLY the unique per-stock net score
                    # below populates cross-sectional IC / RankIC / quintiles (zero double-counting).
                    for s_id, _val in top_bull:
                        recs.append((di, s_id, "long", None, True))
                    for s_id, _val in top_bear:
                        recs.append((di, s_id, "avoid", None, True))
                    # Unique IC net score per (date, stock_id)
                    for s_id in sorted(set(bull_acc) | set(bear_acc)):
                        recs.append((di, s_id, "long", bull_acc.get(s_id, 0.0) - bear_acc.get(s_id, 0.0), False))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"score_weight": w_s, "confidence_weight": w_c, "success_rate_weight": w_r}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("pattern_rankings", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(elig_p), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["bearish_patterns_scored_as_zero_cost_avoidance"])
            _record_screener("pattern_rankings", e, slv, sh)
            pat_tuples_by_d.clear()

    # 7. next_day_pressure (avoid, 1d)
    if miss_7:
        _record_screener("next_day_pressure", _unavailable_screener_entry("next_day_pressure", 1, "missing_schema", ["avoidance_metric_zero_short_costs"]), np.empty(0), [])
    else:
        k5 = [
            d for d in all_kline_dates
            if any((ser := price_index.get(s)) is not None and ser.date_to_idx.get(d.isoformat(), -1) >= 4 for s in (price_index.active_sids_by_date.get(d.isoformat(), set()) & equity_sids))
        ]
        act = k5 if not inst_dates else [d for d in k5 if d in inst_dates]
        if not act:
            _record_screener("next_day_pressure", _unavailable_screener_entry("next_day_pressure", 1, "no_eligible_dates", ["avoidance_metric_zero_short_costs"]), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _LIGHT_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool_ndp = {
                d.isoformat(): [
                    it for it in next_day_pressure_stocks(
                        cached_db, d, min_net_buy=300, min_rise_pct=3.0, min_volume_ratio=1.5, min_close_ratio=0.6, lookback=5, limit=200
                    ) if str(it["stock_id"]) in equity_sids
                ]
                for d in ev_d
            }
            specs_ndp = [
                ("ndp_r40_vr18", (1, 1), 4.0, 1.8),
                ("ndp_r30_vr18", (0, 1), 3.0, 1.8),
                ("ndp_r40_vr15", (1, 0), 4.0, 1.5),
                ("ndp_r40_vr22", (1, 2), 4.0, 2.2),
                ("ndp_r55_vr18", (2, 1), 5.5, 1.8),
                ("ndp_r55_vr22", (2, 2), 5.5, 2.2),
            ]
            cfgs = []
            for cid, coord, mr, mvr in specs_ndp:
                recs = []
                for di, items in pool_ndp.items():
                    for it in items:
                        rp = float(it.get("rise_pct") or 0.0)
                        vr = float(it.get("volume_ratio") or 0.0)
                        cr = float(it.get("close_ratio") or 0.0)
                        nb = it.get("net_buy")
                        c_d = (it.get("top_trader_name") == "法人過熱") and (nb is not None and float(nb) >= 500.0)
                        c_c = cr >= 0.7
                        if rp >= mr and vr >= mvr and (c_c or c_d):
                            sc = float(int(it.get("score") or 3)) * 100.0 + rp
                            recs.append((di, str(it["stock_id"]), "avoid", sc, True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_rise_pct": mr, "min_volume_ratio": mvr}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("next_day_pressure", primary_horizon=1, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["avoidance_metric_zero_short_costs"])
            _record_screener("next_day_pressure", e, slv, sh)

    # 8. swing_main (long, 10d)
    if missing or not inst_dates:
        _record_screener("swing_main", _unavailable_screener_entry("swing_main", 10, "missing_schema_or_inst"), np.empty(0), [])
    else:
        act = [
            d for d in all_kline_dates
            if d in inst_dates and any((ser := price_index.get(s)) is not None and ser.date_to_idx.get(d.isoformat(), -1) >= 9 for s in (price_index.active_sids_by_date.get(d.isoformat(), set()) & equity_sids))
        ]
        if not act:
            _record_screener("swing_main", _unavailable_screener_entry("swing_main", 10, "no_overlapping_kline_inst"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _LIGHT_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool_sm = {
                d.isoformat(): [
                    it for it in swing_main_stocks(cached_db, d, lookback=20, min_net=1000, limit=200, strict_recency=True, strict_pit=True)
                    if str(it["stock_id"]) in equity_sids
                ]
                for d in ev_d
            }
            specs_sm = [
                ("sm_n2000_s40", (1, 0), 2000, 0.40),
                ("sm_n1000_s40", (0, 0), 1000, 0.40),
                ("sm_n4000_s40", (2, 0), 4000, 0.40),
                ("sm_n1000_s55", (0, 1), 1000, 0.55),
                ("sm_n2000_s55", (1, 1), 2000, 0.55),
                ("sm_n4000_s55", (2, 1), 4000, 0.55),
            ]
            cfgs = []
            for cid, coord, mn, mvs in specs_sm:
                recs = []
                for di, items in pool_sm.items():
                    for it in items:
                        n10 = float(it.get("net_10d") or 0.0)
                        vs = float(it.get("volume_stability") or 0.0)
                        if n10 >= mn and vs >= mvs:
                            recs.append((di, str(it["stock_id"]), "long", n10 + vs * 1e-3, True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_net": mn, "min_volume_stability": mvs}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("swing_main", primary_horizon=10, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["strict_recency_and_tdcc_lag_applied"])
            _record_screener("swing_main", e, slv, sh)

    # 9. key_branch (long, 5d, use_nature_cache=False)
    miss_kb = [t for t in ("stock_basic", "kline_technical", "daily_chip") if t not in existing_tables]
    if miss_kb or not chip_dates:
        _record_screener("key_branch", _unavailable_screener_entry("key_branch", 5, "missing_schema_or_daily_chip"), np.empty(0), [])
    else:
        act = [d for d in all_kline_dates if d in chip_dates]
        if not act:
            _record_screener("key_branch", _unavailable_screener_entry("key_branch", 5, "no_overlapping_kline_chip"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(act, window_universe_size, _HEAVY_SCREENER_STOCK_DATE_BUDGET, None, hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=flow_anchor_pos, anchor_len=flow_anchor_len)
            pool_kb = {
                d.isoformat(): [
                    it for it in key_branch_stocks(
                        cached_db, d, lookback=10, min_total_net=50, min_concentration=0.15, limit=200, use_nature_cache=False, strict_recency=True
                    ) if str(it["stock_id"]) in equity_sids
                ]
                for d in ev_d
            }
            specs_kb = [
                ("kb_c25_all", (1, 0), 0.25, False),
                ("kb_c20_all", (0, 0), 0.20, False),
                ("kb_c35_all", (2, 0), 0.35, False),
                ("kb_c20_clean", (0, 1), 0.20, True),
                ("kb_c25_clean", (1, 1), 0.25, True),
                ("kb_c35_clean", (2, 1), 0.35, True),
            ]
            cfgs = []
            for cid, coord, mc, excl_nd in specs_kb:
                recs = []
                for di, items in pool_kb.items():
                    for it in items:
                        if float(it.get("top3_concentration") or 0.0) < mc:
                            continue
                        if excl_nd and bool(it.get("next_day_risk")):
                            continue
                        recs.append((di, str(it["stock_id"]), "long", float(it.get("key_score") or 0.0), True))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"min_concentration": mc, "exclude_next_day_risk": excl_nd}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("key_branch", primary_horizon=5, eval_dates=ev_d, total_window_dates=len(act), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["branch_nature_cache_disabled_strict_pit"])
            _record_screener("key_branch", e, slv, sh)

    # 10. valuation_engine (ranked, 20d)
    val_elig: list[date] = []
    if "quarterly_eps" in existing_tables or ("stock_capital_snapshot" in existing_tables and "monthly_revenue" in existing_tables):
        fund_d: list[date] = []
        if "quarterly_eps" in existing_tables:
            eps_c = table_columns.get("quarterly_eps", set())
            ye = "year" if "year" in eps_c else "NULL"
            qe = "quarter" if "quarter" in eps_c else "NULL"
            for r in cached_db.execute(
                text(
                    f"SELECT stock_id, date, {ye}, {qe} FROM quarterly_eps "
                    "WHERE date <= :ed AND eps_basic IS NOT NULL "
                    "AND typeof(eps_basic) IN ('integer', 'real') AND eps_basic > 0 AND eps_basic < 9e999"
                ),
                {"ed": end_iso},
            ).fetchall():
                if not r or not r[0] or r[1] is None or (equity_sids and str(r[0]) not in equity_sids):
                    continue
                cd = _canonical_date_str(r[1])
                if cd is None:
                    continue
                try:
                    d_obj = date.fromisoformat(cd)
                    yi = _safe_int_or(r[2], d_obj.year)
                    dq = (d_obj.month - 1) // 3 + 1
                    qi = _safe_int_or(r[3], dq)
                    qi = qi if 1 <= qi <= 4 else dq
                    av = max(d_obj, _quarter_available_after(yi, qi))
                    if av <= as_of_d:
                        fund_d.append(av)
                except (ValueError, OverflowError):
                    continue
        if "stock_capital_snapshot" in existing_tables and "monthly_revenue" in existing_tables:
            cap_cols = table_columns.get("stock_capital_snapshot", set())
            share_conds: list[str] = []
            if "diluted_shares" in cap_cols:
                share_conds.append(
                    "(typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)"
                )
            if "issued_common_shares" in cap_cols:
                share_conds.append(
                    "(typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)"
                )
            cap_first_by_sid: dict[str, date] = {}
            if share_conds:
                share_clause = " OR ".join(share_conds)
                for r in cached_db.execute(
                    text(
                        f"""
                        SELECT stock_id, date
                        FROM stock_capital_snapshot
                        WHERE date IS NOT NULL
                          AND typeof(date) = 'text'
                          AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                          AND date <= :ed_hi
                          AND ({share_clause})
                        """
                    ),
                    {"ed_hi": f"{end_iso}~"},
                ).fetchall():
                    if not r or not r[0] or r[1] is None:
                        continue
                    sid_c = str(r[0])
                    if equity_sids and sid_c not in equity_sids:
                        continue
                    cd = _canonical_date_str(r[1])
                    if cd is None:
                        continue
                    try:
                        d_obj = date.fromisoformat(cd)
                    except (ValueError, OverflowError):
                        continue
                    if d_obj > as_of_d:
                        continue
                    prev_d = cap_first_by_sid.get(sid_c)
                    if prev_d is None or d_obj < prev_d:
                        cap_first_by_sid[sid_c] = d_obj
            if cap_first_by_sid:
                rev_cols = table_columns.get("monthly_revenue", set())
                ry_e = "revenue_year" if "revenue_year" in rev_cols else "NULL"
                rm_e = "revenue_month" if "revenue_month" in rev_cols else "NULL"
                rev_avails_by_sid: dict[str, dict[tuple[int, int], date]] = {}
                for r in cached_db.execute(
                    text(
                        f"""
                        SELECT stock_id, date, {ry_e}, {rm_e}
                        FROM monthly_revenue
                        WHERE date IS NOT NULL AND date <= :ed
                          AND revenue IS NOT NULL
                          AND typeof(revenue) IN ('integer', 'real')
                          AND revenue > 0 AND revenue < 9e999
                        """
                    ),
                    {"ed": end_iso},
                ).fetchall():
                    if not r or not r[0] or r[1] is None:
                        continue
                    sid_r = str(r[0])
                    if sid_r not in cap_first_by_sid:
                        continue
                    cd = _canonical_date_str(r[1])
                    if cd is None:
                        continue
                    try:
                        d_obj = date.fromisoformat(cd)
                    except (ValueError, OverflowError):
                        continue
                    ry = _safe_int_or(r[2], d_obj.year)
                    rm = _safe_int_or(r[3], d_obj.month)
                    if not (1 <= rm <= 12):
                        rm = d_obj.month
                    ym_key = (ry, rm)
                    try:
                        avail = max(d_obj, _revenue_available_after(ry, rm))
                    except (ValueError, OverflowError):
                        try:
                            ym_key = (d_obj.year, d_obj.month)
                            avail = max(d_obj, _revenue_available_after(d_obj.year, d_obj.month))
                        except (ValueError, OverflowError):
                            continue
                    if avail <= as_of_d:
                        ym_map = rev_avails_by_sid.setdefault(sid_r, {})
                        if ym_key not in ym_map or avail < ym_map[ym_key]:
                            ym_map[ym_key] = avail
                for sid_r, ym_map in rev_avails_by_sid.items():
                    if len(ym_map) >= 12:
                        sorted_avails = sorted(ym_map.values())
                        fund_d.append(max(cap_first_by_sid[sid_r], sorted_avails[11]))
        if fund_d:
            min_fd = min(fund_d)
            val_elig = [d for d in all_kline_dates if d >= min_fd]

    if not val_elig:
        _record_screener("valuation_engine", _unavailable_screener_entry("valuation_engine", 20, "no_eligible_valuation_inputs"), np.empty(0), [])
    else:
        ev_d, st = _apply_date_budget(val_elig, window_universe_size, _VALUATION_ENTRY_STOCK_DATE_BUDGET, None, hard_max_dates=_VALUATION_ENTRY_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=anchor_pos, anchor_len=anchor_len)
        valid_statuses = {"ok_own_pe", "ok_peer_pe", "ok_peer_ps", "ok_own_pb", "ok_peer_pb"}
        valid_tiers = set(VALUATION_TIERS)
        pool_val: dict[str, list[dict[str, Any]]] = {}
        for d in ev_d:
            di = d.isoformat()
            act_s = price_index.active_sids_by_date.get(di, set()) & equity_sids
            vm = _get_val(d)
            rows_v = []
            for s_id, row in vm.items():
                if s_id not in act_s or row.get("status") not in valid_statuses:
                    continue
                tier = str(row.get("valuation_tier") or "")
                if tier not in valid_tiers:
                    continue
                fair = row.get("fair_price")
                px = row.get("current_price")
                if fair is not None and px is not None and float(px) > 0 and math.isfinite(float(fair)):
                    upside = max(-100.0, min(300.0, (float(fair) / float(px) - 1.0) * 100.0))
                else:
                    tr = row.get("tier_rank")
                    upside = -float(tr if tr is not None else 2) * 10.0
                rows_v.append({"stock_id": s_id, "tier": tier, "upside": upside, "eps_grade": str(row.get("eps_grade") or "無")})
            pool_val[di] = rows_v

        specs_val = [
            ("val_cheap_u0", (0, 0), {"特價", "便宜"}, 0.0, False),
            ("val_bargain_u0", (1, 0), {"特價"}, 0.0, False),
            ("val_cheap_u15", (0, 1), {"特價", "便宜"}, 15.0, False),
            ("val_cheap_u25", (0, 2), {"特價", "便宜"}, 25.0, False),
            ("val_fair_u10", (1, 1), {"特價", "便宜", "合理"}, 10.0, False),
            ("val_cheap_eps", (1, 2), {"特價", "便宜"}, 0.0, True),
        ]
        cfgs = []
        for cid, coord, t_set, min_up, req_eps in specs_val:
            recs = []
            for di, rows_v in pool_val.items():
                for r in rows_v:
                    inc = (r["tier"] in t_set) and (r["upside"] >= min_up) and ((not req_eps) or (r["eps_grade"] in {"S", "AA", "A"}))
                    recs.append((di, r["stock_id"], "long", r["upside"], inc))
            cfgs.append({"config_id": cid, "coord": coord, "params": {"tiers": sorted(t_set), "min_upside_pct": min_up, "require_eps_grade": req_eps}, "records": recs})
        e, slv, sh = _evaluate_screener_grid("valuation_engine", primary_horizon=20, eval_dates=ev_d, total_window_dates=len(val_elig), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["pit_in_memory_valuation_monthly_pe_lagged"])
        _record_screener("valuation_engine", e, slv, sh)

    # 11. entry_signal (ranked, 10d, re-weighting score_breakdown)
    if "stock_basic" not in existing_tables or "kline_technical" not in existing_tables or not has_ma20_cols:
        _record_screener("entry_signal", _unavailable_screener_entry("entry_signal", 10, "missing_schema_or_ma20"), np.empty(0), [])
    else:
        entry_elig = [
            d for d in all_kline_dates
            if any((ser := price_index.get(s)) is not None and ser.date_to_idx.get(d.isoformat(), -1) >= 1 for s in (price_index.active_sids_by_date.get(d.isoformat(), set()) & equity_sids))
        ]
        if not entry_elig:
            _record_screener("entry_signal", _unavailable_screener_entry("entry_signal", 10, "insufficient_kline_bars"), np.empty(0), [])
        else:
            ev_d, st = _apply_date_budget(entry_elig, window_universe_size, _VALUATION_ENTRY_STOCK_DATE_BUDGET, None, hard_max_dates=_VALUATION_ENTRY_HARD_MAX_DATES, stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES, work_trigger=_SCREENER_WORK_TRIGGER, anchor_pos=anchor_pos, anchor_len=anchor_len)
            pool_es: dict[str, list[dict[str, Any]]] = {}
            for d in ev_d:
                di = d.isoformat()
                vm = _get_val(d)
                payload = build_entry_signals(cached_db, as_of=d, limit=5000, strategy_decisions=None, valuation_map=vm, use_nature_cache=False)
                day_items = []
                for it in payload.get("items") or []:
                    s_id = str(it.get("stock_id") or "")
                    if s_id not in equity_sids or str(it.get("as_of") or "")[:10] != di:
                        continue
                    sb = it.get("score_breakdown") or {}
                    day_items.append({
                        "stock_id": s_id,
                        "technical": float(sb.get("technical") or 0.0),
                        "valuation": float(sb.get("valuation") or 0.0),
                        "chips": float(sb.get("chips") or 0.0),
                        "branch": float(sb.get("branch") or 0.0),
                    })
                pool_es[di] = day_items

            specs_es = [
                ("es_base_1_1_1_1", (0, 0), (1.0, 1.0, 1.0, 1.0)),
                ("es_tech_heavy", (1, 0), (1.5, 0.5, 1.0, 1.0)),
                ("es_val_heavy", (0, 1), (0.5, 1.5, 1.0, 1.0)),
                ("es_chip_heavy", (1, 1), (1.2, 1.0, 1.5, 0.5)),
                ("es_branch_heavy", (2, 0), (1.2, 1.0, 0.5, 1.5)),
                ("es_balanced_vc", (2, 1), (1.0, 1.2, 1.2, 0.8)),
            ]
            cfgs = []
            for cid, coord, (wt, wv, wc, wb) in specs_es:
                recs = []
                for di, items in pool_es.items():
                    for r in items:
                        sc = max(0.0, min(100.0, 45.0 + wt * r["technical"] + wv * r["valuation"] + wc * r["chips"] + wb * r["branch"]))
                        recs.append((di, r["stock_id"], "long", sc, sc >= 52.0))
                cfgs.append({"config_id": cid, "coord": coord, "params": {"w_technical": wt, "w_valuation": wv, "w_chips": wc, "w_branch": wb, "actionable_min_score": 52.0}, "records": recs})
            e, slv, sh = _evaluate_screener_grid("entry_signal", primary_horizon=10, eval_dates=ev_d, total_window_dates=len(entry_elig), sampling_stride=st, grid_configs=cfgs, price_index=price_index, daily_bench_by_h=daily_bench_by_h, use_adjusted=use_adjusted, pit_caveats=["strategy_decisions_omitted_base_setup_score_only", "branch_nature_cache_disabled"])
            _record_screener("entry_signal", e, slv, sh)

    val_cache.clear()

    # Extract ONLY compact ETF subset (~58 ETFs, < 5 MB) for optional direct caller use
    etf_h_rows: list[Any] = []
    etf_series: dict[str, StockPriceSeries] = {}
    if "etf_holdings" in existing_tables and "etf_basic" in existing_tables:
        etf_h_rows = cached_db.execute(
            text("SELECT DISTINCT h.date, h.etf_id FROM etf_holdings h JOIN etf_basic b ON b.etf_id = h.etf_id WHERE h.date IS NOT NULL AND h.date <= :ed"),
            {"ed": end_iso},
        ).fetchall()
        held_etfs = {str(r[1]) for r in etf_h_rows if r and r[1]}
        for eid in held_etfs:
            ser = price_index.get(eid)
            if ser is not None:
                etf_series[eid] = ser
    etf_price_index = ForwardPriceIndex(etf_series)

    cached_db.clear()
    return results, sleeves, all_trial_sharpes, total_trials, etf_price_index, etf_h_rows


def _prepare_etf_screener_pool(
    db: Session,
    existing_tables: set[str],
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray] | None,
    *,
    load_start_iso: str,
    as_of_d: date,
) -> dict[str, Any]:
    """Precompute tiny ETF recommendation pool (< 300 KB) while features/mv_hist are resident.

    Avoids keeping features or mv_hist alive when price_index is later streamed for screeners.
    """
    if "etf_holdings" not in existing_tables or "etf_basic" not in existing_tables:
        return {"status": "unavailable", "reason": "no_etf_holdings_data"}

    end_iso = as_of_d.isoformat()
    h_rows = db.execute(
        text(
            "SELECT DISTINCT h.date, h.etf_id FROM etf_holdings h "
            "JOIN etf_basic b ON b.etf_id = h.etf_id "
            "WHERE h.date IS NOT NULL AND h.date <= :ed"
        ),
        {"ed": end_iso},
    ).fetchall()
    held_etfs = sorted({str(r[1]) for r in h_rows if r and r[1]})
    if not held_etfs or "kline_technical" not in existing_tables:
        return {"status": "unavailable", "reason": "no_priced_etf_holdings"}

    etf_dates_by_eid: dict[str, set[str]] = {}
    active_etfs_by_date: dict[str, set[str]] = {}
    date_cache: dict[Any, tuple[str, int, int] | None] = {}
    for off in range(0, len(held_etfs), 400):
        chunk = held_etfs[off : off + 400]
        binds: dict[str, Any] = {f"s{i}": eid for i, eid in enumerate(chunk)}
        in_clause = ", ".join(f":s{i}" for i in range(len(chunk)))
        binds["sd"] = load_start_iso
        binds["ed"] = end_iso
        res = db.execute(
            text(
                f"""
                SELECT stock_id, date, open, high, low, close, volume
                FROM kline_technical
                WHERE stock_id IN ({in_clause})
                  AND date BETWEEN :sd AND :ed
                  AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                  AND open > 0 AND high > 0 AND low > 0 AND close > 0
                  AND volume IS NOT NULL AND volume > 0
                """
            ),
            binds,
        )
        try:
            while True:
                batch = res.fetchmany(50_000)
                if not batch:
                    break
                for r in batch:
                    if not r or not r[0] or r[1] is None:
                        continue
                    d_info = _parse_cached_kline_date(r[1], date_cache)
                    if d_info is None:
                        continue
                    r2, r3, r4, r5, r6 = r[2], r[3], r[4], r[5], r[6]
                    if (
                        isinstance(r2, _BOOL_TYPES)
                        or isinstance(r3, _BOOL_TYPES)
                        or isinstance(r4, _BOOL_TYPES)
                        or isinstance(r5, _BOOL_TYPES)
                        or isinstance(r6, _BOOL_TYPES)
                    ):
                        continue
                    try:
                        o = float(r2)
                        h = float(r3)
                        lo = float(r4)
                        c = float(r5)
                        v = float(r6)
                    except (TypeError, ValueError):
                        continue
                    if not (
                        math.isfinite(o)
                        and math.isfinite(h)
                        and math.isfinite(lo)
                        and math.isfinite(c)
                        and math.isfinite(v)
                        and o > 0.0
                        and h > 0.0
                        and lo > 0.0
                        and c > 0.0
                        and v > 0.0
                    ):
                        continue
                    eid = str(r[0])
                    di = d_info[0]
                    etf_dates_by_eid.setdefault(eid, set()).add(di)
                    active_etfs_by_date.setdefault(di, set()).add(eid)
        finally:
            res.close()

    priced_etfs = {eid for eid, dset in etf_dates_by_eid.items() if dset}
    hold_dates: list[date] = []
    for r in h_rows:
        if not r or r[0] is None or not r[1] or str(r[1]) not in priced_etfs:
            continue
        cd = _canonical_date_str(r[0])
        if cd is not None:
            try:
                hold_dates.append(date.fromisoformat(cd))
            except ValueError:
                pass
    hold_dates = sorted(set(hold_dates))
    if not priced_etfs or not hold_dates:
        return {"status": "unavailable", "reason": "no_priced_etf_holdings"}

    min_hd = hold_dates[0]
    max_hd = min(as_of_d, hold_dates[-1] + timedelta(days=3))
    etf_dates_set: set[date] = set()
    for eid in priced_etfs:
        for di in etf_dates_by_eid[eid]:
            try:
                d_obj = date.fromisoformat(di)
            except ValueError:
                continue
            if min_hd <= d_obj <= max_hd:
                etf_dates_set.add(d_obj)
    etf_elig = sorted(etf_dates_set)
    if not etf_elig:
        return {"status": "unavailable", "reason": "no_overlapping_etf_dates"}

    ev_d, st = _apply_date_budget(
        etf_elig,
        max(1, len(priced_etfs)),
        _LIGHT_SCREENER_STOCK_DATE_BUDGET,
        None,
        hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES,
        stride_trigger_dates=_ETF_STRIDE_TRIGGER_DATES,
        work_trigger=_SCREENER_WORK_TRIGGER,
    )

    local_mv_owned = False
    eff_mv = mv_hist
    if eff_mv is None:
        eff_mv = compute_market_view_history(features) if not features.empty else {}
        local_mv_owned = True
    pit_mv = _build_pit_market_view_decisions_for_dates(features, eff_mv, {d.isoformat() for d in ev_d})
    if local_mv_owned:
        del eff_mv

    cached_db = _CachedReadOnlySession(
        db,
        max_entries=128,
        max_rows_per_query=20_000,
        max_total_rows=100_000,
    )
    try:
        pool_etf: dict[str, list[dict[str, Any]]] = {}
        for d in ev_d:
            di = d.isoformat()
            act_d = active_etfs_by_date.get(di, set())
            payload = etf_recommendations(
                cached_db,
                strategy_decisions=pit_mv.get(di, {}),
                strategy_as_of=di,
                only_active=None,
                limit=100,
                as_of=di,
            )
            rows_e = []
            for it in payload.get("items") or []:
                eid = str(it.get("etf_id") or "")
                if eid not in act_d:
                    continue
                w_view = float(it.get("weighted_view_score") or 0.0)
                w_ret = float(it.get("weighted_return_20d_pct") or 0.0)
                b_wt = float(it.get("bullish_weight_pct") or 0.0)
                t10 = float(it.get("top10_weight_pct") or 0.0)
                fresh = str(it.get("freshness") or "stale")
                c_view = max(0.0, min(100.0, 50.0 + w_view * 0.5))
                c_mom = max(0.0, min(100.0, 50.0 + w_ret * 3.0))
                c_brd = max(0.0, min(100.0, b_wt))
                c_div = max(35.0, min(100.0, 100.0 - max(0.0, t10 - 55.0) * 1.5))
                c_fr = 100.0 if fresh == "current" else (72.0 if fresh == "recent" else 25.0)
                rows_e.append({"etf_id": eid, "view": c_view, "mom": c_mom, "brd": c_brd, "div": c_div, "fresh": c_fr})
            pool_etf[di] = rows_e
    finally:
        cached_db.clear()
        del pit_mv
        if local_mv_owned:
            gc.collect()
            _malloc_trim()

    return {
        "status": "ready",
        "ev_d": ev_d,
        "total_window_dates": len(etf_elig),
        "sampling_stride": st,
        "pool_etf": pool_etf,
    }


def _evaluate_etf_screener_from_pool(
    etf_precomp: dict[str, Any],
    price_index: ForwardPriceIndex,
    *,
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
) -> tuple[dict[str, Any], np.ndarray, list[float], int]:
    """Score precomputed ETF recommendation pool on price_index."""
    if etf_precomp.get("status") != "ready":
        reason = str(etf_precomp.get("reason") or "no_etf_holdings_data")
        return _unavailable_screener_entry("etf_recommendations", 10, reason), np.empty(0), [], 0

    ev_d = etf_precomp["ev_d"]
    total_window_dates = int(etf_precomp["total_window_dates"])
    st = int(etf_precomp["sampling_stride"])
    pool_etf = etf_precomp["pool_etf"]

    specs_etf = [
        ("etf_base_58", (0, 0), (0.35, 0.25, 0.15, 0.15, 0.10), 58.0),
        ("etf_mom_heavy", (1, 0), (0.20, 0.45, 0.15, 0.10, 0.10), 58.0),
        ("etf_view_heavy", (0, 1), (0.45, 0.15, 0.20, 0.10, 0.10), 58.0),
        ("etf_breadth_tilt", (1, 1), (0.30, 0.30, 0.25, 0.10, 0.05), 58.0),
        ("etf_div_tilt", (2, 0), (0.25, 0.35, 0.10, 0.20, 0.10), 58.0),
        ("etf_base_68", (0, 2), (0.35, 0.25, 0.15, 0.15, 0.10), 68.0),
    ]
    cfgs = []
    for cid, coord, (wv, wm, wb, wd, wf), min_sc in specs_etf:
        recs = []
        for di, items in pool_etf.items():
            for r in items:
                sc = wv * r["view"] + wm * r["mom"] + wb * r["brd"] + wd * r["div"] + wf * r["fresh"]
                recs.append((di, r["etf_id"], "long", sc, sc >= min_sc))
        cfgs.append({"config_id": cid, "coord": coord, "params": {"weights": [wv, wm, wb, wd, wf], "min_score": min_sc}, "records": recs})
    e, slv, sh = _evaluate_screener_grid(
        "etf_recommendations",
        primary_horizon=10,
        eval_dates=ev_d,
        total_window_dates=total_window_dates,
        sampling_stride=st,
        grid_configs=cfgs,
        price_index=price_index,
        daily_bench_by_h=daily_bench_by_h,
        use_adjusted=use_adjusted,
        pit_caveats=["conservative_equity_sell_tax_0.30pct_applied_actual_tw_etf_tax_0.10pct"],
    )
    return e, slv, sh, int(e.get("grid_trial_count") or 0)


def _calibrate_etf_screener(
    db: Session,
    existing_tables: set[str],
    etf_price_index: ForwardPriceIndex,
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray],
    *,
    as_of_d: date,
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
    etf_h_rows: list[Any] | None = None,
) -> tuple[dict[str, Any], np.ndarray, list[float], int]:
    """Run screener #12 (etf_recommendations) using compact ETF-only price index + PIT mv_hist."""
    load_start_iso = (as_of_d - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)).isoformat()
    etf_precomp = _prepare_etf_screener_pool(
        db,
        existing_tables,
        features,
        mv_hist,
        load_start_iso=load_start_iso,
        as_of_d=as_of_d,
    )
    return _evaluate_etf_screener_from_pool(
        etf_precomp,
        etf_price_index,
        daily_bench_by_h=daily_bench_by_h,
        use_adjusted=use_adjusted,
    )


def _calibrate_all_screeners(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    price_index: ForwardPriceIndex,
    equity_sids: set[str],
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray],
    *,
    as_of_d: date,
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
) -> tuple[dict[str, dict[str, Any]], dict[str, np.ndarray], list[float], int]:
    """Single-pass cached extraction + 6-point in-memory calibration grids for all 12 screeners."""
    results, sleeves, all_trial_sharpes, total_trials, etf_price_index, etf_h_rows = _calibrate_screeners_phase1(
        db,
        existing_tables,
        table_columns,
        price_index,
        equity_sids,
        as_of_d=as_of_d,
        daily_bench_by_h=daily_bench_by_h,
        use_adjusted=use_adjusted,
    )
    e_etf, slv_etf, sh_etf, tr_etf = _calibrate_etf_screener(
        db,
        existing_tables,
        etf_price_index,
        features,
        mv_hist,
        as_of_d=as_of_d,
        daily_bench_by_h=daily_bench_by_h,
        use_adjusted=use_adjusted,
        etf_h_rows=etf_h_rows,
    )
    results["etf_recommendations"] = e_etf
    sleeves["etf_recommendations"] = slv_etf
    all_trial_sharpes.extend(sh_etf)
    total_trials += tr_etf
    return results, sleeves, all_trial_sharpes, total_trials


# ---------------------------------------------------------------------------
# Ex-Dividend Sensitivity Audit (kline_adjusted_research)
# ---------------------------------------------------------------------------


def _audit_ex_dividend_sensitivity(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    ctx: PrecomputedKlineContext,
    base_masks: dict[str, pd.Series],
    requested_families: list[str],
    *,
    as_of_d: date,
    include_adjusted: bool,
    benchmark_raw_vs_adjusted: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only ex-dividend gap / 35%-quarantine & fixed-signal raw vs adjusted audit."""
    if not include_adjusted:
        return {
            "requested": False,
            "available": False,
            "status": "not_requested",
            "reason": None,
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    if "kline_adjusted_research" not in existing_tables:
        return {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_table_missing",
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    cols = table_columns.get("kline_adjusted_research", set())
    if not {"stock_id", "date", "adj_close"} <= cols:
        return {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_missing_required_columns",
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    if ctx.n_rows == 0:
        return {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "no_kline_rows",
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    # Stream kline_adjusted_research in 50k batches directly into compact 1D NumPy arrays
    # aligned onto ctx rows via vectorized composite-key binary search (zero .fetchall(),
    # zero 4.49M-entry adj_lookup dict, never backfilling missing rows).
    n = ctx.n_rows
    n_dates_stride = max(1, len(ctx.unique_dates_iso))
    sid_to_code = {sid: idx for idx, sid in enumerate(ctx.unique_stocks)}
    date_to_code = {d_s: idx for idx, d_s in enumerate(ctx.unique_dates_iso)}
    ctx_keys = ctx.stock_codes.astype(np.int64) * np.int64(n_dates_stride) + ctx.date_codes.astype(np.int64)
    is_keys_sorted = n <= 1 or bool((ctx_keys[1:] > ctx_keys[:-1]).all())
    key_order = None if is_keys_sorted else np.argsort(ctx_keys, kind="mergesort")
    sorted_ctx_keys = ctx_keys if key_order is None else ctx_keys[key_order]

    factors = np.full(n, np.nan, dtype=np.float64)
    div_arr = np.zeros(n, dtype=np.float64)
    split_arr = np.ones(n, dtype=np.float64)
    matched_mask = np.zeros(n, dtype=bool)
    any_valid_adj_row = False

    div_expr = "dividend" if "dividend" in cols else "NULL"
    split_expr = "split_ratio" if "split_ratio" in cols else "NULL"
    load_start_iso = ctx.unique_dates_iso[0] if ctx.unique_dates_iso else "1900-01-01"
    result = db.execute(
        text(
            f"""
            SELECT stock_id, date, adj_close, {div_expr}, {split_expr}
            FROM kline_adjusted_research
            WHERE date BETWEEN :sd AND :ed
              AND adj_close IS NOT NULL AND adj_close > 0
            """
        ),
        {"sd": load_start_iso, "ed": as_of_d.isoformat()},
    )
    try:
        sid_get = sid_to_code.get
        date_get = date_to_code.get
        adj_date_cache: dict[Any, tuple[str, int, int] | None] = {}
        while True:
            batch = result.fetchmany(50_000)
            if not batch:
                break
            b_sc: list[int] = []
            b_dc: list[int] = []
            b_ac: list[float] = []
            b_dv: list[float] = []
            b_sp: list[float] = []
            for r in batch:
                if not r or not r[0] or r[1] is None or r[2] is None or isinstance(r[2], _BOOL_TYPES):
                    continue
                try:
                    ac = float(r[2])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ac) or ac <= 0.0:
                    continue
                r1 = r[1]
                dc = date_get(r1) if isinstance(r1, str) else None
                if dc is not None:
                    any_valid_adj_row = True
                else:
                    d_info = _parse_cached_kline_date(r1, adj_date_cache)
                    if d_info is None:
                        continue
                    any_valid_adj_row = True
                    dc = date_get(d_info[0])
                    if dc is None:
                        continue
                sc = sid_get(str(r[0]))
                if sc is None:
                    continue
                dv = 0.0
                if r[3] is not None and not isinstance(r[3], _BOOL_TYPES):
                    try:
                        tmp_d = float(r[3])
                        if math.isfinite(tmp_d) and tmp_d > 0.0:
                            dv = tmp_d
                    except (TypeError, ValueError):
                        pass
                sp = 1.0
                if r[4] is not None and not isinstance(r[4], _BOOL_TYPES):
                    try:
                        tmp_s = float(r[4])
                        if math.isfinite(tmp_s) and tmp_s > 0.0:
                            sp = tmp_s
                    except (TypeError, ValueError):
                        pass
                b_sc.append(sc)
                b_dc.append(dc)
                b_ac.append(ac)
                b_dv.append(dv)
                b_sp.append(sp)
            if not b_sc:
                continue
            b_keys = (
                np.asarray(b_sc, dtype=np.int64) * np.int64(n_dates_stride)
                + np.asarray(b_dc, dtype=np.int64)
            )
            pos = np.searchsorted(sorted_ctx_keys, b_keys)
            pos_safe = np.minimum(pos, n - 1)
            hit = (pos < n) & (sorted_ctx_keys[pos_safe] == b_keys)
            if not hit.any():
                continue
            hit_pos = pos[hit]
            row_idx = hit_pos if key_order is None else key_order[hit_pos]
            rc_hit = ctx.raw_close[row_idx]
            ok_rc = np.isfinite(rc_hit) & (rc_hit > 0.0)
            if not ok_rc.any():
                continue
            row_idx = row_idx[ok_rc]
            rc_ok = rc_hit[ok_rc]
            ac_ok = np.asarray(b_ac, dtype=np.float64)[hit][ok_rc]
            dv_ok = np.asarray(b_dv, dtype=np.float64)[hit][ok_rc]
            sp_ok = np.asarray(b_sp, dtype=np.float64)[hit][ok_rc]
            with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                fac_ex = ac_ok / rc_ok
                cand_o = ctx.raw_open[row_idx] * fac_ex
                cand_h = ctx.raw_high[row_idx] * fac_ex
                cand_l = ctx.raw_low[row_idx] * fac_ex
                cand_c = rc_ok * fac_ex
            fac_valid = (
                np.isfinite(fac_ex)
                & (fac_ex > 0.0)
                & np.isfinite(cand_o)
                & (cand_o > 0.0)
                & np.isfinite(cand_h)
                & (cand_h > 0.0)
                & np.isfinite(cand_l)
                & (cand_l > 0.0)
                & np.isfinite(cand_c)
                & (cand_c > 0.0)
            )
            factors[row_idx] = np.where(fac_valid, fac_ex, np.nan)
            div_arr[row_idx] = dv_ok
            split_arr[row_idx] = sp_ok
            matched_mask[row_idx] = True
    finally:
        result.close()
    del ctx_keys, sorted_ctx_keys, key_order

    if not any_valid_adj_row:
        return {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_empty_in_window",
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    matched_rows = int(matched_mask.sum())
    if matched_rows == 0:
        return {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "no_matched_adjusted_rows",
            "matched_rows": 0,
            "matched_stocks": 0,
            "dividend_events": 0,
            "split_events": 0,
            "benchmark_raw_vs_adjusted": None,
            "ex_dividend_gap_summary": None,
            "by_family": {},
            "summary": None,
        }

    matched_stocks = int(np.unique(ctx.stock_codes[matched_mask]).size)
    dividend_events = int(((div_arr > 0.0) & matched_mask).sum())
    split_events = int(((np.abs(split_arr - 1.0) > 1e-6) & matched_mask).sum())
    del split_arr, matched_mask

    # 1. Ex-dividend overnight gap & 35%-quarantine audit
    raw_gaps: list[float] = []
    adj_gaps: list[float] = []
    gap_distortions: list[float] = []
    quarantined_35 = 0
    unquarantined_div = 0
    severe_unq_5pct = 0
    notable: list[dict[str, Any]] = []

    div_indices = np.flatnonzero(div_arr > 0.0)
    for idx_i in div_indices.tolist():
        if idx_i <= 0 or ctx.stock_codes[idx_i] != ctx.stock_codes[idx_i - 1]:
            continue
        gap_days = int(ctx.date_ordinals[idx_i] - ctx.date_ordinals[idx_i - 1])
        if gap_days > strategy_lab.RESEARCH_MAX_CONSECUTIVE_GAP_DAYS:
            continue
        prev_c = ctx.raw_close[idx_i - 1]
        cur_o = ctx.raw_open[idx_i]
        cur_c = ctx.raw_close[idx_i]
        if not (math.isfinite(prev_c) and math.isfinite(cur_o) and math.isfinite(cur_c)):
            continue
        if prev_c <= 0.0 or cur_o <= 0.0 or cur_c <= 0.0:
            continue
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            raw_gap = float((cur_o / prev_c - 1.0) * 100.0)
            raw_ctc = float((cur_c / prev_c - 1.0) * 100.0)
        if not (math.isfinite(raw_gap) and math.isfinite(raw_ctc)):
            continue
        raw_gaps.append(raw_gap)

        if abs(raw_ctc) > (strategy_lab.RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9):
            quarantined_35 += 1
        else:
            unquarantined_div += 1
            if raw_gap <= -5.0:
                severe_unq_5pct += 1

        f_cur = factors[idx_i]
        f_prev = factors[idx_i - 1]
        adj_gap: float | None = None
        if math.isfinite(f_cur) and math.isfinite(f_prev) and f_cur > 0.0 and f_prev > 0.0:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                adj_num = float(cur_o * f_cur)
                adj_den = float(prev_c * f_prev)
                if math.isfinite(adj_num) and math.isfinite(adj_den) and adj_num > 0.0 and adj_den > 0.0:
                    cand_adj_gap = float((adj_num / adj_den - 1.0) * 100.0)
                    if math.isfinite(cand_adj_gap):
                        adj_gap = cand_adj_gap
                        adj_gaps.append(adj_gap)
                        dist_val = adj_gap - raw_gap
                        if math.isfinite(dist_val):
                            gap_distortions.append(dist_val)

        notable.append(
            {
                "stock_id": ctx.unique_stocks[int(ctx.stock_codes[idx_i])],
                "date": ctx.unique_dates_iso[int(ctx.date_codes[idx_i])],
                "dividend": _clean_float(float(div_arr[idx_i]), 4),
                "raw_overnight_gap_pct": _clean_float(raw_gap, 3),
                "adjusted_overnight_gap_pct": _clean_float(adj_gap, 3),
                "raw_close_to_close_pct": _clean_float(raw_ctc, 3),
                "quarantined_by_35pct": bool(abs(raw_ctc) > (strategy_lab.RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9)),
            }
        )

    def _safe_list_stat(vals: list[float], fn: str) -> float | None:
        if not vals:
            return None
        arr = np.asarray(vals, dtype=np.float64)
        arr = arr[np.isfinite(arr)]
        if arr.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if fn == "mean":
                out_v = float(arr.mean())
                if not math.isfinite(out_v):
                    out_v = float((arr / float(arr.size)).sum())
            elif fn == "median":
                m_abs = float(np.max(np.abs(arr)))
                out_v = float(np.median(arr / m_abs)) * m_abs if (m_abs > 1e150 and math.isfinite(m_abs)) else float(np.median(arr))
            else:
                out_v = float(np.min(arr))
            return out_v if math.isfinite(out_v) else None

    notable.sort(key=lambda x: x["raw_overnight_gap_pct"] if x["raw_overnight_gap_pct"] is not None else 0.0)
    mean_gap_dist = _clean_float(_safe_list_stat(gap_distortions, "mean"), 3)
    ex_div_gap_summary = {
        "evaluated_dividend_events": len(raw_gaps),
        "quarantined_by_35pct_count": quarantined_35,
        "unquarantined_dividend_events": unquarantined_div,
        "severe_unquarantined_gaps_ge_5pct": severe_unq_5pct,
        "avg_raw_overnight_gap_pct": _clean_float(_safe_list_stat(raw_gaps, "mean"), 3),
        "median_raw_overnight_gap_pct": _clean_float(_safe_list_stat(raw_gaps, "median"), 3),
        "worst_raw_overnight_gap_pct": _clean_float(_safe_list_stat(raw_gaps, "min"), 3),
        "avg_adjusted_overnight_gap_pct": _clean_float(_safe_list_stat(adj_gaps, "mean"), 3),
        "avg_gap_distortion_pct": mean_gap_dist,
        "mean_gap_adjustment_pct": mean_gap_dist,
        "notable_examples": notable[:5],
    }

    # 2. Fixed-signal raw vs adjusted total-return OHLC trade & phantom stop-out audit per family
    #    (vectorized directly on matched trades — ZERO full-length Python OHLC lists or adj_o..c copies!)
    fin_factor = np.isfinite(factors) & (factors > 0.0)
    fin_csum = np.concatenate(([0], np.cumsum(fin_factor.astype(np.int32))))
    div_csum = np.concatenate(([0], np.cumsum((div_arr > 0.0).astype(np.int32))))
    del fin_factor, div_arr

    slip_buy = 1.0 + SLIPPAGE_BPS_PER_SIDE / 10000.0
    slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0

    def _eval_managed_exit_batch(
        sig_arr: np.ndarray,
        entry_o: np.ndarray,
        h_p: int,
        base_defn: strategy_lab.StrategyDefinition,
        scale_factors: np.ndarray | None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Vectorized raw/adjusted managed-exit replay returning (net_returns, stopped_flags)."""
        m_n = sig_arr.size
        entry_idx = sig_arr + 1
        prim_last = sig_arr + h_p
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if base_defn.direction == "avoid" or base_defn.exit_policy == "avoidance_horizon":
                if scale_factors is None:
                    exit_px = ctx.raw_close[prim_last]
                else:
                    exit_px = ctx.raw_close[prim_last] * scale_factors[prim_last]
                return -((exit_px / entry_o - 1.0) * 100.0), np.zeros(m_n, dtype=bool)

            uses_bracket = base_defn.exit_policy == "bracket_trailing"
            stop = entry_o * (1.0 - float(base_defn.stop_pct) / 100.0)
            has_target = uses_bracket and float(base_defn.target_pct) > 0.0
            target = entry_o * (1.0 + float(base_defn.target_pct) / 100.0) if has_target else None
            peak = entry_o.copy()
            trailing_trigger = entry_o * 1.08
            trailing_floor = entry_o * 1.01

            if scale_factors is None:
                exit_px = ctx.raw_close[prim_last].copy()
            else:
                exit_px = ctx.raw_close[prim_last] * scale_factors[prim_last]
        active = np.ones(m_n, dtype=bool)
        stopped = np.zeros(m_n, dtype=bool)

        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            for step in range(h_p):
                act_idx = np.flatnonzero(active)
                if act_idx.size == 0:
                    break
                bar_pos = entry_idx[act_idx] + step
                if scale_factors is None:
                    bo = ctx.raw_open[bar_pos]
                    bh = ctx.raw_high[bar_pos]
                    bl = ctx.raw_low[bar_pos]
                else:
                    sf = scale_factors[bar_pos]
                    bo = ctx.raw_open[bar_pos] * sf
                    bh = ctx.raw_high[bar_pos] * sf
                    bl = ctx.raw_low[bar_pos] * sf
                st = stop[act_idx]

                # Priority 1: gap_stop
                hit_gap = bo <= st
                if hit_gap.any():
                    g_i = act_idx[hit_gap]
                    exit_px[g_i] = bo[hit_gap]
                    stopped[g_i] = True
                    active[g_i] = False

                rem_mask = ~hit_gap
                if not rem_mask.any():
                    continue

                # Priority 2: stop_first_same_bar & risk_stop / trailing_stop
                hit_stop = rem_mask & (bl <= st)
                if hit_stop.any():
                    s_i = act_idx[hit_stop]
                    exit_px[s_i] = st[hit_stop]
                    stopped[s_i] = True
                    active[s_i] = False

                rem_mask = rem_mask & (~hit_stop)
                if not rem_mask.any():
                    continue

                # Priority 3: target (bracket_trailing only)
                if has_target and target is not None:
                    tg = target[act_idx]
                    hit_tgt = rem_mask & (bh >= tg)
                    if hit_tgt.any():
                        t_i = act_idx[hit_tgt]
                        exit_px[t_i] = tg[hit_tgt]
                        active[t_i] = False
                    rem_mask = rem_mask & (~hit_tgt)
                    if not rem_mask.any():
                        continue

                # Priority 4: End-of-bar peak & trailing stop update (effective NEXT bar)
                if uses_bracket:
                    surv = act_idx[rem_mask]
                    surv_h = bh[rem_mask]
                    new_peak = np.maximum(peak[surv], surv_h)
                    peak[surv] = new_peak
                    trig = new_peak >= trailing_trigger[surv]
                    if trig.any():
                        tr_i = surv[trig]
                        tr_stop = np.maximum(trailing_floor[tr_i], new_peak[trig] * 0.93)
                        stop[tr_i] = np.maximum(stop[tr_i], tr_stop)

            slip_factor = slip_sell / slip_buy
            ratio = exit_px / entry_o
            nets = np.where(
                np.isfinite(ratio) & (ratio > 0.0),
                (ratio * slip_factor - 1.0) * 100.0 - ROUND_TRIP_COST_PCT,
                np.nan,
            )
            nets = np.where(np.isfinite(nets), nets, np.nan)
        return nets, stopped

    by_family: dict[str, dict[str, Any]] = {}
    tot_matched = 0
    tot_cross_div = 0
    tot_phantom = 0
    fam_ret_deltas: list[float] = []
    fam_stop_deltas: list[float] = []

    for fam in requested_families:
        base_defn = FAMILY_BASE_DEFINITION[fam]
        base_id = base_defn.id
        b_mask = base_masks.get(base_id)
        if b_mask is None:
            continue
        raw_bundle = simulate_grid_trades(
            ctx,
            b_mask.fillna(False) if hasattr(b_mask, "fillna") else b_mask,
            config_id=base_id,
            coord=(0, 0, 0),
            direction=base_defn.direction,
            primary_horizon=base_defn.primary_horizon,
            stop_pct=base_defn.stop_pct,
            target_pct=base_defn.target_pct,
            cooldown_days=base_defn.cooldown_days,
            exit_policy=base_defn.exit_policy,
            use_adjusted=False,
        )
        h_p = int(base_defn.primary_horizon)
        sig_raw = raw_bundle.signal_row_idx
        if sig_raw.size > 0:
            prim_end_arr = sig_raw + h_p + 1
            ok_span = prim_end_arr <= n
            if ok_span.any():
                pe_safe = np.minimum(prim_end_arr, n)
                pl_safe = pe_safe - 1
                # Require complete clean same-stock/same-segment span & finite adjusted factors on [entry_i .. prim_end - 1]
                ok_span &= (
                    (ctx.stock_codes[pl_safe] == ctx.stock_codes[sig_raw])
                    & (ctx.raw_seg[pl_safe] == ctx.raw_seg[sig_raw])
                    & ((fin_csum[pe_safe] - fin_csum[sig_raw + 1]) == h_p)
                )
            sig_ok = sig_raw[ok_span]
        else:
            sig_ok = sig_raw

        if sig_ok.size > 0:
            entry_idx_ok = sig_ok + 1
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                r_eo_arr = _py_round_array(ctx.raw_open[entry_idx_ok], 8)
                a_eo_arr = _py_round_array(ctx.raw_open[entry_idx_ok] * factors[entry_idx_ok], 8)
            ok_eo = np.isfinite(r_eo_arr) & (r_eo_arr > 0.0) & np.isfinite(a_eo_arr) & (a_eo_arr > 0.0)
            if not ok_eo.all():
                sig_ok = sig_ok[ok_eo]
                entry_idx_ok = entry_idx_ok[ok_eo]
                r_eo_arr = r_eo_arr[ok_eo]
                a_eo_arr = a_eo_arr[ok_eo]

        m_cnt = int(sig_ok.size)
        if m_cnt > 0:
            # Count dividends strictly AFTER t+1 entry open bar: bars [entry_i + 1 .. prim_end - 1]
            crosses_div_arr = (div_csum[sig_ok + h_p + 1] - div_csum[entry_idx_ok + 1]) > 0
            r_arr, r_stopped_arr = _eval_managed_exit_batch(sig_ok, r_eo_arr, h_p, base_defn, None)
            a_arr, a_stopped_arr = _eval_managed_exit_batch(sig_ok, a_eo_arr, h_p, base_defn, factors)
            fin_pair = np.isfinite(r_arr) & np.isfinite(a_arr)
            if not fin_pair.all():
                r_arr = r_arr[fin_pair]
                a_arr = a_arr[fin_pair]
                r_stopped_arr = r_stopped_arr[fin_pair]
                a_stopped_arr = a_stopped_arr[fin_pair]
                crosses_div_arr = crosses_div_arr[fin_pair]
                m_cnt = int(r_arr.size)
        if m_cnt > 0:
            cross_div_n = int(crosses_div_arr.sum())
            raw_stops = int(r_stopped_arr.sum())
            adj_stops = int(a_stopped_arr.sum())
            phantom_n = int((crosses_div_arr & r_stopped_arr & (~a_stopped_arr)).sum())

            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                r_avg_v = float(r_arr.mean())
                if not math.isfinite(r_avg_v):
                    r_avg_v = float((r_arr / float(m_cnt)).sum())
                a_avg_v = float(a_arr.mean())
                if not math.isfinite(a_avg_v):
                    a_avg_v = float((a_arr / float(m_cnt)).sum())
                r_avg = r_avg_v if math.isfinite(r_avg_v) else None
                a_avg = a_avg_v if math.isfinite(a_avg_v) else None
                r_wr = float((r_arr > 0.0).mean()) * 100.0
                a_wr = float((a_arr > 0.0).mean()) * 100.0
                r_sr = float(raw_stops) / float(m_cnt) * 100.0
                a_sr = float(adj_stops) / float(m_cnt) * 100.0
                ret_delta = (a_avg - r_avg) if (a_avg is not None and r_avg is not None and math.isfinite(a_avg - r_avg)) else None
                stop_delta = a_sr - r_sr
            if ret_delta is not None:
                fam_ret_deltas.append(ret_delta)
            fam_stop_deltas.append(stop_delta)
        else:
            cross_div_n = 0
            phantom_n = 0
            r_avg = a_avg = r_wr = a_wr = r_sr = a_sr = ret_delta = stop_delta = None

        tot_matched += m_cnt
        tot_cross_div += cross_div_n
        tot_phantom += phantom_n

        by_family[f"strategy_lab:{fam}"] = {
            "base_variant_id": base_id,
            "matched_trade_count": m_cnt,
            "trades_crossing_dividend_count": cross_div_n,
            "raw_avg_net_return_pct": _clean_float(r_avg, 3),
            "adjusted_avg_net_return_pct": _clean_float(a_avg, 3),
            "return_delta_pct": _clean_float(ret_delta, 3),
            "raw_win_rate_pct": _clean_float(r_wr, 2),
            "adjusted_win_rate_pct": _clean_float(a_wr, 2),
            "raw_stop_out_rate_pct": _clean_float(r_sr, 2),
            "adjusted_stop_out_rate_pct": _clean_float(a_sr, 2),
            "stop_out_rate_delta_pct": _clean_float(stop_delta, 2),
            "phantom_stop_outs_count": phantom_n,
        }

    return {
        "requested": True,
        "available": True,
        "status": "applied",
        "reason": None,
        "matched_rows": matched_rows,
        "matched_stocks": matched_stocks,
        "dividend_events": dividend_events,
        "split_events": split_events,
        "benchmark_raw_vs_adjusted": benchmark_raw_vs_adjusted,
        "ex_dividend_gap_summary": ex_div_gap_summary,
        "by_family": by_family,
        "summary": {
            "total_matched_trades": tot_matched,
            "total_trades_crossing_dividend": tot_cross_div,
            "total_phantom_stop_outs": tot_phantom,
            "avg_return_delta_pct": _clean_float(float(np.mean(fam_ret_deltas)), 3) if fam_ret_deltas else None,
            "avg_stop_out_rate_delta_pct": _clean_float(float(np.mean(fam_stop_deltas)), 2) if fam_stop_deltas else None,
        },
    }


# ---------------------------------------------------------------------------
# Family Argument Validation & Top-Level Orchestrator
# ---------------------------------------------------------------------------


def _normalize_requested_families(families: list[str] | Sequence[str] | None) -> list[str]:
    if families is None:
        return list(STRATEGY_LAB_FAMILY_NAMES)
    raw = [str(f).strip() for f in families if str(f).strip()]
    if not raw:
        raise ValueError(
            "families must be non-empty when specified. "
            f"Valid families: {', '.join(STRATEGY_LAB_FAMILY_NAMES)}"
        )
    valid_set = set(STRATEGY_LAB_FAMILY_NAMES)
    normalized: list[str] = []
    unknown: list[str] = []
    for item in raw:
        bare = item.split(":", 1)[1] if item.startswith("strategy_lab:") else item
        if bare not in valid_set:
            unknown.append(item)
        elif bare not in normalized:
            normalized.append(bare)
    if unknown:
        raise ValueError(
            f"Unknown strategy family name(s): {', '.join(unknown)}. "
            f"Valid families: {', '.join(STRATEGY_LAB_FAMILY_NAMES)}"
        )
    return normalized


def run_walk_forward_calibration(
    database_path: str | Path,
    *,
    as_of: str | None = None,
    families: list[str] | None = None,
    include_screeners: bool = True,
    include_candidates: bool = True,
    include_market_view: bool = True,
    include_adjusted: bool = False,
) -> dict[str, Any]:
    """Run strictly read-only nested walk-forward strategy calibration & candidate discovery."""
    db_path = Path(database_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {db_path}")

    requested_families = _normalize_requested_families(families)
    as_of_d = _parse_strict_iso_date(as_of, "as_of")
    if as_of_d is not None:
        as_of_ord = as_of_d.toordinal()
        if as_of_ord < _MIN_NS_ORDINAL or as_of_ord > _MAX_NS_ORDINAL:
            raise ValueError(
                f"Invalid as_of date {as_of_d.isoformat()!r}: outside supported "
                f"datetime64[ns] range [{date.fromordinal(_MIN_NS_ORDINAL).isoformat()}, "
                f"{date.fromordinal(_MAX_NS_ORDINAL).isoformat()}]"
            )

    # Pre-run tri-file SHA-256 snapshot
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    has_nonempty_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    open_mode = (
        "mode=ro + PRAGMA query_only=ON"
        if has_nonempty_wal
        else "mode=ro&immutable=1 + PRAGMA query_only=ON"
    )
    hashes_before = _snapshot_sqlite_hashes(db_path)

    engine = create_read_only_engine(db_path)
    try:
        with Session(engine) as db:
            q_only = db.execute(text("PRAGMA query_only")).scalar_one()
            if int(q_only or 0) != 1:
                raise RuntimeError("SQLite session is not in PRAGMA query_only=ON mode")

            existing_tables, table_columns = _inspect_schema(db)

            # Resolve effective as_of skipping corrupt or out-of-bounds datetime64[ns] DB dates
            if as_of_d is None and "kline_technical" in existing_tables:
                d_rows = db.execute(
                    text(
                        """
                        SELECT DISTINCT date FROM kline_technical
                        WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                          AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
                          AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
                          AND typeof(volume) IN ('integer', 'real')
                          AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
                          AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
                          AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
                          AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                        ORDER BY date DESC
                        """
                    )
                ).fetchall()
                for row in d_rows:
                    if not row or row[0] is None:
                        continue
                    cd = _canonical_date_str(row[0])
                    if cd is None:
                        continue
                    try:
                        cand_d = date.fromisoformat(cd)
                    except (ValueError, OverflowError):
                        continue
                    cand_ord = cand_d.toordinal()
                    if cand_ord < _MIN_NS_ORDINAL or cand_ord > _MAX_NS_ORDINAL:
                        continue
                    as_of_d = cand_d
                    break

            # Load stock_basic.industry map once (for PIT industry_relative_strength)
            industry_map: dict[str, str | None] = {}
            if "stock_basic" in existing_tables and "industry" in table_columns.get("stock_basic", set()):
                for r in db.execute(text("SELECT stock_id, industry FROM stock_basic")).fetchall():
                    if r and r[0]:
                        industry_map[str(r[0])] = str(r[1]) if r[1] is not None else None

            before_after: list[dict[str, Any]] = []
            market_view_cal: dict[str, Any] = {
                "status": "skipped",
                "primary_horizon": "5d",
                "trial_count": 0,
                "factor_diagnostics": {},
                "baseline_weights": dict(zip(_MV_FACTOR_NAMES, _MARKET_VIEW_WEIGHT_GRID[0][1])),
                "calibrated_weights": None,
                "baseline": None,
                "calibrated": None,
                "delta": None,
                "selections_by_year": [],
                "two_sided_p_value": None,
                "fdr_q_value": None,
                "deflated_sharpe_prob": None,
                "passes_bonferroni_t": False,
                "promotion_decision": "diagnostic_only",
                "reason_codes": ["skipped_by_request"],
                "pit_caveats": [],
            }
            screener_cal: dict[str, dict[str, Any]] = {}
            candidate_list: list[dict[str, Any]] = []
            ex_div_sens: dict[str, Any] = {
                "requested": bool(include_adjusted),
                "available": False,
                "status": "unavailable" if include_adjusted else "not_requested",
                "reason": "no_kline_data" if include_adjusted else None,
                "matched_rows": 0,
                "matched_stocks": 0,
                "dividend_events": 0,
                "split_events": 0,
                "benchmark_raw_vs_adjusted": None,
                "ex_dividend_gap_summary": None,
                "by_family": {},
                "summary": None,
            }

            trial_breakdown = {
                "strategy_lab_families": 0,
                "market_view": 0,
                "screeners": 0,
                "candidates": 0,
            }
            all_trial_daily_sharpes: list[float] = []
            family_sleeves: list[np.ndarray] = []
            cand_sleeves: list[np.ndarray] = []
            screener_sleeves: dict[str, np.ndarray] = {}
            mv_ic_vec = np.empty(0, dtype=np.float64)

            if as_of_d is not None:
                load_start_iso = (as_of_d - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)).isoformat()
                equity_sids = _load_equity_sids_from_stock_basic(db, existing_tables)
                fam_sharpes: list[float] = []
                cand_sharpes_all: list[float] = []
                sc_sharpes: list[float] = []

                # Phase A: Stream 4-digit equities on a clean unfragmented heap -> build_kline_features
                # -> ctx -> streamed adjusted overlay -> ctx benchmark -> market_view / 9 families /
                # 6 candidates / ex-div audit -> release ALL equity frames BEFORE streaming price_index!
                eq_raw_df, equity_sids = _stream_equity_raw_df(
                    db,
                    existing_tables,
                    as_of_d=as_of_d,
                    equity_sids=equity_sids,
                )
                if not eq_raw_df.empty:
                    features, _ = strategy_lab.build_kline_features(eq_raw_df, as_of=as_of_d)
                else:
                    features = pd.DataFrame()
                del eq_raw_df
                gc.collect()
                _malloc_trim()

                ctx = build_kline_context(
                    features,
                    None,
                    daily_bench_by_h=None,
                    use_adjusted=False,
                )
                use_adj = False
                if include_adjusted and ctx.n_rows > 0:
                    use_adj = _apply_streamed_adjusted_to_ctx(
                        db,
                        existing_tables,
                        table_columns,
                        ctx,
                        load_start_iso=load_start_iso,
                        as_of_d=as_of_d,
                    )
                    gc.collect()
                    _malloc_trim()

                bench_dict, daily_bench_by_h = compute_equal_weight_benchmark_from_ctx(
                    ctx,
                    eval_start_iso=None,
                    eval_end_iso=as_of_d.isoformat(),
                    horizons=CALIBRATION_HORIZONS,
                    use_adjusted=use_adj,
                )
                _populate_ctx_benchmark(ctx, daily_bench_by_h)

                bench_raw_vs_adj: dict[str, dict[str, Any]] | None = None
                if include_adjusted and use_adj and ctx.n_rows > 0:
                    std_horizons: tuple[int, ...] = (1, 3, 5, 10, 20)
                    raw_bench_dict, _ = compute_equal_weight_benchmark_from_ctx(
                        ctx,
                        eval_start_iso=None,
                        eval_end_iso=as_of_d.isoformat(),
                        horizons=std_horizons,
                        use_adjusted=False,
                    )
                    adj_bench_dict = (
                        bench_dict
                        if all(h in CALIBRATION_HORIZONS for h in std_horizons)
                        else compute_equal_weight_benchmark_from_ctx(
                            ctx,
                            eval_start_iso=None,
                            eval_end_iso=as_of_d.isoformat(),
                            horizons=std_horizons,
                            use_adjusted=True,
                        )[0]
                    )
                    bench_deltas: dict[str, dict[str, Any]] = {}
                    for h in std_horizons:
                        hk = f"{h}d"
                        r_val = (raw_bench_dict["horizons"].get(hk) or {}).get("avg_return_pct")
                        a_val = (adj_bench_dict["horizons"].get(hk) or {}).get("avg_return_pct")
                        bench_deltas[hk] = {
                            "raw_avg_return_pct": r_val,
                            "adjusted_avg_return_pct": a_val,
                            "delta_pct": _clean_float(a_val - r_val, 3)
                            if r_val is not None and a_val is not None
                            else None,
                        }
                    bench_raw_vs_adj = bench_deltas

                # Compute mv_hist only when needed (market_view or ETF screener pool)
                mv_hist: dict[str, np.ndarray] | None = (
                    compute_market_view_history(features)
                    if (include_market_view and not features.empty)
                    else ({} if include_market_view else None)
                )

                # Precompute tiny (< 300 KB) ETF recommendation pool while features/mv_hist are resident
                etf_precomp: dict[str, Any] = {"status": "unavailable", "reason": "skipped"}
                if include_screeners:
                    etf_precomp = _prepare_etf_screener_pool(
                        db,
                        existing_tables,
                        features,
                        mv_hist,
                        load_start_iso=load_start_iso,
                        as_of_d=as_of_d,
                    )

                # Compute PIT industry_relative_strength once (shared by market_view & candidates)
                if include_market_view or include_candidates:
                    irs_score, delta_ret20, irs_cov_stats = compute_industry_relative_strength(
                        features, ctx, industry_map
                    )
                else:
                    irs_score = np.empty(0, dtype=np.float64)
                    delta_ret20 = np.empty(0, dtype=np.float64)
                    irs_cov_stats = {"industry_peer_coverage_pct": 0.0, "market_fallback_pct": 0.0}

                # Stage 3: market_view_calibration (drop unused mv_hist keys first, then release mv_hist!)
                if include_market_view:
                    if mv_hist:
                        mv_hist = {
                            k: mv_hist[k]
                            for k in ("trend_score", "signed_volume_score")
                            if k in mv_hist
                        }
                        gc.collect()
                        _malloc_trim()
                    market_view_cal, mv_ic_vec = _calibrate_market_view(
                        features, ctx, mv_hist or {}, irs_score, irs_cov_stats, use_adjusted=use_adj
                    )
                    trial_breakdown["market_view"] = int(market_view_cal.get("trial_count") or 0)
                del mv_hist
                del irs_score
                gc.collect()
                _malloc_trim()

                # Stage 4: Strategy Lab 9-Family Nested Walk-Forward Calibration (one family at a time!)
                base_masks = strategy_lab.strategy_masks(features) if not features.empty else {}
                for fam in requested_families:
                    base_defn = FAMILY_BASE_DEFINITION[fam]
                    direction = base_defn.direction
                    if features.empty:
                        empty_b = _empty_oos_flat_metrics(variant_id=base_defn.id, direction=direction)
                        empty_c = _empty_oos_flat_metrics(direction=direction)
                        before_after.append(
                            {
                                "strategy_id": f"strategy_lab:{fam}",
                                "family": fam,
                                "direction": direction,
                                "base_variant_id": base_defn.id,
                                "grid_trial_count": 0,
                                "baseline": empty_b,
                                "calibrated": empty_c,
                                "calibrated_params": None,
                                "delta": _compute_delta_dict(empty_b, empty_c),
                                "selections_by_year": [],
                                "plateau_stability": compute_plateau_stability({}, None, direction=direction),
                                "two_sided_p_value": None,
                                "fdr_q_value": None,
                                "deflated_sharpe_prob": None,
                                "passes_bonferroni_t": False,
                                "promotion_decision": "diagnostic_only",
                                "reason_codes": ["oos_sample_insufficient"],
                            }
                        )
                        family_sleeves.append(np.empty(0, dtype=np.float64))
                        continue

                    base_mask, grid_specs = _build_family_grid_specs(fam, features, base_masks)
                    base_bundle = simulate_grid_trades(
                        ctx,
                        base_mask,
                        config_id=base_defn.id,
                        coord=(-1, -1, -1),
                        direction=direction,
                        primary_horizon=base_defn.primary_horizon,
                        stop_pct=base_defn.stop_pct,
                        target_pct=base_defn.target_pct,
                        cooldown_days=base_defn.cooldown_days,
                        exit_policy=base_defn.exit_policy,
                        use_adjusted=use_adj,
                    )
                    grid_bundles = [
                        simulate_grid_trades(
                            ctx,
                            spec["mask"].fillna(False),
                            config_id=spec["config_id"],
                            coord=spec["coord"],
                            direction=direction,
                            primary_horizon=spec["primary_horizon"],
                            stop_pct=spec["stop_pct"],
                            target_pct=spec["target_pct"],
                            cooldown_days=spec["cooldown_days"],
                            exit_policy=spec["exit_policy"],
                            params=spec["params"],
                            use_adjusted=use_adj,
                        )
                        for spec in grid_specs
                    ]
                    wf = _run_nested_walk_forward_grid(
                        ctx,
                        grid_bundles,
                        base_bundle=base_bundle,
                        direction=direction,
                    )
                    trial_breakdown["strategy_lab_families"] += len(grid_bundles)
                    fam_sharpes.extend(wf["trial_daily_sharpes"])
                    family_sleeves.append(wf["sleeve_daily"])

                    before_after.append(
                        {
                            "strategy_id": f"strategy_lab:{fam}",
                            "family": fam,
                            "direction": direction,
                            "base_variant_id": base_defn.id,
                            "grid_trial_count": len(grid_bundles),
                            "baseline": wf["baseline"],
                            "calibrated": wf["calibrated"],
                            "calibrated_params": wf["calibrated_params"],
                            "delta": _compute_delta_dict(wf["baseline"], wf["calibrated"]),
                            "selections_by_year": wf["selections_by_year"],
                            "plateau_stability": wf["plateau_stability"],
                            "two_sided_p_value": None,
                            "fdr_q_value": None,
                            "deflated_sharpe_prob": None,
                            "passes_bonferroni_t": False,
                            "promotion_decision": "diagnostic_only",
                            "reason_codes": [],
                        }
                    )
                    del base_bundle
                    del grid_bundles

                # Drop unused variant masks before candidate feature augmentation
                needed_base_ids = {FAMILY_BASE_DEFINITION[f].id for f in requested_families}
                base_masks = {k: v for k, v in base_masks.items() if k in needed_base_ids}

                # Candidate strategies (6 predeclared Taiwan strategies)
                if include_candidates:
                    aux = augment_candidate_features(features, ctx, delta_ret20)
                    candidate_list, cand_sleeves, cand_sharpes, cand_trials = _evaluate_candidate_strategies(
                        features, ctx, aux, use_adjusted=use_adj
                    )
                    trial_breakdown["candidates"] = cand_trials
                    cand_sharpes_all.extend(cand_sharpes)
                    del aux

                # Reclaim ~1.5 GB features DataFrame BEFORE ex-dividend audit
                del features
                del delta_ret20
                gc.collect()
                _malloc_trim()

                # Ex-dividend sensitivity audit
                ex_div_sens = _audit_ex_dividend_sensitivity(
                    db,
                    existing_tables,
                    table_columns,
                    ctx,
                    base_masks,
                    requested_families,
                    as_of_d=as_of_d,
                    include_adjusted=include_adjusted,
                    benchmark_raw_vs_adjusted=bench_raw_vs_adj,
                )
                del base_masks
                del ctx
                gc.collect()
                _malloc_trim()

                # Phase B (include_screeners=True ONLY): Now that features & ctx are 100% freed
                # and glibc arenas are trimmed, stream price_index & evaluate all 12 screeners!
                if include_screeners:
                    price_index, equity_sids, use_adj_pi = _stream_price_index(
                        db,
                        existing_tables,
                        table_columns,
                        as_of_d=as_of_d,
                        equity_sids=equity_sids,
                        include_adjusted=include_adjusted,
                    )
                    (
                        screener_cal,
                        screener_sleeves,
                        sc_sharpes,
                        sc_trials,
                        _unused_etf_pi,
                        _unused_etf_hr,
                    ) = _calibrate_screeners_phase1(
                        db,
                        existing_tables,
                        table_columns,
                        price_index,
                        equity_sids,
                        as_of_d=as_of_d,
                        daily_bench_by_h=daily_bench_by_h,
                        use_adjusted=use_adj_pi,
                    )
                    del _unused_etf_pi, _unused_etf_hr
                    e_etf, slv_etf, sh_etf, tr_etf = _evaluate_etf_screener_from_pool(
                        etf_precomp,
                        price_index,
                        daily_bench_by_h=daily_bench_by_h,
                        use_adjusted=use_adj_pi,
                    )
                    screener_cal["etf_recommendations"] = e_etf
                    screener_sleeves["etf_recommendations"] = slv_etf
                    sc_sharpes.extend(sh_etf)
                    sc_trials += tr_etf
                    trial_breakdown["screeners"] = sc_trials
                    del price_index
                    del etf_precomp
                    gc.collect()
                    _malloc_trim()

                all_trial_daily_sharpes.extend(sc_sharpes)
                all_trial_daily_sharpes.extend(fam_sharpes)
                all_trial_daily_sharpes.extend(cand_sharpes_all)
                long_horizon_trial_sharpes: list[float] = [*fam_sharpes, *cand_sharpes_all]
                has_only_long_screeners = bool(screener_cal) and all(
                    int(entry.get("evaluated_trading_days") or 0) >= MIN_SCREENER_PROMOTION_DAYS
                    for entry in screener_cal.values()
                    if entry.get("status") != "unavailable"
                )
                if has_only_long_screeners:
                    long_horizon_trial_sharpes.extend(sc_sharpes)
            else:
                long_horizon_trial_sharpes = []
                # Empty database graceful degradation
                for fam in requested_families:
                    base_defn = FAMILY_BASE_DEFINITION[fam]
                    direction = base_defn.direction
                    empty_b = _empty_oos_flat_metrics(variant_id=base_defn.id, direction=direction)
                    empty_c = _empty_oos_flat_metrics(direction=direction)
                    before_after.append(
                        {
                            "strategy_id": f"strategy_lab:{fam}",
                            "family": fam,
                            "direction": direction,
                            "base_variant_id": base_defn.id,
                            "grid_trial_count": 0,
                            "baseline": empty_b,
                            "calibrated": empty_c,
                            "calibrated_params": None,
                            "delta": _compute_delta_dict(empty_b, empty_c),
                            "selections_by_year": [],
                            "plateau_stability": compute_plateau_stability({}, None, direction=direction),
                            "two_sided_p_value": None,
                            "fdr_q_value": None,
                            "deflated_sharpe_prob": None,
                            "passes_bonferroni_t": False,
                            "promotion_decision": "diagnostic_only",
                            "reason_codes": ["oos_sample_insufficient"],
                        }
                    )
                    family_sleeves.append(np.empty(0, dtype=np.float64))
                if include_screeners:
                    for s_id in SCREENER_STRATEGY_IDS:
                        screener_cal[s_id] = _unavailable_screener_entry(s_id, 5, "no_kline_data")
                        screener_sleeves[s_id] = np.empty(0, dtype=np.float64)
                if include_candidates:
                    for cid, disp, ref_fam, direction, ep in _CANDIDATE_META:
                        empty_oos = _empty_oos_flat_metrics(direction=direction)
                        candidate_list.append(
                            {
                                "strategy_id": cid,
                                "display_name": disp,
                                "reference_family": ref_fam,
                                "direction": direction,
                                "exit_policy": ep,
                                "status": "insufficient",
                                "grid_trial_count": 0,
                                "oos_metrics": empty_oos,
                                "sample_count": 0,
                                "avg_return_pct": None,
                                "avg_net_return_pct": None,
                                "excess_return_pct": None,
                                "profit_factor": None,
                                "daily_t_stat": None,
                                "stress_pass": None if direction == "avoid" else False,
                                "positive_years": 0,
                                "years_tested": 0,
                                "calibrated_params": None,
                                "selections_by_year": [],
                                "plateau_stability": compute_plateau_stability({}, None, direction=direction),
                                "two_sided_p_value": None,
                                "fdr_q_value": None,
                                "deflated_sharpe_prob": None,
                                "passes_bonferroni_t": False,
                                "promotion_decision": "diagnostic_only",
                                "reason_codes": ["oos_sample_insufficient"],
                            }
                        )
                        cand_sleeves.append(np.empty(0, dtype=np.float64))

            # Stage 5: Global Multiple-Testing Aggregation (BH-FDR, Bonferroni, DSR) & Strict Promotion Gate
            total_trials = sum(trial_breakdown.values())
            eff_trials = max(1, total_trials)
            bonf_t = bonferroni_t_threshold(eff_trials, alpha=BONFERRONI_ALPHA)
            sr_var_trials: float | None = None
            if len(all_trial_daily_sharpes) >= 2:
                v_emp = float(np.var(np.asarray(all_trial_daily_sharpes, dtype=np.float64), ddof=1))
                if math.isfinite(v_emp) and v_emp > 0.0:
                    sr_var_trials = v_emp
            # Keep same-tier (>=250d) trial Sharpe variance separate from short-window (<250d)
            # screener outliers so 6-11d screener extremes cannot distort 10-year strategy DSR.
            sr_var_long_horizon: float | None = sr_var_trials
            if len(long_horizon_trial_sharpes) >= 2:
                v_lh = float(np.var(np.asarray(long_horizon_trial_sharpes, dtype=np.float64), ddof=1))
                if math.isfinite(v_lh) and v_lh > 0.0:
                    sr_var_long_horizon = v_lh

            # Collect all positive-edge p-values into ONE global BH-FDR vector across M = total_trials
            fdr_slots: list[tuple[str, Any, float | None, float]] = []

            for idx_f, item in enumerate(before_after):
                cal = item["calibrated"]
                raw_p, p_fdr = _positive_edge_p_for_fdr(cal.get("daily_t_stat"), int(cal.get("exit_day_count") or 0))
                fdr_slots.append(("family", idx_f, raw_p, p_fdr))

            if include_market_view and market_view_cal.get("status") == "ready" and market_view_cal.get("calibrated"):
                mv_cal = market_view_cal["calibrated"]
                mv_df_n = int(round(float(mv_cal.get("nw_effective_n") or mv_cal.get("ic_day_count") or 0)))
                raw_p, p_fdr = _positive_edge_p_for_fdr(mv_cal.get("ic_t_stat"), max(2, mv_df_n))
                fdr_slots.append(("market_view", None, raw_p, p_fdr))

            for s_id, entry in screener_cal.items():
                if entry.get("status") == "unavailable":
                    continue
                cal = entry["calibrated"]
                raw_p, p_fdr = _positive_edge_p_for_fdr(cal.get("daily_t_stat"), int(cal.get("exit_day_count") or 0))
                fdr_slots.append(("screener", s_id, raw_p, p_fdr))

            for idx_c, item in enumerate(candidate_list):
                oos = item["oos_metrics"]
                raw_p, p_fdr = _positive_edge_p_for_fdr(oos.get("daily_t_stat"), int(oos.get("exit_day_count") or 0))
                fdr_slots.append(("candidate", idx_c, raw_p, p_fdr))

            q_vals = benjamini_hochberg_qvalues(
                [slot[3] for slot in fdr_slots],
                total_trials=eff_trials,
            )

            # Apply q-values, DSR, passes_bonferroni_t, and strict promotion gate to each surface
            for (kind, key, raw_p, _p_fdr), q_val in zip(fdr_slots, q_vals):
                if kind == "family":
                    item = before_after[key]
                    cal = item["calibrated"]
                    dsr = deflated_sharpe_probability(
                        family_sleeves[key],
                        total_trials=eff_trials,
                        sr_var_trials=sr_var_long_horizon,
                    )
                    t_val = cal.get("daily_t_stat")
                    passes_bonf = bool(t_val is not None and math.isfinite(float(t_val)) and float(t_val) >= bonf_t)
                    dec, reasons = evaluate_promotion_gate(
                        cal,
                        baseline_metrics=item["baseline"],
                        direction=item["direction"],
                        fdr_q_value=q_val,
                        deflated_sharpe_prob=dsr,
                        plateau_stability=item["plateau_stability"],
                        require_250_days=False,
                        require_two_years=True,
                        fdr_alpha=FDR_ALPHA,
                        dsr_min_prob=DSR_MIN_PROB,
                        bonferroni_t_threshold_val=bonf_t,
                        require_bonferroni_t=False,
                    )
                    item["two_sided_p_value"] = _clean_float(raw_p, 6)
                    item["fdr_q_value"] = _clean_float(q_val, 6)
                    item["deflated_sharpe_prob"] = _clean_float(dsr, 4)
                    item["passes_bonferroni_t"] = passes_bonf
                    item["promotion_decision"] = dec
                    item["reason_codes"] = reasons

                elif kind == "market_view":
                    mv_cal = market_view_cal["calibrated"]
                    mv_base = market_view_cal["baseline"]
                    mv_sr_var = market_view_cal.get("trial_ic_ir_variance")
                    mv_eff_n = market_view_cal.get("nw_effective_n")
                    dsr = deflated_sharpe_probability(
                        mv_ic_vec,
                        total_trials=eff_trials,
                        sr_var_trials=mv_sr_var,
                        effective_sample_size=mv_eff_n,
                    )
                    t_val = mv_cal.get("ic_t_stat")
                    passes_bonf = bool(t_val is not None and math.isfinite(float(t_val)) and float(t_val) >= bonf_t)
                    mv_reasons: list[str] = []
                    if int(mv_cal.get("years_tested") or 0) < 2:
                        mv_reasons.append("oos_years_insufficient")
                    if int(mv_cal.get("ic_day_count") or 0) < 20:
                        mv_reasons.append("oos_ic_days_insufficient")
                    if mv_reasons:
                        mv_dec = "diagnostic_only"
                    else:
                        c_ic = mv_cal.get("spearman_rank_ic")
                        b_ic = mv_base.get("spearman_rank_ic") if mv_base else None
                        c_ir = mv_cal.get("ic_ir")
                        b_ir = mv_base.get("ic_ir") if mv_base else None
                        c_sp = mv_cal.get("top_bottom_spread_pct")
                        c_bb = mv_cal.get("bull_bear_spread_pct")
                        if c_ic is None or c_ic <= 0.0:
                            mv_reasons.append("oos_rank_ic_not_positive")
                        if c_ir is None or c_ir <= 0.0:
                            mv_reasons.append("oos_ic_ir_not_positive")
                        if c_sp is None or c_sp <= 0.0:
                            mv_reasons.append("oos_quintile_spread_not_positive")
                        if c_bb is None or c_bb <= 0.0:
                            mv_reasons.append("oos_bull_bear_spread_not_positive")
                        if b_ic is not None and (c_ic is None or c_ic <= b_ic):
                            mv_reasons.append("does_not_beat_baseline_rank_ic")
                        if b_ir is not None and (c_ir is None or c_ir <= b_ir):
                            mv_reasons.append("does_not_beat_baseline_ic_ir")
                        yt = int(mv_cal.get("years_tested") or 0)
                        py = int(mv_cal.get("positive_years") or 0)
                        if yt > 0 and (float(py) / float(yt)) < 0.50:
                            mv_reasons.append("multi_year_consistency_failed")
                        if q_val > FDR_ALPHA:
                            mv_reasons.append("fdr_q_value_above_alpha")
                        if dsr < DSR_MIN_PROB:
                            mv_reasons.append("deflated_sharpe_below_threshold")
                        mv_dec = "retain_baseline" if mv_reasons else "promote"
                    market_view_cal["two_sided_p_value"] = _clean_float(raw_p, 6)
                    market_view_cal["fdr_q_value"] = _clean_float(q_val, 6)
                    market_view_cal["deflated_sharpe_prob"] = _clean_float(dsr, 4)
                    market_view_cal["passes_bonferroni_t"] = passes_bonf
                    market_view_cal["promotion_decision"] = mv_dec
                    market_view_cal["reason_codes"] = mv_reasons

                elif kind == "screener":
                    entry = screener_cal[key]
                    cal = entry["calibrated"]
                    sc_eval_days = int(entry.get("evaluated_trading_days") or 0)
                    sc_sr_var = (
                        sr_var_long_horizon
                        if sc_eval_days >= MIN_SCREENER_PROMOTION_DAYS
                        else sr_var_trials
                    )
                    dsr = deflated_sharpe_probability(
                        screener_sleeves.get(key, np.empty(0, dtype=np.float64)),
                        total_trials=eff_trials,
                        sr_var_trials=sc_sr_var,
                    )
                    t_val = cal.get("daily_t_stat")
                    passes_bonf = bool(t_val is not None and math.isfinite(float(t_val)) and float(t_val) >= bonf_t)
                    dec, reasons = evaluate_promotion_gate(
                        cal,
                        baseline_metrics=entry["baseline"],
                        direction=entry["direction"],
                        fdr_q_value=q_val,
                        deflated_sharpe_prob=dsr,
                        plateau_stability=entry["plateau_stability"],
                        evaluated_trading_days=sc_eval_days,
                        require_250_days=True,
                        require_two_years=True,
                        fdr_alpha=FDR_ALPHA,
                        dsr_min_prob=DSR_MIN_PROB,
                        bonferroni_t_threshold_val=bonf_t,
                        require_bonferroni_t=False,
                    )
                    entry["two_sided_p_value"] = _clean_float(raw_p, 6)
                    entry["fdr_q_value"] = _clean_float(q_val, 6)
                    entry["deflated_sharpe_prob"] = _clean_float(dsr, 4)
                    entry["passes_bonferroni_t"] = passes_bonf
                    entry["promotion_decision"] = dec
                    entry["reason_codes"] = reasons

                elif kind == "candidate":
                    item = candidate_list[key]
                    oos = item["oos_metrics"]
                    dsr = deflated_sharpe_probability(
                        cand_sleeves[key],
                        total_trials=eff_trials,
                        sr_var_trials=sr_var_long_horizon,
                    )
                    t_val = oos.get("daily_t_stat")
                    passes_bonf = bool(t_val is not None and math.isfinite(float(t_val)) and float(t_val) >= bonf_t)
                    dec, reasons = evaluate_promotion_gate(
                        oos,
                        baseline_metrics=None,
                        direction=item["direction"],
                        fdr_q_value=q_val,
                        deflated_sharpe_prob=dsr,
                        plateau_stability=item["plateau_stability"],
                        require_250_days=False,
                        require_two_years=True,
                        fdr_alpha=FDR_ALPHA,
                        dsr_min_prob=DSR_MIN_PROB,
                        bonferroni_t_threshold_val=bonf_t,
                        require_bonferroni_t=False,
                    )
                    item["two_sided_p_value"] = _clean_float(raw_p, 6)
                    item["fdr_q_value"] = _clean_float(q_val, 6)
                    item["deflated_sharpe_prob"] = _clean_float(dsr, 4)
                    item["passes_bonferroni_t"] = passes_bonf
                    item["promotion_decision"] = dec
                    item["reason_codes"] = reasons

            report: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "as_of": as_of_d.isoformat() if as_of_d is not None else None,
                "database_sha256_before": hashes_before["db"],
                "database_sha256_after": None,
                "database_unchanged": False,
                "database_integrity": None,
                "multiple_testing": {
                    "total_trials": int(total_trials),
                    "fdr_alpha": FDR_ALPHA,
                    "bonferroni_alpha": BONFERRONI_ALPHA,
                    "bonferroni_t_threshold": _clean_float(bonf_t, 4),
                    "dsr_min_prob": DSR_MIN_PROB,
                    "method": (
                        "benjamini_hochberg_fdr_positive_edge + "
                        "deflated_sharpe_ratio_bailey_lopez_de_prado_2014 + "
                        "bonferroni_t_threshold + l1_plateau_stability"
                    ),
                    "trial_breakdown": trial_breakdown,
                },
                "before_after": before_after,
                "market_view_calibration": market_view_cal,
                "screener_calibration": screener_cal,
                "candidate_strategies": candidate_list,
                "ex_dividend_sensitivity": ex_div_sens,
            }
    finally:
        engine.dispose()

    # Post-dispose tri-file SHA-256 mutation guard
    hashes_after = _snapshot_sqlite_hashes(db_path)
    db_unchanged = hashes_before["db"] == hashes_after["db"]
    wal_unchanged = hashes_before["wal"] == hashes_after["wal"]
    shm_unchanged = hashes_before["shm"] == hashes_after["shm"]
    if has_nonempty_wal:
        database_unchanged = db_unchanged and wal_unchanged
    else:
        database_unchanged = db_unchanged and wal_unchanged and shm_unchanged

    report["database_sha256_after"] = hashes_after["db"]
    report["database_unchanged"] = bool(database_unchanged)
    report["database_integrity"] = {
        "open_mode": open_mode,
        "has_nonempty_wal": has_nonempty_wal,
        "wal_sha256_before": hashes_before["wal"],
        "wal_sha256_after": hashes_after["wal"],
        "shm_sha256_before": hashes_before["shm"],
        "shm_sha256_after": hashes_after["shm"],
        "wal_unchanged": wal_unchanged,
        "shm_unchanged": shm_unchanged,
    }
    if not database_unchanged:
        raise RuntimeError(
            "Read-only strategy calibration detected SQLite database or sidecar mutation "
            f"(db_unchanged={db_unchanged}, wal_unchanged={wal_unchanged}, shm_unchanged={shm_unchanged})"
        )

    return _sanitize_json(report)


# ---------------------------------------------------------------------------
# Markdown Report Generator
# ---------------------------------------------------------------------------


def _fmt_val(val: Any, suffix: str = "", digits: int = 3) -> str:
    if val is None:
        return "—"
    if isinstance(val, _BOOL_TYPES):
        return "PASS" if val else "FAIL"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if not math.isfinite(num):
        return "—"
    return f"{num:.{digits}f}{suffix}"


def render_calibration_markdown(report: dict[str, Any]) -> str:
    """Render human-readable Markdown summary from a strategy-calibration-v1 report."""
    lines: list[str] = []
    mt = report.get("multiple_testing") or {}
    lines.append("# Walk-Forward Strategy Calibration & Candidate Discovery Report")
    lines.append("")
    lines.append(f"- **Schema Version**: `{report.get('schema_version')}`")
    lines.append(f"- **Generated At (UTC)**: `{report.get('generated_at')}`")
    lines.append(f"- **As-Of Cutoff**: `{report.get('as_of')}`")
    lines.append(f"- **Read-Only DB Integrity**: `unchanged={report.get('database_unchanged')}` (`sha256={report.get('database_sha256_after')}`)")
    lines.append("")

    lines.append("## 1. Multiple-Testing & Anti-Overfitting Controls")
    lines.append("")
    lines.append(f"- **Total Trials (M)**: `{mt.get('total_trials')}` (`breakdown={mt.get('trial_breakdown')}`)")
    lines.append(f"- **BH-FDR Alpha**: `{mt.get('fdr_alpha')}` | **DSR Min Prob**: `{mt.get('dsr_min_prob')}` | **Bonferroni t-Threshold (5% 2-sided)**: `{_fmt_val(mt.get('bonferroni_t_threshold'), digits=4)}`")
    lines.append(f"- **Method**: `{mt.get('method')}`")
    lines.append("")

    lines.append("## 2. Strategy Lab Families — Before vs After (Strict Expanding Walk-Forward OOS)")
    lines.append("")
    lines.append("| Strategy Family | Base Variant | Base Net % | Cal Net % | Delta % | Alpha % | PF | Daily t | Stress | Plateau | FDR q | DSR | Decision |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|---|---:|---:|---|")
    for item in report.get("before_after") or []:
        b = item.get("baseline") or {}
        c = item.get("calibrated") or {}
        d = item.get("delta") or {}
        pl = item.get("plateau_stability") or {}
        pl_s = f"{pl.get('neighbors_passed', 0)}/{pl.get('neighbors_evaluated', 0)} ({'OK' if pl.get('is_stable_plateau') else 'NO'})"
        lines.append(
            f"| `{item.get('strategy_id')}` | `{item.get('base_variant_id')}` | "
            f"{_fmt_val(b.get('avg_net_return_pct'), '%')} | {_fmt_val(c.get('avg_net_return_pct'), '%')} | "
            f"{_fmt_val(d.get('avg_return_pct'), '%')} | {_fmt_val(c.get('excess_return_pct'), '%')} | "
            f"{_fmt_val(c.get('profit_factor'))} | {_fmt_val(c.get('daily_t_stat'))} | "
            f"{_fmt_val(c.get('stress_pass'))} | {pl_s} | "
            f"{_fmt_val(item.get('fdr_q_value'), digits=4)} | {_fmt_val(item.get('deflated_sharpe_prob'), digits=3)} | "
            f"**{item.get('promotion_decision')}** |"
        )
    lines.append("")

    mv = report.get("market_view_calibration") or {}
    lines.append("## 3. Market View Factor Calibration (5d Primary Horizon)")
    lines.append("")
    lines.append(f"- **Status**: `{mv.get('status')}` | **Decision**: **{mv.get('promotion_decision')}** | **Trials**: `{mv.get('trial_count')}`")
    lines.append(f"- **Baseline Weights**: `{mv.get('baseline_weights')}`")
    lines.append(f"- **Calibrated Weights (Latest Fold)**: `{mv.get('calibrated_weights')}`")
    mv_b = mv.get("baseline") or {}
    mv_c = mv.get("calibrated") or {}
    if mv_b or mv_c:
        lines.append("")
        lines.append("| Panel | IC Days | Pearson IC | Spearman RankIC | IC-IR | Q5-Q1 Spread % | Dir Hit % | Pos Years |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---|")
        for lbl, pnl in (("Baseline", mv_b), ("Calibrated", mv_c)):
            lines.append(
                f"| {lbl} | {pnl.get('ic_day_count', 0)} | {_fmt_val(pnl.get('pearson_ic'), digits=4)} | "
                f"{_fmt_val(pnl.get('spearman_rank_ic'), digits=4)} | {_fmt_val(pnl.get('ic_ir'), digits=4)} | "
                f"{_fmt_val(pnl.get('top_bottom_spread_pct'), '%')} | {_fmt_val(pnl.get('hit_rate_pct'), '%', 2)} | "
                f"{pnl.get('positive_years', 0)}/{pnl.get('years_tested', 0)} |"
            )
    lines.append("")

    sc_map = report.get("screener_calibration") or {}
    lines.append("## 4. Non-Strategy-Lab Screener Calibration (12 Screeners)")
    lines.append("")
    if sc_map:
        lines.append("| Screener | Mode | Eval Days | Base Net % | Cal Net % | Alpha % | Stress | FDR q | Decision | Depth Warning |")
        lines.append("|---|---|---:|---:|---:|---:|---|---:|---|---|")
        for s_id, entry in sc_map.items():
            b = entry.get("baseline") or {}
            c = entry.get("calibrated") or {}
            warn = "YES (<250d)" if entry.get("sample_depth_warning") else "No"
            lines.append(
                f"| `{s_id}` | `{entry.get('evaluation_mode')}` | {entry.get('evaluated_trading_days', 0)} | "
                f"{_fmt_val(b.get('avg_net_return_pct'), '%')} | {_fmt_val(c.get('avg_net_return_pct'), '%')} | "
                f"{_fmt_val(c.get('excess_return_pct'), '%')} | {_fmt_val(c.get('stress_pass'))} | "
                f"{_fmt_val(entry.get('fdr_q_value'), digits=4)} | **{entry.get('promotion_decision')}** | {warn} |"
            )
    else:
        lines.append("_Skipped or no screeners evaluated._")
    lines.append("")

    cands = report.get("candidate_strategies") or []
    lines.append("## 5. Predeclared Better Candidate Strategies")
    lines.append("")
    if cands:
        lines.append("| Candidate Strategy | Ref Family | Dir | N | Net % | Alpha % | PF | Daily t | Stress | Plateau | FDR q | DSR | Decision |")
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---|")
        for c in cands:
            oos = c.get("oos_metrics") or {}
            pl = c.get("plateau_stability") or {}
            pl_s = f"{pl.get('neighbors_passed', 0)}/{pl.get('neighbors_evaluated', 0)}"
            lines.append(
                f"| `{c.get('strategy_id')}` | `{c.get('reference_family')}` | `{c.get('direction')}` | "
                f"{oos.get('sample_count', 0)} | {_fmt_val(oos.get('avg_net_return_pct'), '%')} | "
                f"{_fmt_val(oos.get('excess_return_pct'), '%')} | {_fmt_val(oos.get('profit_factor'))} | "
                f"{_fmt_val(oos.get('daily_t_stat'))} | {_fmt_val(oos.get('stress_pass'))} | {pl_s} | "
                f"{_fmt_val(c.get('fdr_q_value'), digits=4)} | {_fmt_val(c.get('deflated_sharpe_prob'), digits=3)} | "
                f"**{c.get('promotion_decision')}** |"
            )
    else:
        lines.append("_Skipped or no candidates evaluated._")
    lines.append("")

    exd = report.get("ex_dividend_sensitivity") or {}
    lines.append("## 6. Ex-Dividend Sensitivity Audit")
    lines.append("")
    lines.append(
        f"- **Requested**: `{exd.get('requested')}` | **Available**: `{exd.get('available')}` | "
        f"**Status**: `{exd.get('status')}` | **Matched Rows**: `{exd.get('matched_rows', 0)}` | "
        f"**Dividend Events**: `{exd.get('dividend_events', 0)}` | **Split Events**: `{exd.get('split_events', 0)}`"
    )
    if exd.get("available"):
        gs = exd.get("ex_dividend_gap_summary") or {}
        sm = exd.get("summary") or {}
        lines.append(
            f"- **35% Quarantine Audit**: `unquarantined={gs.get('unquarantined_dividend_events')}`, "
            f"`quarantined={gs.get('quarantined_by_35pct_count')}`, "
            f"`severe_unquarantined_ge_5pct={gs.get('severe_unquarantined_gaps_ge_5pct')}`, "
            f"`avg_gap_distortion={_fmt_val(gs.get('avg_gap_distortion_pct'), '%')}`"
        )
        lines.append(
            f"- **Fixed-Signal Trade Audit**: `matched_trades={sm.get('total_matched_trades')}`, "
            f"`crossing_div={sm.get('total_trades_crossing_dividend')}`, "
            f"`phantom_stop_outs={sm.get('total_phantom_stop_outs')}`, "
            f"`avg_return_delta={_fmt_val(sm.get('avg_return_delta_pct'), '%')}`"
        )
    lines.append("")
    return "\n".join(lines)
