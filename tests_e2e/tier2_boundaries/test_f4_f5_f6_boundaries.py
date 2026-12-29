"""Tier 2 E2E Boundary Tests: F4 (Dataset & Ex-Div), F5 (Walk-Forward Calibration), F6 (Candidate Discovery & Reports).

15 opaque-box boundary-value and negative/error-handling tests (F4=5, F5=5, F6=5)
covering repo-DB path/symlink safety refusal, -10.20% ex-dividend gap vs 35%
discontinuity threshold, missing/malformed kline_adjusted_research graceful handling,
CLI numeric bound rejection, unknown family rejection, single-year insufficient folds,
cross-year unexited trade exclusion, pure-noise high-FDR rejection, plateau stability
gating, +0.20% stress & benchmark alpha & multi-year consistency blockers, strict JSON
finiteness, and zero-signal/empty-DB graceful degradation.
"""
from __future__ import annotations

import math
import re
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    VALID_PROMOTION_DECISIONS,
    assert_all_finite,
    assert_calibration_report_schema,
    assert_regression_report_schema,
    assert_sqlite_unchanged,
    extract_metric,
    has_positive_exdiv_impact,
    import_contract_module,
    load_strict_json,
    require_contract_attr,
    require_repo_file,
    run_python_cli,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import (
    create_empty_schema_db,
    create_market_fixture_db,
    create_noise_market_db,
    finalize_sqlite_file,
    initialize_three_layer_schema,
)


def _extract_plateau_score(val: Any) -> tuple[float | None, bool | None]:
    """Parse plateau_stability across scalar float or dict representations without false rejections."""
    if val is None or isinstance(val, bool):
        return None, (bool(val) if isinstance(val, bool) else None)
    if isinstance(val, (int, float, np.integer, np.floating)):
        f = float(val)
        return (f if math.isfinite(f) else None), None
    if isinstance(val, dict):
        score: float | None = None
        for k in ("score", "stability", "stability_score", "ratio", "neighbor_pass_rate", "pass_rate"):
            raw = val.get(k)
            if isinstance(raw, (int, float, np.integer, np.floating)) and not isinstance(raw, bool):
                f = float(raw)
                if math.isfinite(f):
                    score = f
                    break
        passed: bool | None = None
        for k in ("passed", "pass", "ok", "stable", "is_stable"):
            raw = val.get(k)
            if isinstance(raw, bool):
                passed = raw
                break
        return score, passed
    return None, None


def _write_ohlcv_db(
    db_path: Path,
    stock_series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    *,
    include_adjusted: bool = False,
) -> Path:
    """Persist synthetic OHLCV series into a clean 3-layer SQLite DB."""
    initialize_three_layer_schema(db_path, include_adjusted=include_adjusted)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, '2015-01-01', 'twse', '2025-12-31')",
            [(sid, f"合成{sid}", "電子零組件業") for sid in sorted(stock_series)],
        )
        conn.executemany(
            "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES (?, ?, '電子零組件業', '合成族群', '[\"合成族群\"]', '2025-12-31 00:00:00')",
            [(sid, f"合成{sid}") for sid in sorted(stock_series)],
        )
        batch: list[tuple[Any, ...]] = []
        for sid, (dates_list, opens, highs, lows, closes, vols) in stock_series.items():
            s = pd.Series(closes, dtype=np.float64)
            ma20 = s.rolling(20, min_periods=20).mean().to_numpy(dtype=np.float64)
            slope = ((pd.Series(ma20) / pd.Series(ma20).shift(1)) - 1.0).to_numpy(dtype=np.float64) * 100.0
            for i, d_str in enumerate(dates_list):
                batch.append(
                    (
                        sid,
                        d_str,
                        round(float(opens[i]), 4),
                        round(float(highs[i]), 4),
                        round(float(lows[i]), 4),
                        round(float(closes[i]), 4),
                        int(vols[i]),
                        float(ma20[i]) if np.isfinite(ma20[i]) else None,
                        float(slope[i]) if np.isfinite(slope[i]) else None,
                    )
                )
        conn.executemany(
            "INSERT INTO kline_technical "
            "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
        conn.commit()
    finally:
        conn.close()
    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


def _build_cross_year_boundary_db(tmp_dir: str | Path) -> Path:
    """2.5y DB with exact 25 annual_high_proximity exits <= 2024-12-20 + 10 late-Dec exits in Jan 2025.

    All 35 stocks establish an early Feb 2024 52-week high so Jun-Oct 2024 stays < 94% of
    annual_high252 (and non-trigger 2024 bars also keep volume=450 < 500 while maintaining
    traded_value >= 45M >= 20M). Cohort A (k < 25) triggers once on 2024-11-01 and exits by
    2024-11-29 (<= 2024-12-20); Cohort B (25 <= k < 35) triggers once on 2024-12-23 and drifts
    mildly upward across year-end so all 10 exits land in Jan 2025 (>= 2025-01-01).
    """
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2023-07-03", "2025-12-31")]
    n = len(bdates)
    idx_peak = next(i for i, d in enumerate(bdates) if d >= "2024-02-01")
    idx_nov = next(i for i, d in enumerate(bdates) if d >= "2024-11-01")
    idx_dec = next(i for i, d in enumerate(bdates) if d >= "2024-12-23")
    idx_2025 = next(i for i, d in enumerate(bdates) if d >= "2025-02-03")
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for k in range(35):
        sid = f"{5101 + k:04d}"
        closes = np.empty(n, dtype=np.float64)
        opens = np.empty(n, dtype=np.float64)
        highs = np.empty(n, dtype=np.float64)
        lows = np.empty(n, dtype=np.float64)
        vols = np.full(n, 450, dtype=np.int64)
        base = 100.0 + (k % 5) * 2.0
        peak_px = base * 1.48
        for i in range(n):
            if i <= idx_peak - 20:
                frac = i / max(1, idx_peak - 20)
                c = base * (0.95 + 0.10 * frac)
            elif i <= idx_peak:
                frac = (i - (idx_peak - 20)) / 20.0
                c = base * 1.05 + (peak_px - base * 1.05) * frac
            elif i <= idx_peak + 25:
                frac = (i - idx_peak) / 25.0
                c = peak_px - (peak_px - base * 1.02) * frac
            elif i < idx_nov - 12:
                frac = (i - (idx_peak + 25)) / max(1, (idx_nov - 12) - (idx_peak + 25))
                c = base * (1.02 + 0.26 * frac)
            elif k < 25:
                if i < idx_nov:
                    frac = (i - (idx_nov - 12)) / 12.0
                    c = base * (1.28 + 0.10 * frac)
                elif i == idx_nov:
                    c = peak_px * 1.01
                    vols[i] = 1500
                elif i <= idx_nov + 16:
                    c = peak_px * (1.012 * (1.005 ** (i - idx_nov)))
                elif i <= idx_nov + 20:
                    peak2 = peak_px * (1.012 * (1.005 ** 16))
                    c = peak2 * (0.982 ** (i - (idx_nov + 16)))
                elif i < idx_2025:
                    c = peak_px * 1.00
                else:
                    c = peak_px * (1.12 + 0.0015 * (i - idx_2025))
                    vols[i] = 1500
            else:
                if i < idx_dec - 10:
                    frac = (i - (idx_nov - 12)) / max(1, (idx_dec - 10) - (idx_nov - 12))
                    c = base * (1.28 + 0.05 * frac)
                elif i < idx_dec:
                    frac = (i - (idx_dec - 10)) / 10.0
                    c = base * (1.33 + 0.05 * frac)
                elif i == idx_dec:
                    c = peak_px * 1.01
                    vols[i] = 1500
                elif i < idx_2025:
                    # Gentle upward drift across year-end so no stop-loss closes early before 2025-01-01
                    c = peak_px * (1.011 * (1.0015 ** (i - idx_dec)))
                else:
                    c = peak_px * (1.08 + 0.0015 * (i - idx_2025))
                    vols[i] = 1500
            closes[i] = c
            opens[i] = closes[i - 1] * 1.001 if i > 0 and i in (idx_nov + 1, idx_dec + 1) else c * 0.999
            highs[i] = max(opens[i], closes[i]) * 1.002
            lows[i] = min(opens[i], closes[i]) * 0.998
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "cross_year_boundary.db", series)


def _build_brittle_spike_db(tmp_dir: str | Path) -> Path:
    """10 liquid stocks x 5.5y (2021-2026) with repeating breakout/pullback episodes peaking briefly at bar 5 then reversing.

    Maintains a healthy liquid price band (~82..177, volume >= 1500 except mild pullback volume=1100)
    so multiple Strategy Lab families generate hundreds of multi-year trades whose forward return
    spikes briefly on a narrow horizon (+4.3% gross / +3.5% net at H=5) then reverses sharply (-5.2%
    to -9.1% gross at H=10..20).
    """
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2021-01-04", "2026-06-30")]
    n = len(bdates)
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for k in range(10):
        sid = f"{5201 + k:04d}"
        closes = np.empty(n, dtype=np.float64)
        vols = np.full(n, 1600, dtype=np.int64)
        px = 82.0 + k * 2.0
        phase = (k * 4) % 75
        for i in range(n):
            cyc = (i + phase) % 75
            if cyc < 35:
                px *= 1.0023
                vols[i] = 1600
            elif cyc < 41:
                px *= 0.9980
                vols[i] = 1100
            elif cyc < 50:
                px *= 1.0032
                vols[i] = 1600
            elif cyc == 50:
                px *= 1.022
                vols[i] = 3400
            elif cyc <= 55:
                px *= 1.0085
                vols[i] = 1700
            elif cyc <= 60:
                px *= 0.9810
                vols[i] = 1500
            elif cyc <= 70:
                px *= 0.9958
                vols[i] = 1500
            else:
                px *= 1.001
                vols[i] = 1500
            closes[i] = px
        opens = np.empty(n, dtype=np.float64)
        opens[0] = closes[0] * 0.999
        opens[1:] = closes[:-1] * 1.0002
        highs = np.maximum(opens, closes) * 1.003
        lows = np.minimum(opens, closes) * 0.997
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "brittle_spike.db", series)


def _build_marginal_cost_db(tmp_dir: str | Path) -> Path:
    """12 stocks x 5.5y with capped smooth +0.044%/bar drift (20d net ~+0.095%, stressed ~-0.105%)."""
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2021-01-04", "2026-06-30")]
    n = len(bdates)
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for k in range(12):
        sid = f"{5301 + k:04d}"
        # +0.044%/bar -> 20d gross = +0.884%, TW net ~ +0.099% (>0), +0.20% stress ~ -0.101% (<0)
        closes = (90.0 + k * 2.0) * (1.00044 ** np.arange(n, dtype=np.float64))
        opens = closes * 0.9998
        highs = closes * 1.0015
        lows = closes * 0.9985
        vols = np.where((np.arange(n) + k * 7) % 35 == 0, 2200, 1200).astype(np.int64)
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "marginal_cost.db", series)


def _build_strong_bull_negative_alpha_db(tmp_dir: str | Path) -> Path:
    """16 stocks x 5.5y: 12 strong benchmark leaders (+0.30%/bar) vs 4 slower signal stocks (+0.11%/bar)."""
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2021-01-04", "2026-06-30")]
    n = len(bdates)
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    # 12 liquid benchmark leaders with steady volume=1000 (low vol_ratio -> few breakout signals, high benchmark)
    for k in range(12):
        sid = f"{5401 + k:04d}"
        closes = (60.0 + k * 3.0) * (1.0030 ** np.arange(n, dtype=np.float64))
        opens = closes * 0.999
        highs = closes * 1.002
        lows = closes * 0.997
        vols = np.full(n, 1000, dtype=np.int64)
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    # 4 slower signal stocks (+0.11%/bar -> positive net & passes +0.20% stress, yet benchmark alpha ~ -4.8%)
    for k in range(4):
        sid = f"{5451 + k:04d}"
        closes = (100.0 + k * 5.0) * (1.0011 ** np.arange(n, dtype=np.float64))
        opens = closes * 0.999
        highs = closes * 1.002
        lows = closes * 0.997
        vols = np.where((np.arange(n) + k * 5) % 25 == 0, 2500, 1200).astype(np.int64)
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "strong_bull_neg_alpha.db", series)


def _build_one_hit_year_db(tmp_dir: str | Path) -> Path:
    """12 stocks x 5.5y (2020-07..2025): 2021 train +, 2022/2023/2024 bull-trap losses, 2025 boom (+0.55%/bar).

    Produces OOS tested years {2022: <0, 2023: <0, 2024: <0, 2025: >0} -> positive_years / years_tested
    == 1 / 4 == 0.25 < 0.50 for both breakout and annual_high_proximity.
    """
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2020-07-01", "2025-12-31")]
    n = len(bdates)
    yr_indices = {yr: [i for i, d in enumerate(bdates) if int(d[:4]) == yr] for yr in range(2020, 2026)}
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for k in range(12):
        sid = f"{5501 + k:04d}"
        closes = np.empty(n, dtype=np.float64)
        vols = np.full(n, 1200, dtype=np.int64)
        px = 100.0 + k * 2.0
        # 2020 warm-up (vol=400 < 500 -> 0 signals in 2020; primes 252-bar window for 2021)
        for i in yr_indices[2020]:
            px *= 1.0010
            closes[i] = px
            vols[i] = 400
        # 2021 train year: strong steady uptrend (+0.22%/bar) with periodic volume spikes
        for j, i in enumerate(yr_indices[2021]):
            px *= 1.0022
            closes[i] = px
            vols[i] = 2800 if (j >= 10 and (j % 22 == 0)) else 1200
        anchor_high = px
        # 2022, 2023, 2024: 3 repeatable bull-trap breakout episodes per year
        for yr in (2022, 2023, 2024):
            idxs = yr_indices[yr]
            m = len(idxs)
            for ep in range(3):
                start = ep * 82
                end = min(m, (ep + 1) * 82) if ep < 2 else m
                ep_len = end - start
                bo_off = min(60, ep_len - 22)
                pre_bo_target = anchor_high * 0.99
                start_px = px
                for off in range(ep_len):
                    i = idxs[start + off]
                    if off < bo_off:
                        frac = (off + 1) / float(bo_off)
                        px = start_px + (pre_bo_target - start_px) * frac
                        vols[i] = 1200
                    elif off == bo_off:
                        px = anchor_high * 1.014
                        anchor_high = px
                        vols[i] = 3000
                    elif off <= bo_off + 15:
                        px *= 0.985
                        vols[i] = 1200
                    else:
                        px *= 1.001
                        vols[i] = 1200
                    closes[i] = px
        # 2025 boom OOS year (+0.55%/bar)
        for j, i in enumerate(yr_indices[2025]):
            px *= 1.0055
            closes[i] = px
            vols[i] = 2800 if (j >= 15 and (j % 25 == 0)) else 1200
        opens = np.empty(n, dtype=np.float64)
        opens[0] = closes[0] * 0.999
        for i in range(1, n):
            opens[i] = closes[i - 1] * 0.9995 if closes[i] < closes[i - 1] else closes[i - 1] * 1.0005
        highs = np.maximum(opens, closes) * 1.003
        lows = np.minimum(opens, closes) * 0.997
        series[sid] = (bdates, opens, highs, lows, closes, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "one_hit_year.db", series)


def _build_sparse_zero_signal_db(tmp_dir: str | Path) -> Path:
    """4 stocks x 150 bars, flat constant price=50.0, volume=100 lots (<500 lots -> 0 signals)."""
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2025-01-02", periods=150)]
    n = len(bdates)
    series: dict[str, tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for k in range(4):
        sid = f"{5601 + k:04d}"
        flat = np.full(n, 50.0, dtype=np.float64)
        vols = np.full(n, 100, dtype=np.int64)
        series[sid] = (bdates, flat, flat, flat, flat, vols)
    return _write_ohlcv_db(Path(tmp_dir) / "sparse_zero_signal.db", series)


class TestF4DataAndAdjustedBoundaries(unittest.TestCase):
    """Tier 2 F4: Repo-DB refusal via relative/symlink paths, ex-div <35% gap, missing/malformed adjusted rows & CLI bounds."""

    def test_f4_b01_repo_db_refusal_via_relative_and_symlink_paths(self) -> None:
        require_repo_file(self, "scripts/fetch_research_dataset.py")
        repo_db = REPO_ROOT / "chip_strategy.db"
        before = snapshot_sqlite_hashes(repo_db)

        with tempfile.TemporaryDirectory() as td:
            symlink_target = Path(td) / "link_to_repo.db"
            symlink_target.symlink_to(repo_db.resolve())

            candidate_paths = (
                ("relative_dot", "./chip_strategy.db"),
                ("parent_traversal", f"../{REPO_ROOT.name}/chip_strategy.db"),
                ("symlink_path", str(symlink_target)),
            )
            for label, target_arg in candidate_paths:
                with self.subTest(path_style=label):
                    proc = run_python_cli(
                        "scripts/fetch_research_dataset.py",
                        ["--output-db", target_arg, "--max-stocks", "1"],
                        timeout=60,
                    )
                    self.assertNotEqual(
                        proc.returncode,
                        0,
                        f"fetch_research_dataset.py MUST refuse repo DB via {label} ({target_arg}) without --allow-repo-db",
                    )
                    combined = (proc.stdout + "\n" + proc.stderr).lower()
                    self.assertTrue(
                        any(tok in combined for tok in ("allow-repo-db", "chip_strategy.db", "refus", "repo")),
                        f"Expected safety refusal diagnostic for {label}; got:\n{combined}",
                    )
            assert_sqlite_unchanged(self, before, repo_db, context="fetch_research_dataset symlink/relative refusal")

    def test_f4_b02_ex_dividend_minus_10_2pct_below_35pct_discontinuity_threshold(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")

        build_feats = require_contract_attr(self, sl_mod, "build_kline_features")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True)
            before = snapshot_sqlite_hashes(fx.db_path)
            ex_div_dates_2603 = fx.special_dates["ex_div_dates"]["2603"]
            self.assertGreater(len(ex_div_dates_2603), 0)

            conn = sqlite3.connect(str(fx.db_path))
            try:
                raw_2603 = pd.read_sql_query(
                    "SELECT stock_id, date, open, high, low, close, volume "
                    "FROM kline_technical WHERE stock_id = '2603' ORDER BY date",
                    conn,
                )
            finally:
                conn.close()

            feats, _ = build_feats(raw_2603)
            feats["date_str"] = pd.to_datetime(feats["date"]).dt.strftime("%Y-%m-%d")
            for ex_d in ex_div_dates_2603:
                row_df = feats[feats["date_str"] == ex_d]
                self.assertEqual(len(row_df), 1, f"Missing ex-dividend bar {ex_d} for 2603")
                row = row_df.iloc[0]
                self.assertFalse(
                    bool(row["research_discontinuity"]),
                    f"2603 -10.20% ex-div drop on {ex_d} must NOT falsely trigger 35% discontinuity quarantine",
                )
                raw_ret = float(row["research_raw_return_pct"])
                self.assertTrue(-11.5 <= raw_ret <= -9.0, f"Unexpected 2603 ex-div drop on {ex_d}: {raw_ret}")

            rep_reg = run_reg(
                fx.db_path,
                strategies=[
                    "strategy_lab:annual_high_proximity",
                    "strategy_lab:breakout",
                    "strategy_lab:ma20_pullback",
                ],
                include_adjusted=True,
            )
            assert_regression_report_schema(
                self,
                rep_reg,
                expected_strategies=(
                    "strategy_lab:annual_high_proximity",
                    "strategy_lab:breakout",
                    "strategy_lab:ma20_pullback",
                ),
            )
            reg_adj = next(
                (
                    rep_reg[k]
                    for k in ("ex_dividend_sensitivity", "adjusted_comparison", "adjusted_audit")
                    if rep_reg.get(k) is not None
                ),
                None,
            )
            self.assertIsInstance(reg_adj, dict)
            self.assertTrue(
                has_positive_exdiv_impact(reg_adj),
                f"Regression adjusted comparison must quantify positive dividend uplift on 2603/2609 cohort; got {reg_adj!r}",
            )

            opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
            run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
            rep_cal = run_cal(
                fx.db_path,
                families=["annual_high_proximity", "ma20_pullback"],
                include_screeners=False,
                include_candidates=False,
                include_adjusted=True,
            )
            assert_calibration_report_schema(self, rep_cal)
            ex_div = rep_cal["ex_dividend_sensitivity"]
            self.assertIsInstance(ex_div, dict)
            self.assertGreater(len(ex_div), 0)
            assert_all_finite(self, ex_div, path="$.ex_dividend_sensitivity")
            self.assertTrue(
                has_positive_exdiv_impact(ex_div),
                f"Calibration ex_dividend_sensitivity must quantify positive dividend uplift or stop-out impact; got {ex_div!r}",
            )

            assert_sqlite_unchanged(self, before, fx.db_path, context="f4_b02 ex-div audit")

    def test_f4_b03_missing_adjusted_table_graceful_degradation(self) -> None:
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=False, filename="no_adj_table.db")
            conn = sqlite3.connect(str(fx.db_path))
            try:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='kline_adjusted_research'"
                ).fetchone()
                self.assertIsNone(tbl, "Fixture must omit kline_adjusted_research table")
            finally:
                conn.close()

            before = snapshot_sqlite_hashes(fx.db_path)

            rep_reg = run_reg(
                fx.db_path,
                strategies=["strategy_lab:annual_high_proximity"],
                include_adjusted=True,
            )
            assert_regression_report_schema(
                self, rep_reg, expected_strategies=("strategy_lab:annual_high_proximity",)
            )

            opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
            run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
            rep_cal = run_cal(
                fx.db_path,
                families=["annual_high_proximity"],
                include_screeners=False,
                include_candidates=False,
                include_adjusted=True,
            )
            assert_calibration_report_schema(self, rep_cal)

            ex_div = rep_cal["ex_dividend_sensitivity"]
            if isinstance(ex_div, dict) and len(ex_div) > 0:
                avail = ex_div.get("available")
                status = str(ex_div.get("status") or "").lower()
                zero_count = any(
                    isinstance(ex_div.get(k), (int, np.integer))
                    and not isinstance(ex_div.get(k), (bool, np.bool_))
                    and int(ex_div.get(k)) == 0
                    for k in ("event_count", "dividend_events", "matched_rows")
                )
                self.assertTrue(
                    avail is False
                    or status in {"unavailable", "skipped", "not_available", "missing_table"}
                    or zero_count,
                    f"Missing adjusted table must disclose unavailable/0 events, not fabricate data: {ex_div!r}",
                )
            else:
                self.assertIn(ex_div, (None, {}))

            assert_sqlite_unchanged(self, before, fx.db_path, context="missing adjusted table")

    def test_f4_b04_malformed_split_ratio_or_null_adj_close_sanitized(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        require_repo_file(self, "scripts/run_strategy_calibration.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True, filename="malformed_adj.db")
            conn = sqlite3.connect(str(fx.db_path))
            try:
                sample_dates = [
                    r[0]
                    for r in conn.execute(
                        "SELECT date FROM kline_adjusted_research WHERE stock_id = '8358' ORDER BY date DESC LIMIT 7"
                    ).fetchall()
                ]
                self.assertEqual(len(sample_dates), 7)
                corrupt_rows = [
                    ("8358", sample_dates[0], 100.0, 0.0, 0.0),    # split_ratio == 0.0 (div-by-zero trap)
                    ("8358", sample_dates[1], 100.0, 0.0, -1.0),   # negative split_ratio
                    ("8358", sample_dates[2], None, 0.0, 1.0),     # NULL adj_close
                    ("8358", sample_dates[3], 0.0, 0.0, 1.0),      # zero adj_close
                    ("8358", sample_dates[4], -5.0, 0.0, 1.0),     # negative adj_close
                    ("8358", sample_dates[5], 100.0, None, 1.0),   # NULL dividend
                    ("8358", sample_dates[6], 100.0, -2.0, 1.0),   # negative dividend
                ]
                conn.executemany(
                    "INSERT OR REPLACE INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) "
                    "VALUES (?, ?, ?, ?, ?)",
                    corrupt_rows,
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(fx.db_path, leave_active_wal=False)
            before = snapshot_sqlite_hashes(fx.db_path)

            out_reg = Path(td) / "out_reg"
            proc_reg = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_reg),
                    "--strategies",
                    "strategy_lab:annual_high_proximity",
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc_reg.returncode, 0, f"Regression CLI failed on malformed adjusted rows:\n{proc_reg.stderr}")
            reg_rep = load_strict_json(out_reg / "regression_report.json")
            assert_all_finite(self, reg_rep)

            out_cal = Path(td) / "out_cal"
            proc_cal = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_cal),
                    "--families",
                    "annual_high_proximity",
                    "--skip-screeners",
                    "--skip-candidates",
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc_cal.returncode, 0, f"Calibration CLI failed on malformed adjusted rows:\n{proc_cal.stderr}")
            cal_rep = load_strict_json(out_cal / "calibration_report.json")
            assert_all_finite(self, cal_rep)

            assert_sqlite_unchanged(self, before, fx.db_path, context="malformed adjusted rows CLI")

    def test_f4_b05_fetch_cli_rejects_invalid_numeric_bounds(self) -> None:
        require_repo_file(self, "scripts/fetch_research_dataset.py")

        with tempfile.TemporaryDirectory() as td:
            cases = (
                ("max_stocks_zero", Path(td) / "b1.db", ["--max-stocks", "0"]),
                ("max_stocks_neg", Path(td) / "b2.db", ["--max-stocks", "-5"]),
                ("years_zero", Path(td) / "b3.db", ["--years", "0"]),
                ("inst_days_neg", Path(td) / "b4.db", ["--inst-days", "-1"]),
            )
            for label, db_path, extra_args in cases:
                with self.subTest(case=label):
                    proc = run_python_cli(
                        "scripts/fetch_research_dataset.py",
                        ["--output-db", str(db_path), *extra_args],
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0, f"{label} must exit nonzero")
                    self.assertTrue((proc.stdout + proc.stderr).strip(), f"{label} must print error diagnostic")
                    self.assertFalse(db_path.exists(), f"{label} must NOT create output DB file on invalid args")


class TestF5CalibrationBoundaries(unittest.TestCase):
    """Tier 2 F5: Unknown family, single-year folds, cross-year exit exclusion, pure noise & plateau stability."""

    def test_f5_b01_unknown_family_argument_rejected(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
        require_repo_file(self, "scripts/run_strategy_calibration.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)

            with self.assertRaises(ValueError):
                run_cal(fx.db_path, families=["unknown_fam_xyz"], include_screeners=False, include_candidates=False)
            with self.assertRaises(ValueError):
                run_cal(
                    fx.db_path,
                    families=["annual_high_proximity", "unknown_fam_xyz"],
                    include_screeners=False,
                    include_candidates=False,
                )

            out_dir = Path(td) / "out_unknown_fam"
            proc = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--families",
                    "unknown_fam_xyz",
                    "--skip-screeners",
                    "--skip-candidates",
                ],
            )
            self.assertNotEqual(proc.returncode, 0, "Calibration CLI must reject unknown family name")
            self.assertFalse((out_dir / "calibration_report.json").exists())
            assert_sqlite_unchanged(self, before, fx.db_path, context="unknown family rejection")

    def test_f5_b02_single_year_insufficient_history_never_promotes(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(
                td,
                start_date="2025-01-02",
                end_date="2025-12-31",
                filename="single_year.db",
            )
            before = snapshot_sqlite_hashes(fx.db_path)

            report = run_cal(fx.db_path, include_screeners=True, include_candidates=True)
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, fx.db_path, context="single-year calibration")

            for row in report["before_after"]:
                self.assertNotEqual(
                    row["promotion_decision"],
                    "promote",
                    f"Single-year DB (0 OOS folds) must NEVER promote {row['strategy_id']}",
                )
                self.assertGreater(len(row["reason_codes"]), 0, f"Expected reason_codes for {row['strategy_id']}")

            for cand in report["candidate_strategies"]:
                self.assertNotEqual(
                    cand["promotion_decision"],
                    "promote",
                    f"Single-year DB must NEVER promote candidate {cand}",
                )
                if "reason_codes" in cand:
                    self.assertGreater(len(cand["reason_codes"]), 0)

            sc = report["screener_calibration"]
            sc_items = list(sc.values()) if isinstance(sc, dict) else (list(sc) if isinstance(sc, list) else [])
            for item in sc_items:
                if isinstance(item, dict):
                    self.assertNotEqual(item.get("promotion_decision"), "promote")

    def test_f5_b03_cross_year_unexited_trade_excluded_from_training_fold(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        wf_family = require_contract_attr(self, sl_mod, "walk_forward_family")

        # Part A: Exact exit_date < 2025-01-01 boundary via public strategy_lab.walk_forward_family
        rows: list[dict[str, Any]] = []
        base_start = date(2024, 1, 10)
        for i in range(30):
            sig_d = base_start + timedelta(days=i * 8)
            rows.append(
                {
                    "strategy_id": "breakout_base",
                    "family": "breakout",
                    "stock_id": f"{6101 + (i % 10):04d}",
                    "signal_date": pd.Timestamp(sig_d),
                    "entry_date": pd.Timestamp(sig_d + timedelta(days=1)),
                    "exit_date": pd.Timestamp(sig_d + timedelta(days=6)),
                    "return_pct": 1.0,
                    "holding_bars": 5,
                    "mfe_pct": 2.0,
                    "mae_pct": -0.5,
                    "exit_reason": "time_stop",
                    "regime": "bull|normal_vol",
                    "year": 2024,
                }
            )
        # breakout_no_chase: 29 trades exiting <= 2024-12-31 (+5%) + 1 exiting EXACTLY 2025-01-01 (+50%)
        # + 4 exiting 2025-01-06 (+50%) -> strictly < 30 observable exits before 2025-01-01!
        for i in range(29):
            sig_d = base_start + timedelta(days=i * 8)
            rows.append(
                {
                    "strategy_id": "breakout_no_chase",
                    "family": "breakout",
                    "stock_id": f"{6201 + (i % 10):04d}",
                    "signal_date": pd.Timestamp(sig_d),
                    "entry_date": pd.Timestamp(sig_d + timedelta(days=1)),
                    "exit_date": pd.Timestamp(sig_d + timedelta(days=6)),
                    "return_pct": 5.0,
                    "holding_bars": 5,
                    "mfe_pct": 6.0,
                    "mae_pct": -0.2,
                    "exit_reason": "take_profit",
                    "regime": "bull|normal_vol",
                    "year": 2024,
                }
            )
        for idx_x, ex_str in enumerate(["2025-01-01", "2025-01-06", "2025-01-06", "2025-01-06", "2025-01-06"]):
            rows.append(
                {
                    "strategy_id": "breakout_no_chase",
                    "family": "breakout",
                    "stock_id": f"{6250 + idx_x:04d}",
                    "signal_date": pd.Timestamp("2024-12-26"),
                    "entry_date": pd.Timestamp("2024-12-27"),
                    "exit_date": pd.Timestamp(ex_str),
                    "return_pct": 50.0,
                    "holding_bars": 5,
                    "mfe_pct": 50.0,
                    "mae_pct": 0.0,
                    "exit_reason": "take_profit",
                    "regime": "bull|normal_vol",
                    "year": 2024,
                }
            )
        # 2025 test year trades (30 each)
        for vid in ("breakout_base", "breakout_no_chase"):
            for i in range(30):
                sig_d = date(2025, 2, 3) + timedelta(days=i * 8)
                rows.append(
                    {
                        "strategy_id": vid,
                        "family": "breakout",
                        "stock_id": f"{6301 + (i % 10):04d}",
                        "signal_date": pd.Timestamp(sig_d),
                        "entry_date": pd.Timestamp(sig_d + timedelta(days=1)),
                        "exit_date": pd.Timestamp(sig_d + timedelta(days=6)),
                        "return_pct": 1.2,
                        "holding_bars": 5,
                        "mfe_pct": 2.0,
                        "mae_pct": -0.3,
                        "exit_reason": "time_stop",
                        "regime": "bull|normal_vol",
                        "year": 2025,
                    }
                )

        wf = wf_family(pd.DataFrame(rows), "breakout")
        fold_2025 = next((f for f in wf["selections"] if f["test_year"] == 2025), None)
        self.assertIsNotNone(fold_2025)
        self.assertEqual(
            fold_2025["selected_strategy_id"],
            "breakout_base",
            "Cross-year trades exiting on/after 2025-01-01 leaked into 2025 training fold!",
        )
        self.assertEqual(int(fold_2025["training"]["sample_count"]), 30)

        # Part B: Opaque-box strategy_optimizer on cross-year boundary DB
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
        with tempfile.TemporaryDirectory() as td:
            db_path = _build_cross_year_boundary_db(td)
            before = snapshot_sqlite_hashes(db_path)
            report = run_cal(
                db_path,
                families=["annual_high_proximity"],
                include_screeners=False,
                include_candidates=False,
            )
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, db_path, context="cross-year boundary calibration")
            for row in report["before_after"]:
                self.assertNotEqual(row["promotion_decision"], "promote")
                folds = row.get("folds") or (row.get("calibrated") if isinstance(row.get("calibrated"), dict) else {}).get("folds")
                if isinstance(folds, list):
                    for fld in folds:
                        if isinstance(fld, dict) and fld.get("test_year") == 2025:
                            tr = fld.get("training") or {}
                            if isinstance(tr, dict) and tr.get("sample_count") is not None:
                                self.assertLess(int(tr["sample_count"]), 30)

    def test_f5_b04_pure_noise_market_high_fdr_blocks_promotion(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            noise_db = create_noise_market_db(td, seed=99999)
            before = snapshot_sqlite_hashes(noise_db)

            report = run_cal(noise_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, noise_db, context="pure noise calibration")

            fdr_alpha = float(report["multiple_testing"]["fdr_alpha"])
            all_items = list(report["before_after"]) + list(report["candidate_strategies"])
            self.assertGreater(len(all_items), 0)
            for item in all_items:
                self.assertNotEqual(
                    item["promotion_decision"],
                    "promote",
                    f"Pure Gaussian noise market MUST NEVER promote any strategy/candidate: {item}",
                )
                net = extract_metric(item, "avg_net_return_pct", "avg_return_pct")
                q_val = item.get("fdr_q_value")
                if net is not None and float(net) > 0.0 and q_val is not None:
                    self.assertGreater(
                        float(q_val),
                        fdr_alpha,
                        f"Pure noise positive fluke should have fdr_q_value > fdr_alpha ({fdr_alpha}): {item}",
                    )

    def test_f5_b05_brittle_spike_low_plateau_stability_rejected(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            brittle_db = _build_brittle_spike_db(td)
            std_fx = create_market_fixture_db(td)

            before_b = snapshot_sqlite_hashes(brittle_db)
            rep_b = run_cal(brittle_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, rep_b)
            assert_sqlite_unchanged(self, before_b, brittle_db, context="brittle spike calibration")
            self.assertGreater(len(rep_b["before_after"]), 0)

            rep_s = run_cal(
                std_fx.db_path,
                families=["annual_high_proximity", "breakout"],
                include_screeners=False,
                include_candidates=True,
            )
            assert_calibration_report_schema(self, rep_s)

            saw_non_null_plateau_by_label = {"brittle": False, "standard": False}
            for label, rep in (("brittle", rep_b), ("standard", rep_s)):
                for item in list(rep["before_after"]) + list(rep["candidate_strategies"]):
                    ps = item.get("plateau_stability")
                    score, passed = _extract_plateau_score(ps)
                    if ps is not None:
                        saw_non_null_plateau_by_label[label] = True
                    if score is not None:
                        self.assertTrue(
                            0.0 <= score <= 1.0,
                            f"[{label}] plateau_stability score out of [0,1]: {ps!r}",
                        )
                    if (score is not None and score < 0.50) or passed is False:
                        self.assertNotEqual(
                            item["promotion_decision"],
                            "promote",
                            f"[{label}] Low plateau_stability ({ps!r}) must block promotion: {item}",
                        )
                        if "reason_codes" in item:
                            self.assertGreater(len(item["reason_codes"]), 0)
                    if item["promotion_decision"] == "promote":
                        self.assertIsNotNone(ps, f"[{label}] Promoted item must have non-null plateau_stability")
                        if score is not None:
                            self.assertGreaterEqual(score, 0.50)
                        if passed is not None:
                            self.assertIs(passed, True)

            self.assertTrue(
                saw_non_null_plateau_by_label["brittle"],
                "Expected brittle_db itself to populate non-null plateau_stability for at least one strategy/candidate",
            )
            self.assertTrue(
                saw_non_null_plateau_by_label["standard"],
                "Expected standard fixture to populate non-null plateau_stability for at least one strategy/candidate",
            )


class TestF6CandidateAndReportBoundaries(unittest.TestCase):
    """Tier 2 F6: Cost stress, negative alpha, multi-year inconsistency, strict JSON finiteness & zero-signal degradation."""

    def test_f6_b01_cost_stress_failure_blocks_candidate_promotion(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            marginal_db = _build_marginal_cost_db(td)
            before = snapshot_sqlite_hashes(marginal_db)

            report = run_cal(marginal_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, marginal_db, context="marginal cost stress DB")
            self.assertGreater(len(report["before_after"]), 0)
            self.assertGreater(len(report["candidate_strategies"]), 0)

            avoid_ids = {
                "strategy_lab:distribution_warning",
                "distribution_warning",
                "high_risk",
                "next_day_pressure",
            }
            for item in list(report["before_after"]) + list(report["candidate_strategies"]):
                sid = str(item.get("strategy_id") or item.get("candidate_id") or item.get("id") or "")
                direction = str(extract_metric(item, "direction") or "").lower()
                is_avoid = direction == "avoid" or sid in avoid_ids
                if is_avoid:
                    continue
                self.assertNotEqual(
                    item["promotion_decision"],
                    "promote",
                    f"Marginal-cost market (+0.044%/bar fails +0.20% stress) must NOT promote long {sid}: {item}",
                )
                stress_pass = extract_metric(item, "stress_pass", "cost_stress_pass")
                stress_ret = extract_metric(item, "stress_avg_net_return_pct")
                if stress_pass is False or (stress_ret is not None and float(stress_ret) <= 0.0):
                    self.assertNotEqual(item["promotion_decision"], "promote")

    def test_f6_b02_negative_benchmark_alpha_blocks_candidate_promotion(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            bull_db = _build_strong_bull_negative_alpha_db(td)
            before = snapshot_sqlite_hashes(bull_db)

            report = run_cal(bull_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, bull_db, context="negative benchmark alpha DB")

            all_items = list(report["before_after"]) + list(report["candidate_strategies"])
            self.assertGreater(len(all_items), 0)
            saw_non_positive_alpha = False
            for item in all_items:
                excess = extract_metric(item, "excess_return_pct", "benchmark_alpha_pct", "alpha_pct")
                if excess is not None:
                    ex_f = float(excess)
                    self.assertTrue(math.isfinite(ex_f))
                    if ex_f <= 0.0:
                        saw_non_positive_alpha = True
                        self.assertNotEqual(
                            item["promotion_decision"],
                            "promote",
                            f"Non-positive benchmark alpha ({ex_f}) must block promotion: {item}",
                        )
                if item["promotion_decision"] == "promote":
                    self.assertIsNotNone(excess, f"Promoted item missing benchmark alpha: {item}")
                    self.assertGreater(float(excess), 0.0)

            self.assertTrue(
                saw_non_positive_alpha,
                "Strong-bull lagging-signal fixture should yield at least one strategy/candidate with alpha <= 0",
            )

    def test_f6_b03_inconsistent_multi_year_returns_block_promotion(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            one_hit_db = _build_one_hit_year_db(td)
            before = snapshot_sqlite_hashes(one_hit_db)

            report = run_cal(one_hit_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, report)
            assert_sqlite_unchanged(self, before, one_hit_db, context="one-hit-year DB")

            all_items = list(report["before_after"]) + list(report["candidate_strategies"])
            self.assertGreater(len(all_items), 0)
            saw_inconsistent = False
            for item in all_items:
                pos_y = extract_metric(item, "positive_years")
                tot_y = extract_metric(item, "years_tested")
                if pos_y is not None and tot_y is not None and int(tot_y) >= 2:
                    ratio = int(pos_y) / int(tot_y)
                    if ratio < 0.5:
                        saw_inconsistent = True
                        self.assertNotEqual(
                            item["promotion_decision"],
                            "promote",
                            f"Inconsistent multi-year ratio ({pos_y}/{tot_y}) must block promotion: {item}",
                        )
                if item["promotion_decision"] == "promote":
                    self.assertIsNotNone(pos_y)
                    self.assertIsNotNone(tot_y)
                    self.assertGreaterEqual(int(tot_y), 2)
                    self.assertGreaterEqual(int(pos_y) / int(tot_y), 0.5)

            self.assertTrue(
                saw_inconsistent,
                "One-hit-year fixture (2022-2024 down, 2025 boom) should produce at least one entry with positive_years/years_tested < 0.5",
            )

    def test_f6_b04_strict_json_zero_nan_or_infinity_in_all_reports(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        require_repo_file(self, "scripts/run_strategy_calibration.py")
        summary_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")

        non_finite_re = re.compile(r":\s*-?(?:NaN|Infinity)\b")
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True, include_anomalies=True)
            before = snapshot_sqlite_hashes(fx.db_path)

            out_reg = Path(td) / "out_reg"
            proc_reg = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_reg),
                    "--strategies",
                    "strategy_lab:annual_high_proximity,rising_storm",
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc_reg.returncode, 0, f"Regression CLI failed:\n{proc_reg.stderr}")

            out_cal = Path(td) / "out_cal"
            proc_cal = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_cal),
                    "--families",
                    "annual_high_proximity",
                    "--skip-screeners",
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc_cal.returncode, 0, f"Calibration CLI failed:\n{proc_cal.stderr}")
            assert_sqlite_unchanged(self, before, fx.db_path, context="strict JSON CLI runs")

            for label, jpath in (
                ("regression_report.json", out_reg / "regression_report.json"),
                ("calibration_report.json", out_cal / "calibration_report.json"),
                ("strategy_regression_summary.json", summary_path),
            ):
                with self.subTest(artifact=label):
                    raw_text = jpath.read_text(encoding="utf-8")
                    self.assertIsNone(
                        non_finite_re.search(raw_text),
                        f"{label} contains non-standard NaN/Infinity JSON token",
                    )
                    parsed = load_strict_json(jpath)
                    assert_all_finite(self, parsed, path=f"${label}")

    def test_f6_b05_zero_signal_candidate_degrades_to_insufficient(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            # DB 1: Sparse flat low-volume DB (<500 lots -> 0 signals)
            sparse_db = _build_sparse_zero_signal_db(td)
            before_s = snapshot_sqlite_hashes(sparse_db)
            rep_s = run_cal(sparse_db, include_screeners=False, include_candidates=True)
            assert_calibration_report_schema(self, rep_s)
            assert_all_finite(self, rep_s)
            assert_sqlite_unchanged(self, before_s, sparse_db, context="sparse zero-signal DB")

            for item in list(rep_s["before_after"]) + list(rep_s["candidate_strategies"]):
                self.assertIn(item["promotion_decision"], VALID_PROMOTION_DECISIONS)
                self.assertNotEqual(item["promotion_decision"], "promote")
                n = int(extract_metric(item, "sample_count") or 0)
                self.assertLess(n, 30, f"Sparse flat DB should have <30 signals; got {n}")
                status = extract_metric(item, "status")
                if status is not None:
                    self.assertIn(str(status), {"insufficient", "unavailable"})

            # DB 2: Completely empty 0-row schema DB
            empty_db = create_empty_schema_db(td)
            before_e = snapshot_sqlite_hashes(empty_db)
            rep_e = run_cal(empty_db, include_screeners=True, include_candidates=True)
            self.assertIsInstance(rep_e, dict)
            self.assertEqual(rep_e.get("schema_version"), "strategy-calibration-v1")
            self.assertIs(rep_e.get("database_unchanged"), True)
            assert_all_finite(self, rep_e)
            assert_sqlite_unchanged(self, before_e, empty_db, context="empty 0-row DB calibration")
            mt = rep_e.get("multiple_testing") or {}
            raw_trials = mt.get("total_trials", 0)
            self.assertTrue(
                isinstance(raw_trials, (int, np.integer)) and not isinstance(raw_trials, bool),
                f"Empty DB total_trials must be int, got {raw_trials!r}",
            )
            self.assertGreaterEqual(int(raw_trials), 0)
            for item in list(rep_e.get("before_after") or []) + list(rep_e.get("candidate_strategies") or []):
                self.assertNotEqual(item.get("promotion_decision"), "promote")


if __name__ == "__main__":
    unittest.main()
