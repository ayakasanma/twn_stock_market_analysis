"""Offline unit & integration test suite for Milestone M2 (F4, F5, F6).

Tests:
  - Pure-NumPy anti-overfitting statistics (normal/Student-t/BH-FDR/Bonferroni/DSR/plateau/gate)
  - Bit-exact vectorized exit parity vs strategy_lab._managed_exit_arrays_core
  - Immutable _base variant mapping (including signed_volume_continuation -> signed_volume_base)
  - Trailing PIT leave-one-out industry_relative_strength invariance & NULL-industry fallback
  - Strict exit_date < Y-01-01 walk-forward anti-leakage for families & market_view
  - All 5 report surfaces, < 250d screener diagnostic_only guard, 0-signal candidate degradation
  - Pure random-walk noise rejection (zero promotions)
  - Ex-dividend sensitivity (missing/empty degradation + phantom stop-out & return distortion)
  - Strictly read-only tri-file SHA-256 invariance (journal & WAL modes)
  - Calibration CLI success & error exits
  - fetch_research_dataset.py symlink/relative --allow-repo-db refusal, CLI bounds & pure helpers
  - AST forbidden third-party import guard & 25-stock x 6.5y <= 30s performance test
"""
from __future__ import annotations

import ast
from datetime import date, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.services import strategy_lab
from backend.services import strategy_optimizer as so_mod
from backend.services.strategy_optimizer import (
    FAMILY_BASE_VARIANT_ID,
    STRATEGY_LAB_FAMILY_NAMES,
    augment_candidate_features,
    benjamini_hochberg_qvalues,
    bonferroni_t_threshold,
    build_kline_context,
    compute_industry_relative_strength,
    compute_plateau_stability,
    deflated_sharpe_probability,
    evaluate_promotion_gate,
    norm_cdf,
    norm_isf,
    norm_ppf,
    norm_sf,
    regularized_incomplete_beta,
    run_walk_forward_calibration,
    simulate_grid_trades,
    student_t_two_sided_pvalue,
)
from backend.services.strategy_regression import (
    SCREENER_STRATEGY_IDS,
    _snapshot_sqlite_hashes,
)


# ---------------------------------------------------------------------------
# Isolated synthetic SQLite fixture builder (100% offline, never touches repo DB)
# ---------------------------------------------------------------------------


def _init_minimal_schema(conn: sqlite3.Connection, *, include_adjusted: bool = False) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS stock_basic (
            stock_id VARCHAR(10) PRIMARY KEY,
            name VARCHAR(64),
            industry VARCHAR(64),
            list_date DATE,
            type VARCHAR(16),
            updated_at VARCHAR(24)
        );
        CREATE TABLE IF NOT EXISTS kline_technical (
            date DATE NOT NULL,
            stock_id VARCHAR(10) NOT NULL,
            open FLOAT, high FLOAT, low FLOAT, close FLOAT, volume BIGINT,
            kd_k FLOAT, kd_d FLOAT,
            boll_upper FLOAT, boll_mid FLOAT, boll_lower FLOAT,
            ma20 FLOAT, ma20_slope_pct FLOAT,
            PRIMARY KEY (date, stock_id)
        );
        CREATE TABLE IF NOT EXISTS institutional_daily (
            date DATE NOT NULL,
            stock_id VARCHAR(10) NOT NULL,
            name VARCHAR(32) NOT NULL,
            buy BIGINT, sell BIGINT,
            PRIMARY KEY (date, stock_id, name)
        );
        CREATE TABLE IF NOT EXISTS daily_chip (
            date DATE NOT NULL,
            stock_id VARCHAR(10) NOT NULL,
            securities_trader_id VARCHAR(16) NOT NULL,
            securities_trader VARCHAR(64),
            price FLOAT, buy BIGINT, sell BIGINT,
            PRIMARY KEY (date, stock_id, securities_trader_id)
        );
        CREATE TABLE IF NOT EXISTS custodian_shareholders (
            date DATE NOT NULL,
            stock_id VARCHAR(10) NOT NULL,
            holding_shares_level VARCHAR(32) NOT NULL,
            people INTEGER, percent FLOAT, unit INTEGER,
            PRIMARY KEY (date, stock_id, holding_shares_level)
        );
        CREATE TABLE IF NOT EXISTS monthly_revenue (
            date TEXT NOT NULL,
            stock_id TEXT NOT NULL,
            revenue REAL,
            revenue_year INTEGER,
            revenue_month INTEGER,
            yoy_pct REAL,
            updated_at TEXT,
            PRIMARY KEY (date, stock_id)
        );
        CREATE TABLE IF NOT EXISTS quarterly_eps (
            date TEXT NOT NULL,
            stock_id TEXT NOT NULL,
            eps_basic REAL,
            eps_diluted REAL,
            source TEXT,
            year INTEGER,
            quarter INTEGER,
            updated_at TEXT,
            PRIMARY KEY (date, stock_id)
        );
        CREATE TABLE IF NOT EXISTS monthly_pe (
            ym TEXT NOT NULL,
            stock_id TEXT NOT NULL,
            close_avg REAL,
            ttm_eps REAL,
            pe REAL,
            updated_at TEXT,
            PRIMARY KEY (ym, stock_id)
        );
        CREATE TABLE IF NOT EXISTS stock_capital_snapshot (
            date TEXT NOT NULL,
            stock_id TEXT NOT NULL,
            issued_common_shares REAL NOT NULL,
            diluted_shares REAL,
            source_name TEXT NOT NULL,
            source_url TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (date, stock_id)
        );
        CREATE TABLE IF NOT EXISTS stock_theme_cache (
            stock_id TEXT PRIMARY KEY,
            name TEXT,
            industry TEXT,
            precise_group TEXT,
            hot_tags TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS etf_basic (
            etf_id TEXT PRIMARY KEY,
            name TEXT, full_name TEXT, issuer TEXT, fund_type TEXT,
            is_active INTEGER DEFAULT 0, is_domestic INTEGER DEFAULT 1,
            listed_date TEXT, units_outstanding REAL, updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS etf_holdings (
            date TEXT NOT NULL,
            etf_id TEXT NOT NULL,
            stock_id TEXT NOT NULL,
            stock_name TEXT, weight_pct REAL, shares REAL, updated_at TEXT,
            PRIMARY KEY (date, etf_id, stock_id)
        );
        CREATE TABLE IF NOT EXISTS branch_point_nature (
            securities_trader_id TEXT PRIMARY KEY,
            securities_trader TEXT,
            nature TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS valuation_snapshot (
            stock_id TEXT PRIMARY KEY,
            as_of TEXT, forecast_eps REAL, tier TEXT, eps_grade TEXT, status TEXT, updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS company_profile_cache (
            stock_id TEXT PRIMARY KEY,
            summary TEXT, updated_at TEXT
        );
        """
    )
    if include_adjusted:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kline_adjusted_research (
                stock_id TEXT NOT NULL,
                date TEXT NOT NULL,
                adj_close REAL NOT NULL,
                dividend REAL,
                split_ratio REAL,
                PRIMARY KEY (stock_id, date)
            )
            """
        )
    conn.commit()


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _build_synthetic_db(
    db_path: Path,
    *,
    n_stocks: int = 12,
    n_days: int = 800,
    start_date: date = date(2021, 1, 4),
    seed: int = 42,
    drift: float = 0.0004,
    sigma: float = 0.018,
    include_multimodal: bool = False,
    include_adjusted: bool = False,
    wal_mode: bool = False,
) -> tuple[list[str], list[date]]:
    rng = np.random.default_rng(seed)
    days = _trading_days(start_date, n_days)
    day_isos = [d.isoformat() for d in days]
    sids = [f"{2001 + i:04d}" for i in range(n_stocks)]
    industries = ["半導體業", "電腦及週邊設備業", "光電業", "金融保險業"]

    conn = sqlite3.connect(str(db_path))
    _init_minimal_schema(conn, include_adjusted=include_adjusted)
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL")

    stock_rows = [
        (sid, f"測試股{sid}", industries[i % len(industries)], "2010-01-01", "twse", "2026-01-01")
        for i, sid in enumerate(sids)
    ]
    conn.executemany(
        "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        stock_rows,
    )

    kline_rows: list[tuple] = []
    adj_rows: list[tuple] = []
    # Shared market factor + idiosyncratic noise so cross-sectional structure exists
    mkt_shock = rng.normal(drift, sigma * 0.45, size=n_days)

    for i, sid in enumerate(sids):
        beta = 0.8 + 0.1 * (i % 5)
        rets = beta * mkt_shock + rng.normal(0.0, sigma * 0.85, size=n_days)
        rets = np.clip(rets, -0.09, 0.09)
        close = 50.0 + 10.0 * (i % 7)
        closes = np.empty(n_days, dtype=np.float64)
        opens = np.empty(n_days, dtype=np.float64)
        highs = np.empty(n_days, dtype=np.float64)
        lows = np.empty(n_days, dtype=np.float64)
        vols = np.empty(n_days, dtype=np.int64)
        for t in range(n_days):
            prev_c = close
            o = prev_c * (1.0 + float(rng.normal(0.0, 0.005)))
            c = max(5.0, prev_c * (1.0 + float(rets[t])))
            hi = max(o, c) * (1.0 + abs(float(rng.normal(0.0, 0.008))))
            lo = min(o, c) * (1.0 - abs(float(rng.normal(0.0, 0.008))))
            lo = max(1.0, lo)
            v = int(max(600, rng.integers(800, 6000)))
            opens[t] = round(o, 2)
            highs[t] = round(hi, 2)
            lows[t] = round(lo, 2)
            closes[t] = round(c, 2)
            vols[t] = v
            close = c

        # Indicators matching public_data_loader.py
        c_s = pd.Series(closes, dtype="float64")
        h_s = pd.Series(highs, dtype="float64")
        l_s = pd.Series(lows, dtype="float64")
        low9 = l_s.rolling(9).min()
        high9 = h_s.rolling(9).max()
        rsv = (c_s - low9) / (high9 - low9 + 1e-10) * 100.0
        kd_k = rsv.ewm(com=2, adjust=False).mean().to_numpy()
        kd_d = pd.Series(kd_k).ewm(com=2, adjust=False).mean().to_numpy()
        ma20 = c_s.rolling(20).mean()
        std20 = c_s.rolling(20).std()
        bu = (ma20 + 2.0 * std20).to_numpy()
        bm = ma20.to_numpy()
        bl = (ma20 - 2.0 * std20).to_numpy()
        sl = ((ma20 - ma20.shift(1)) / (ma20.shift(1) + 1e-10) * 100.0).to_numpy()

        for t in range(n_days):
            kline_rows.append(
                (
                    day_isos[t], sid,
                    float(opens[t]), float(highs[t]), float(lows[t]), float(closes[t]), int(vols[t]),
                    float(kd_k[t]) if math.isfinite(kd_k[t]) else None,
                    float(kd_d[t]) if math.isfinite(kd_d[t]) else None,
                    float(bu[t]) if math.isfinite(bu[t]) else None,
                    float(bm[t]) if math.isfinite(bm[t]) else None,
                    float(bl[t]) if math.isfinite(bl[t]) else None,
                    float(bm[t]) if math.isfinite(bm[t]) else None,
                    float(sl[t]) if math.isfinite(sl[t]) else None,
                )
            )
            if include_adjusted:
                adj_rows.append((sid, day_isos[t], float(closes[t]), 0.0, 1.0))

    conn.executemany(
        """
        INSERT INTO kline_technical
            (date, stock_id, open, high, low, close, volume, kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        kline_rows,
    )
    if include_adjusted and adj_rows:
        conn.executemany(
            "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
            adj_rows,
        )

    if include_multimodal:
        # Recent 40 trading days of institutional & daily_chip (< 250d realistic asymmetry!)
        recent_days = day_isos[-40:]
        inst_rows: list[tuple] = []
        chip_rows: list[tuple] = []
        for d_i in recent_days:
            for sid in sids:
                f_buy = int(rng.integers(500_000, 3_500_000))
                f_sell = int(rng.integers(300_000, 2_500_000))
                t_buy = int(rng.integers(200_000, 1_500_000))
                t_sell = int(rng.integers(100_000, 900_000))
                inst_rows.append((d_i, sid, "Foreign_Investor", f_buy, f_sell))
                inst_rows.append((d_i, sid, "Investment_Trust", t_buy, t_sell))
                inst_rows.append((d_i, sid, "Dealer_Self", 200_000, 150_000))
                inst_rows.append((d_i, sid, "Dealer_Hedging", 100_000, 100_000))
                chip_rows.append((d_i, sid, "9200", "凱基台北", None, int(rng.integers(200, 1200)), int(rng.integers(50, 400))))
                chip_rows.append((d_i, sid, "1440", "美林", None, int(rng.integers(150, 900)), int(rng.integers(50, 300))))
        conn.executemany(
            "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
            inst_rows,
        )
        conn.executemany(
            "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES (?, ?, ?, ?, ?, ?, ?)",
            chip_rows,
        )

        # 3 TDCC dates
        tdcc_days = [day_isos[-35], day_isos[-25], day_isos[-15]]
        cust_rows = []
        for idx_td, td in enumerate(tdcc_days):
            for sid in sids:
                cust_rows.append((td, sid, "17", 10000 - idx_td * 200, 100.0, 0))
        conn.executemany(
            "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, percent, unit) VALUES (?, ?, ?, ?, ?, ?)",
            cust_rows,
        )

        # Themes, quarterly EPS, monthly revenue, monthly PE, capital snapshot
        theme_rows = [
            (sid, f"測試股{sid}", industries[i % len(industries)], f"族群{i % 2}", '["AI"]', "2026-01-01")
            for i, sid in enumerate(sids)
        ]
        conn.executemany(
            "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            theme_rows,
        )
        eps_rows = []
        rev_rows = []
        pe_rows = []
        cap_rows = []
        y0 = days[0].year
        for sid in sids:
            cap_rows.append((day_isos[0], sid, 500_000_000.0, 500_000_000.0, "test", "http://test", "2026-01-01"))
            for yr in range(y0, days[-1].year + 1):
                for q, md in ((1, "03-31"), (2, "06-30"), (3, "09-30"), (4, "12-31")):
                    eps_rows.append((f"{yr}-{md}", sid, 2.5, 2.5, "test", yr, q, "2026-01-01"))
                for mo in range(1, 13):
                    rev_rows.append((f"{yr}-{mo:02d}-01", sid, 1_500_000.0, yr, mo, 18.5, "2026-01-01"))
                    pe_rows.append((f"{yr}-{mo:02d}", sid, 80.0, 10.0, 8.0 + (mo % 5), "2026-01-01"))
        conn.executemany(
            "INSERT OR IGNORE INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            eps_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rev_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            pe_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            cap_rows,
        )

        # ETF basic + holdings + ETF kline
        etf_ids = ["0050", "00878"]
        for eid in etf_ids:
            conn.execute(
                "INSERT INTO etf_basic (etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (eid, f"ETF{eid}", f"ETF{eid}", "Test", "Equity", 0, 1, "2026-01-01"),
            )
            for d_i in day_isos[-30:]:
                conn.execute(
                    "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (d_i, eid, 100.0, 101.0, 99.0, 100.5, 5000),
                )
            for d_h in (day_isos[-25], day_isos[-15]):
                for sid in sids[:4]:
                    conn.execute(
                        "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_h, eid, sid, f"測試股{sid}", 25.0, 1_000_000.0, "2026-01-01"),
                    )

    conn.commit()
    if not wal_mode:
        conn.close()
    else:
        # Leave WAL sidecar non-empty on purpose for WAL read-only test
        conn.execute("INSERT INTO company_profile_cache (stock_id, summary, updated_at) VALUES ('2001', 'wal_row', '2026-01-01')")
        conn.commit()
        conn.close()
    return sids, days


# ---------------------------------------------------------------------------
# 1. Pure-NumPy Statistics Math Tests
# ---------------------------------------------------------------------------


class TestPureNumpyStatisticsMath(unittest.TestCase):
    def test_norm_cdf_sf_ppf_isf_precision(self) -> None:
        self.assertAlmostEqual(norm_cdf(0.0), 0.5, places=15)
        self.assertAlmostEqual(norm_sf(0.0), 0.5, places=15)
        self.assertAlmostEqual(norm_ppf(0.5), 0.0, places=15)
        self.assertAlmostEqual(norm_ppf(0.975), 1.959963984540054, places=12)
        self.assertAlmostEqual(norm_isf(0.025), 1.959963984540054, places=12)
        for p in (1e-10, 1e-6, 1e-3, 0.02425, 0.25, 0.75, 1.0 - 1e-6):
            z = norm_ppf(p)
            self.assertAlmostEqual(norm_cdf(z), p, places=12)
            self.assertAlmostEqual(norm_isf(p), -z, places=14)
            if 1e-4 <= p <= 1.0 - 1e-4:
                self.assertAlmostEqual(norm_ppf(1.0 - p), -z, places=12)
        # Extreme upper tail via norm_isf avoids 1 - tiny cancellation
        z_hi = norm_isf(1e-10)
        self.assertGreater(z_hi, 6.3)
        self.assertAlmostEqual(norm_sf(z_hi), 1e-10, delta=1e-13)
        with self.assertRaises(ValueError):
            norm_cdf(float("nan"))
        with self.assertRaises(ValueError):
            norm_ppf(0.0)
        with self.assertRaises(ValueError):
            norm_ppf(1.0)
        with self.assertRaises(ValueError):
            norm_isf(0.0)

    def test_student_t_two_sided_p_known_values(self) -> None:
        # Known two-sided 5% critical values
        known = [
            (1, 12.706204736432095, 0.05),
            (2, 4.302652729911275, 0.05),
            (5, 2.5705818366147395, 0.05),
            (10, 2.2281388519649385, 0.05),
            (30, 2.0422724563012373, 0.05),
            (100, 1.9839715184496334, 0.05),
            (1000, 1.9623390808264074, 0.05),
            (100_000, 1.959963984540054, 0.05),
        ]
        for df, t_crit, expected_p in known:
            p = student_t_two_sided_pvalue(t_crit, df)
            self.assertIsNotNone(p)
            self.assertAlmostEqual(p, expected_p, places=9, msg=f"df={df}")
            # Symmetry
            self.assertAlmostEqual(student_t_two_sided_pvalue(-t_crit, df), p, places=12)
        self.assertEqual(student_t_two_sided_pvalue(0.0, 20), 1.0)
        self.assertLess(student_t_two_sided_pvalue(20.0, 50), 1e-20)
        self.assertIsNone(student_t_two_sided_pvalue(None, 20))
        self.assertIsNone(student_t_two_sided_pvalue(float("nan"), 20))
        self.assertIsNone(student_t_two_sided_pvalue(2.0, 0))

        # Direct regularized_incomplete_beta domain & finiteness validation
        for bad_args in (
            (1.0, 1.0, float("nan")),
            (1.0, 1.0, float("inf")),
            (float("nan"), 1.0, 0.5),
            (0.0, 1.0, 0.5),
            (-1.0, 1.0, 0.5),
            (1.0, 0.0, 0.5),
            (True, 1.0, 0.5),
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_args}"):
                regularized_incomplete_beta(*bad_args)

    def test_benjamini_hochberg_fdr_exact_and_total_trials(self) -> None:
        # Exact textbook example (M = 4)
        pvals = [0.001, 0.008, 0.039, 0.041]
        qs = benjamini_hochberg_qvalues(pvals)
        self.assertAlmostEqual(qs[0], 0.004, places=12)
        self.assertAlmostEqual(qs[1], 0.016, places=12)
        self.assertAlmostEqual(qs[2], 0.041, places=12)
        self.assertAlmostEqual(qs[3], 0.041, places=12)

        # Conservative total_trials scaling (M = 40 >> K = 4)
        qs_m40 = benjamini_hochberg_qvalues(pvals, total_trials=40)
        self.assertAlmostEqual(qs_m40[0], 0.040, places=12)
        self.assertAlmostEqual(qs_m40[1], 0.160, places=12)
        self.assertAlmostEqual(qs_m40[2], 0.410, places=12)
        self.assertAlmostEqual(qs_m40[3], 0.410, places=12)

        # Ties receive identical q-values & invalid p maps to 1.0
        tied = benjamini_hochberg_qvalues([0.02, 0.02, None, float("nan")], total_trials=4)
        self.assertEqual(tied[0], tied[1])
        self.assertAlmostEqual(tied[0], 0.04, places=12)
        self.assertEqual(tied[2], 1.0)
        self.assertEqual(tied[3], 1.0)

        # Positive-edge anti-piggyback rule: losing strategy (t=-5.0) reports tiny raw p
        # transparently, but maps to p_for_fdr=1.0 so it never earns low q or boosts rank of positive strategy
        from backend.services.strategy_optimizer import _positive_edge_p_for_fdr

        raw_neg, p_neg = _positive_edge_p_for_fdr(-5.0, 100)
        raw_pos, p_pos = _positive_edge_p_for_fdr(2.5, 100)
        self.assertIsNotNone(raw_neg)
        self.assertLess(raw_neg, 1e-5)
        self.assertEqual(p_neg, 1.0)
        self.assertEqual(p_pos, raw_pos)
        q_pair = benjamini_hochberg_qvalues([p_neg, p_pos], total_trials=10)
        self.assertEqual(q_pair[0], 1.0)
        self.assertAlmostEqual(q_pair[1], min(1.0, 10.0 * raw_pos), places=12)

    def test_bonferroni_t_threshold_scaling(self) -> None:
        t1 = bonferroni_t_threshold(1, alpha=0.05)
        t10 = bonferroni_t_threshold(10, alpha=0.05)
        t100 = bonferroni_t_threshold(100, alpha=0.05)
        self.assertAlmostEqual(t1, 1.9600, places=3)
        self.assertAlmostEqual(t10, 2.8070, places=3)
        self.assertAlmostEqual(t100, 3.4808, places=3)
        self.assertLess(t1, t10)
        self.assertLess(t10, t100)

    def test_deflated_sharpe_ratio_formula_and_edges(self) -> None:
        rng = np.random.default_rng(123)
        # Strong positive drift series
        s = rng.normal(0.15, 0.5, size=500)
        dsr_1 = deflated_sharpe_probability(s, total_trials=1)
        dsr_100 = deflated_sharpe_probability(s, total_trials=100)
        self.assertGreater(dsr_1, 0.99)
        self.assertGreater(dsr_1, dsr_100)

        # Exact closed-form verification on M=1 (reduces to PSR vs SR_0=0)
        mean = float(s.mean())
        std1 = float(np.std(s, ddof=1))
        std0 = float(np.std(s, ddof=0))
        sr = mean / std1
        z = (s - mean) / std0
        g3 = float(np.mean(z ** 3))
        g4 = float(np.mean(z ** 4)) - 3.0
        expected_psr = norm_cdf(sr / math.sqrt((1.0 - g3 * sr + ((g4 + 2.0) / 4.0) * sr * sr) / (len(s) - 1)))
        self.assertAlmostEqual(dsr_1, expected_psr, places=12)

        # Negative mean Sharpe has low DSR
        s_neg = -np.abs(rng.normal(0.2, 0.1, size=200))
        self.assertLess(deflated_sharpe_probability(s_neg, total_trials=50), 0.01)

        # Edge cases: T <= 2, constant series, NaN/Inf -> finite 0.0
        self.assertEqual(deflated_sharpe_probability([0.1, 0.2], total_trials=10), 0.0)
        self.assertEqual(deflated_sharpe_probability([0.5, 0.5, 0.5, 0.5], total_trials=10), 0.0)
        self.assertEqual(deflated_sharpe_probability([float("nan"), float("inf")], total_trials=10), 0.0)

    def test_plateau_stability_smooth_vs_brittle_spike(self) -> None:
        # Smooth 2D plateau around (1, 1)
        smooth_grid = {
            (1, 1): {"config_id": "c", "sample_count": 100, "avg_net_return_pct": 1.0, "profit_factor": 1.3, "win_rate_pct": 58.0, "stress_pass": True},
            (0, 1): {"config_id": "n1", "sample_count": 90, "avg_net_return_pct": 0.85, "profit_factor": 1.2, "win_rate_pct": 55.0, "stress_pass": True},
            (2, 1): {"config_id": "n2", "sample_count": 95, "avg_net_return_pct": 0.90, "profit_factor": 1.25, "win_rate_pct": 56.0, "stress_pass": True},
            (1, 0): {"config_id": "n3", "sample_count": 85, "avg_net_return_pct": 0.70, "profit_factor": 1.15, "win_rate_pct": 54.0, "stress_pass": True},
            (1, 2): {"config_id": "n4", "sample_count": 80, "avg_net_return_pct": -0.20, "profit_factor": 0.90, "win_rate_pct": 45.0, "stress_pass": False},
        }
        pl_ok = compute_plateau_stability(smooth_grid, (1, 1), direction="long")
        self.assertEqual(pl_ok["neighbors_evaluated"], 4)
        self.assertEqual(pl_ok["neighbors_passed"], 3)
        self.assertAlmostEqual(pl_ok["neighbor_pass_ratio"], 0.75, places=4)
        self.assertTrue(pl_ok["is_stable_plateau"])

        # Sharp brittle spike: center +2.5% but all neighbors collapse to +0.05% (< 50% retention!)
        spike_grid = {
            (1, 1): {"config_id": "c", "sample_count": 100, "avg_net_return_pct": 2.5, "profit_factor": 1.8, "win_rate_pct": 65.0, "stress_pass": True},
            (0, 1): {"config_id": "n1", "sample_count": 90, "avg_net_return_pct": 0.05, "profit_factor": 1.02, "win_rate_pct": 51.0, "stress_pass": True},
            (2, 1): {"config_id": "n2", "sample_count": 95, "avg_net_return_pct": -0.30, "profit_factor": 0.85, "win_rate_pct": 46.0, "stress_pass": False},
            (1, 0): {"config_id": "n3", "sample_count": 85, "avg_net_return_pct": 0.10, "profit_factor": 1.05, "win_rate_pct": 52.0, "stress_pass": True},
        }
        pl_bad = compute_plateau_stability(spike_grid, (1, 1), direction="long")
        self.assertEqual(pl_bad["neighbors_passed"], 0)
        self.assertFalse(pl_bad["is_stable_plateau"])

        # 0 neighbors or negative center always fails
        self.assertFalse(compute_plateau_stability({}, (0, 0))["is_stable_plateau"])

    def test_promotion_gate_strict_and_pure_noise_rejection(self) -> None:
        good_oos = {
            "status": "ready",
            "sample_count": 120,
            "avg_net_return_pct": 1.25,
            "excess_return_pct": 0.65,
            "profit_factor": 1.35,
            "win_rate_pct": 58.0,
            "daily_t_stat": 3.4,
            "exit_day_count": 80,
            "stress_pass": True,
            "positive_years": 4,
            "years_tested": 5,
        }
        base_oos = {"sample_count": 120, "avg_net_return_pct": 0.40}
        good_plateau = {"is_stable_plateau": True}

        dec, reasons = evaluate_promotion_gate(
            good_oos, baseline_metrics=base_oos, direction="long",
            fdr_q_value=0.03, deflated_sharpe_prob=0.88, plateau_stability=good_plateau,
        )
        self.assertEqual(dec, "promote")
        self.assertEqual(reasons, [])

        # Diagnostic-only checks
        dec_d, r_d = evaluate_promotion_gate(
            good_oos, evaluated_trading_days=120, require_250_days=True,
            fdr_q_value=0.01, deflated_sharpe_prob=0.95, plateau_stability=good_plateau,
        )
        self.assertEqual(dec_d, "diagnostic_only")
        self.assertIn("sample_depth_below_250_trading_days", r_d)

        # Individual retain_baseline vetoes
        for mut_kwargs, expected_code in [
            ({"fdr_q_value": 0.25}, "fdr_q_value_above_alpha"),
            ({"deflated_sharpe_prob": 0.20}, "deflated_sharpe_below_threshold"),
            ({"plateau_stability": {"is_stable_plateau": False}}, "unstable_parameter_plateau"),
            ({"baseline_metrics": {"sample_count": 100, "avg_net_return_pct": 1.50}}, "does_not_beat_baseline"),
        ]:
            kw = dict(baseline_metrics=base_oos, direction="long", fdr_q_value=0.03, deflated_sharpe_prob=0.88, plateau_stability=good_plateau)
            kw.update(mut_kwargs)
            d_i, r_i = evaluate_promotion_gate(good_oos, **kw)
            self.assertEqual(d_i, "retain_baseline")
            self.assertIn(expected_code, r_i)

        # Avoid direction exempt from cost stress
        avoid_oos = dict(good_oos, stress_pass=None)
        d_av, r_av = evaluate_promotion_gate(
            avoid_oos, direction="avoid", fdr_q_value=0.02, deflated_sharpe_prob=0.90, plateau_stability=good_plateau,
        )
        self.assertEqual(d_av, "promote")
        self.assertEqual(r_av, [])

        # 20 seeded 100-trial pure Gaussian noise sweeps -> ZERO promotions after TW costs + FDR + DSR
        rng = np.random.default_rng(2026)
        promotes = 0
        for _ in range(20):
            trials = rng.normal(-0.785, 2.5, size=(100, 120))  # zero-alpha gross minus TW 0.785% costs
            best_idx = int(np.argmax(trials.mean(axis=1)))
            best_r = trials[best_idx]
            t_s = float(best_r.mean() / (np.std(best_r, ddof=1) / math.sqrt(len(best_r))))
            p = student_t_two_sided_pvalue(t_s, len(best_r) - 1) if t_s > 0 else 1.0
            q = benjamini_hochberg_qvalues([p], total_trials=100)[0]
            dsr = deflated_sharpe_probability(best_r, total_trials=100)
            neg_sum = abs(float(best_r[best_r < 0].sum()))
            pf = float(best_r[best_r > 0].sum()) / neg_sum if neg_sum > 0 else None
            oos_n = {
                "status": "ready", "sample_count": 120, "avg_net_return_pct": float(best_r.mean()),
                "excess_return_pct": float(best_r.mean()), "profit_factor": pf,
                "win_rate_pct": float((best_r > 0).mean() * 100), "daily_t_stat": t_s,
                "exit_day_count": 120, "stress_pass": bool((best_r - 0.20).mean() > 0),
                "positive_years": 3, "years_tested": 5,
            }
            dec_n, _ = evaluate_promotion_gate(
                oos_n, fdr_q_value=q, deflated_sharpe_prob=dsr, plateau_stability=good_plateau,
            )
            if dec_n == "promote":
                promotes += 1
        self.assertEqual(promotes, 0)


# ---------------------------------------------------------------------------
# 2. Vectorized Exit Parity, Immutable _base Mapping & PIT Industry RS
# ---------------------------------------------------------------------------


class TestVectorizedParityAndPITFeatures(unittest.TestCase):
    def test_bit_exact_exit_parity_vs_strategy_lab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "parity.db"
            _build_synthetic_db(db_path, n_stocks=6, n_days=400, seed=7)
            conn = sqlite3.connect(str(db_path))
            raw_df = pd.read_sql_query(
                "SELECT stock_id, date, open, high, low, close, volume FROM kline_technical ORDER BY stock_id, date",
                conn,
            )
            conn.close()

        features, _ = strategy_lab.build_kline_features(raw_df)
        ctx = build_kline_context(features)
        masks = strategy_lab.strategy_masks(features)

        o_l = ctx.raw_open.tolist()
        h_l = ctx.raw_high.tolist()
        l_l = ctx.raw_low.tolist()
        c_l = ctx.raw_close.tolist()
        d_l = [ctx.unique_dates_iso[int(dc)] for dc in ctx.date_codes.tolist()]
        slip_buy = 1.0 + strategy_lab.SLIPPAGE_BPS_PER_SIDE / 10000.0
        slip_sell = 1.0 - strategy_lab.SLIPPAGE_BPS_PER_SIDE / 10000.0

        # Test both bracket_trailing (breakout_base) and time_or_emergency_stop (trend_filtered_reversion_base)
        for defn in (
            next(d for d in strategy_lab.STRATEGIES if d.id == "breakout_base"),
            next(d for d in strategy_lab.STRATEGIES if d.id == "trend_filtered_reversion_base"),
        ):
            bundle = simulate_grid_trades(
                ctx,
                masks[defn.id].fillna(False),
                config_id=defn.id,
                coord=(0, 0, 0),
                direction=defn.direction,
                primary_horizon=defn.primary_horizon,
                stop_pct=defn.stop_pct,
                target_pct=defn.target_pct,
                cooldown_days=defn.cooldown_days,
                exit_policy=defn.exit_policy,
            )
            self.assertGreater(bundle.net_returns.size, 0)
            stock_ends = np.append(np.flatnonzero(ctx.stock_codes[1:] != ctx.stock_codes[:-1]) + 1, ctx.n_rows)
            for idx_k in range(bundle.net_returns.size):
                sig_i = int(bundle.signal_row_idx[idx_k])
                sc = int(ctx.stock_codes[sig_i])
                s_end = int(stock_ends[sc])
                entry_i = sig_i + 1
                prim_end = min(s_end, sig_i + defn.primary_horizon + 1)
                self.assertLess(int(bundle.exit_row_idx[idx_k]), s_end)
                self.assertEqual(int(ctx.raw_seg[int(bundle.exit_row_idx[idx_k])]), int(ctx.raw_seg[sig_i]))
                eo = round(o_l[entry_i], 8)
                px_ref, _, _, _, _, hb_ref = strategy_lab._managed_exit_arrays_core(
                    o_l, h_l, l_l, c_l, d_l, entry_i, prim_end, eo, defn
                )
                net_ref = ((px_ref * slip_sell) / (eo * slip_buy) - 1.0) * 100.0 - strategy_lab.ROUND_TRIP_COST_PCT
                self.assertEqual(int(bundle.holding_bars[idx_k]), hb_ref)
                self.assertAlmostEqual(float(bundle.net_returns[idx_k]), net_ref, places=10)

        # Avoidance strategy (distribution_warning_base) has exact zero short costs (net == gross)
        dw_defn = next(d for d in strategy_lab.STRATEGIES if d.id == "distribution_warning_base")
        # Force synthetic trigger bars
        fake_mask = np.zeros(ctx.n_rows, dtype=bool)
        fake_mask[50::60] = True
        dw_bundle = simulate_grid_trades(
            ctx, fake_mask,
            config_id=dw_defn.id, coord=(0, 0, 0), direction="avoid",
            primary_horizon=5, stop_pct=0.0, target_pct=0.0, cooldown_days=5, exit_policy="avoidance_horizon",
        )
        self.assertGreater(dw_bundle.net_returns.size, 0)
        np.testing.assert_allclose(dw_bundle.net_returns, dw_bundle.gross_returns, atol=1e-12)

    def test_immutable_base_variant_mapping_including_signed_volume_base(self) -> None:
        self.assertEqual(len(STRATEGY_LAB_FAMILY_NAMES), 9)
        self.assertEqual(FAMILY_BASE_VARIANT_ID["signed_volume_continuation"], "signed_volume_base")
        for fam in STRATEGY_LAB_FAMILY_NAMES:
            base_id = FAMILY_BASE_VARIANT_ID[fam]
            defn = next(d for d in strategy_lab.STRATEGIES if d.id == base_id)
            self.assertEqual(defn.family, fam)
            self.assertFalse(defn.optimized)

    def test_pit_industry_relative_strength_invariance_and_null_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "irs.db"
            sids, days = _build_synthetic_db(db_path, n_stocks=8, n_days=120, seed=11)
            conn = sqlite3.connect(str(db_path))
            full_df = pd.read_sql_query(
                "SELECT stock_id, date, open, high, low, close, volume FROM kline_technical ORDER BY stock_id, date",
                conn,
            )
            conn.close()

        # Assign 4 stocks to Tech, 2 stocks to Tiny (< 3 peers -> market fallback), 2 stocks NULL
        ind_map = {
            sids[0]: "Tech", sids[1]: "Tech", sids[2]: "Tech", sids[3]: "Tech",
            sids[4]: "Tiny", sids[5]: "Tiny",
            sids[6]: None, sids[7]: "",
        }
        cutoff_iso = days[80].isoformat()
        trunc_df = full_df[full_df["date"] <= cutoff_iso].copy()

        feat_full, _ = strategy_lab.build_kline_features(full_df)
        ctx_full = build_kline_context(feat_full)
        irs_full, d20_full, cov_full = compute_industry_relative_strength(feat_full, ctx_full, ind_map)

        feat_trunc, _ = strategy_lab.build_kline_features(trunc_df)
        ctx_trunc = build_kline_context(feat_trunc)
        irs_trunc, d20_trunc, _ = compute_industry_relative_strength(feat_trunc, ctx_trunc, ind_map)

        # PIT invariance: every row <= cutoff_iso is bit-identical after appending future bars!
        mask_le = (pd.to_datetime(feat_full["date"]).dt.strftime("%Y-%m-%d") <= cutoff_iso).to_numpy()
        np.testing.assert_allclose(irs_full[mask_le], irs_trunc, rtol=0, atol=1e-12, equal_nan=True)
        np.testing.assert_allclose(d20_full[mask_le], d20_trunc, rtol=0, atol=1e-12, equal_nan=True)

        # Coverage confirms both industry peers and market fallback activated cleanly
        self.assertGreater(cov_full["industry_peer_coverage_pct"], 0.0)
        self.assertGreater(cov_full["market_fallback_pct"], 0.0)

        # All-NULL stock_basic.industry degrades gracefully to 100% market fallback without crashing
        null_map = {sid: None for sid in sids}
        irs_null, _, cov_null = compute_industry_relative_strength(feat_trunc, ctx_trunc, null_map)
        self.assertEqual(cov_null["industry_peer_coverage_pct"], 0.0)
        self.assertEqual(cov_null["market_fallback_pct"], 100.0)
        self.assertGreater(int(np.isfinite(irs_null).sum()), 0)

    def test_augment_candidate_features_cross_stock_and_segment_pit_isolation(self) -> None:
        """Mutating future bars of stock k-1 or pre-discontinuity bars must cause 0 diffs."""
        days = _trading_days(date(2024, 1, 2), 250)
        day_isos = [d.isoformat() for d in days]

        def _make_stock_df(sid: str, seed_offset: int, *, disc_at: int | None = None) -> pd.DataFrame:
            r = np.random.default_rng(100 + seed_offset)
            rows = []
            c = 80.0 + 10.0 * seed_offset
            for i, di in enumerate(day_isos):
                if disc_at is not None and i == disc_at:
                    c *= 1.65  # > 35% discontinuity jump -> new segment
                else:
                    c = max(5.0, c * (1.0 + float(r.normal(0.0005, 0.015))))
                o = c * (1.0 + float(r.normal(0.0, 0.004)))
                h = max(o, c) * (1.0 + abs(float(r.normal(0.0, 0.006))))
                lo = max(1.0, min(o, c) * (1.0 - abs(float(r.normal(0.0, 0.006)))))
                rows.append({"stock_id": sid, "date": di, "open": o, "high": h, "low": lo, "close": c, "volume": 1500.0})
            return pd.DataFrame(rows)

        df_1001 = _make_stock_df("1001", 1)
        df_2002 = _make_stock_df("2002", 2)
        df_3003 = _make_stock_df("3003", 3, disc_at=80)

        # 1. Standalone 2002 vs concatenated (1001, 2002): NaN mask bit-identical & values match within 1e-9
        #    (strategy_lab's flat rolling std20 has ~1e-12 floating-point Welford drift across stocks)
        feat_solo, _ = strategy_lab.build_kline_features(df_2002)
        ctx_solo = build_kline_context(feat_solo)
        aux_solo = augment_candidate_features(feat_solo, ctx_solo, np.zeros(len(feat_solo), dtype=np.float64))

        df_pair = pd.concat([df_1001, df_2002], ignore_index=True)
        feat_pair, _ = strategy_lab.build_kline_features(df_pair)
        ctx_pair = build_kline_context(feat_pair)
        aux_pair = augment_candidate_features(feat_pair, ctx_pair, np.zeros(len(feat_pair), dtype=np.float64))
        m_2002 = (feat_pair["stock_id"] == "2002").to_numpy()
        for key in ("atr14_pct", "atr14_pct_med60", "boll_width_med60", "upper_shadow_ratio"):
            self.assertTrue(
                np.array_equal(np.isnan(aux_pair[key][m_2002]), np.isnan(aux_solo[key])),
                msg=f"Cross-stock NaN mask mismatch in {key}",
            )
            np.testing.assert_allclose(
                aux_pair[key][m_2002], aux_solo[key], rtol=0.0, atol=1e-9, equal_nan=True,
                err_msg=f"Cross-stock bleed detected in {key}",
            )

        # 2a. Direct augment_candidate_features bit-exact (atol=0.0) isolation when mutating late 1001 feature rows
        feat_direct_mut = feat_pair.copy()
        late_1001 = (feat_direct_mut["stock_id"] == "1001").to_numpy() & (
            pd.to_datetime(feat_direct_mut["date"]).dt.strftime("%Y-%m-%d") >= day_isos[200]
        ).to_numpy()
        feat_direct_mut.loc[late_1001, "atr14"] = 999.0
        feat_direct_mut.loc[late_1001, "prev_boll_width_pct"] = 999.0
        feat_direct_mut.loc[late_1001, "day_return_pct"] = -99.0
        aux_direct_mut = augment_candidate_features(feat_direct_mut, ctx_pair, np.zeros(len(feat_direct_mut), dtype=np.float64))
        early_2002 = m_2002 & (pd.to_datetime(feat_pair["date"]).dt.strftime("%Y-%m-%d") < day_isos[100]).to_numpy()
        self.assertEqual(int(early_2002.sum()), 100)
        for key in ("atr14_pct_med60", "boll_width_med60", "downside_vol20_market_pct"):
            np.testing.assert_allclose(
                aux_direct_mut[key][early_2002], aux_pair[key][early_2002], rtol=0.0, atol=0.0, equal_nan=True,
                err_msg=f"Direct bit-exact cross-stock leak in {key}",
            )

        # 2b. End-to-end temporal look-ahead test through build_kline_features: violently mutate late bars of 1001
        df_1001_mut = df_1001.copy()
        for i in range(200, 250):
            mult = 1.08 if i % 2 == 0 else 0.92
            df_1001_mut.loc[i, "close"] = df_1001_mut.loc[i - 1, "close"] * mult
            df_1001_mut.loc[i, "open"] = df_1001_mut.loc[i, "close"] * 0.99
            df_1001_mut.loc[i, "high"] = df_1001_mut.loc[i, "close"] * 1.04
            df_1001_mut.loc[i, "low"] = df_1001_mut.loc[i, "close"] * 0.95

        df_pair_mut = pd.concat([df_1001_mut, df_2002], ignore_index=True)
        feat_pair_mut, _ = strategy_lab.build_kline_features(df_pair_mut)
        ctx_pair_mut = build_kline_context(feat_pair_mut)
        aux_pair_mut = augment_candidate_features(feat_pair_mut, ctx_pair_mut, np.zeros(len(feat_pair_mut), dtype=np.float64))
        for key in ("atr14_pct_med60", "boll_width_med60", "downside_vol20_market_pct", "volatility20_market_pct"):
            self.assertTrue(
                np.array_equal(np.isnan(aux_pair_mut[key][early_2002]), np.isnan(aux_pair[key][early_2002])),
                msg=f"Future temporal NaN bleed in {key}",
            )
            np.testing.assert_allclose(
                aux_pair_mut[key][early_2002], aux_pair[key][early_2002], rtol=0.0, atol=1e-9, equal_nan=True,
                err_msg=f"Future temporal bleed from stock 1001 into early 2002 in {key}",
            )

        # 3. Discontinuity-segment isolation: mutate pre-discontinuity bars (i < 80) of 3003;
        #    post-discontinuity bars (i >= 80) MUST match cleanly (zero cross-segment bleed!)
        df_3003_mut = df_3003.copy()
        for i in range(0, 79):
            df_3003_mut.loc[i, "close"] *= 0.7 if i % 2 == 0 else 0.78
            df_3003_mut.loc[i, "open"] = df_3003_mut.loc[i, "close"] * 1.01
            df_3003_mut.loc[i, "high"] = df_3003_mut.loc[i, "close"] * 1.08
            df_3003_mut.loc[i, "low"] = df_3003_mut.loc[i, "close"] * 0.90
        # Keep discontinuity jump at i == 80 > 35%
        df_3003_mut.loc[79, "close"] = df_3003.loc[80, "close"] / 1.70
        df_3003_mut.loc[79, "open"] = df_3003_mut.loc[79, "close"]
        df_3003_mut.loc[79, "high"] = df_3003_mut.loc[79, "close"] * 1.01
        df_3003_mut.loc[79, "low"] = df_3003_mut.loc[79, "close"] * 0.99

        feat_seg1, _ = strategy_lab.build_kline_features(df_3003)
        ctx_seg1 = build_kline_context(feat_seg1)
        aux_seg1 = augment_candidate_features(feat_seg1, ctx_seg1, np.zeros(len(feat_seg1), dtype=np.float64))

        feat_seg2, _ = strategy_lab.build_kline_features(df_3003_mut)
        ctx_seg2 = build_kline_context(feat_seg2)
        aux_seg2 = augment_candidate_features(feat_seg2, ctx_seg2, np.zeros(len(feat_seg2), dtype=np.float64))

        self.assertTrue(bool(ctx_seg1.raw_disc[80]))
        self.assertTrue(bool(ctx_seg2.raw_disc[80]))
        post_disc = np.arange(len(feat_seg1)) >= 80
        # Verify post-discontinuity rolling values actually become finite (non-vacuous!)
        self.assertGreater(int(np.isfinite(aux_seg1["boll_width_med60"][post_disc]).sum()), 50)
        self.assertGreater(int(np.isfinite(aux_seg1["atr14_pct_med60"][post_disc]).sum()), 50)
        for key in ("atr14_pct_med60", "boll_width_med60", "downside_vol20_market_pct"):
            self.assertTrue(
                np.array_equal(np.isnan(aux_seg2[key][post_disc]), np.isnan(aux_seg1[key][post_disc])),
                msg=f"Cross-segment NaN bleed in {key}",
            )
            np.testing.assert_allclose(
                aux_seg2[key][post_disc], aux_seg1[key][post_disc], rtol=0.0, atol=1e-9, equal_nan=True,
                err_msg=f"Pre-discontinuity bleed into post-discontinuity segment in {key}",
            )


# ---------------------------------------------------------------------------
# 3. Walk-Forward Anti-Leakage, All 5 Surfaces & Pure Random-Walk Rejection
# ---------------------------------------------------------------------------


class TestWalkForwardAntiLeakage(unittest.TestCase):
    def test_strict_exit_date_boundary_anti_leakage_families_and_market_view(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db1 = Path(tmp) / "wf_orig.db"
            db2 = Path(tmp) / "wf_mut.db"
            _build_synthetic_db(db1, n_stocks=14, n_days=820, start_date=date(2021, 1, 4), seed=31, drift=0.0005)
            db2.write_bytes(db1.read_bytes())

            # Mutate ALL prices strictly on/after 2023-01-01 (distorting both 2023 bars AND
            # late-Dec-2022 trades whose exit_date falls in Jan 2023!).
            conn = sqlite3.connect(str(db2))
            conn.execute(
                """
                UPDATE kline_technical
                SET open = open * 1.12, high = high * 1.15, low = low * 1.08, close = close * 1.12
                WHERE date >= '2023-01-01'
                """
            )
            conn.commit()
            conn.close()

            r1 = run_walk_forward_calibration(
                db1, families=["breakout", "ma20_pullback"], include_screeners=False, include_candidates=False, include_market_view=True
            )
            r2 = run_walk_forward_calibration(
                db2, families=["breakout", "ma20_pullback"], include_screeners=False, include_candidates=False, include_market_view=True
            )

            # For fold test_year == 2023, training cutoff is strictly exit_date < '2023-01-01':
            # training sample count, training selection score, and selected config MUST be bit-identical!
            for fam_item1, fam_item2 in zip(r1["before_after"], r2["before_after"]):
                s1 = {s["test_year"]: s for s in fam_item1["selections_by_year"]}
                s2 = {s["test_year"]: s for s in fam_item2["selections_by_year"]}
                if 2023 in s1 and 2023 in s2:
                    self.assertEqual(s1[2023]["selected_config_id"], s2[2023]["selected_config_id"])
                    self.assertEqual(s1[2023]["train_sample_count"], s2[2023]["train_sample_count"])
                    self.assertEqual(s1[2023]["train_selection_score"], s2[2023]["train_selection_score"])

            # Market view 2023 fold selection MUST also be bit-identical (strict max_exit_code_5d < 2023-01-01)!
            mv1 = {s["test_year"]: s for s in r1["market_view_calibration"]["selections_by_year"]}
            mv2 = {s["test_year"]: s for s in r2["market_view_calibration"]["selections_by_year"]}
            self.assertIn(2023, mv1)
            self.assertIn(2023, mv2)
            self.assertEqual(mv1[2023]["selected_config_id"], mv2[2023]["selected_config_id"])
            self.assertEqual(mv1[2023]["train_ic_days"], mv2[2023]["train_ic_days"])
            self.assertEqual(mv1[2023]["train_ic_ir"], mv2[2023]["train_ic_ir"])

    def test_hostile_future_discontinuity_anti_leakage_and_causal_cooldown(self) -> None:
        """Future >35% cliff after Y-01-01 must NOT erase already-closed Dec trades or free Dec cooldown."""
        # Part A: Direct trade-level causal test on simulate_grid_trades
        days = _trading_days(date(2022, 11, 1), 70)
        day_isos = [d.isoformat() for d in days]
        jan_pos = next(i for i, d in enumerate(day_isos) if d >= "2023-01-01")
        sig_a = jan_pos - 10  # enters jan_pos - 9, hits +12% target at jan_pos - 5 (< 2023-01-01), h_prim=20 crosses Jan!
        sig_b = jan_pos - 8   # inside cooldown=5 of sig_a; must stay blocked even if sig_a/sig_c hit Jan cliff
        sig_c = jan_pos - 2   # enters jan_pos - 1, stays open into jan_pos (hits cliff -> dropped cleanly)

        def _make_df(cliff_mult: float) -> pd.DataFrame:
            rows = []
            for i, di in enumerate(day_isos):
                if i < jan_pos:
                    c = 100.0
                    o, h, lo = 100.0, 101.0, 99.0
                    if i == jan_pos - 5:
                        # Clean +12% target hit on sig_a (well below 35% discontinuity!)
                        o, h, lo, c = 102.0, 114.0, 101.5, 110.0
                    elif i > jan_pos - 5:
                        o, h, lo, c = 110.0, 111.0, 109.0, 110.0
                else:
                    # Future bar >= 2023-01-01 multiplied by cliff_mult (10.0 or 0.20 -> >35% discontinuity!)
                    c = 110.0 * cliff_mult
                    o, h, lo = c, c * 1.01, c * 0.99
                rows.append({"stock_id": "2330", "date": di, "open": o, "high": h, "low": lo, "close": c, "volume": 2000.0})
            return pd.DataFrame(rows)

        mask_arr = np.zeros(len(day_isos), dtype=bool)
        mask_arr[sig_a] = True
        mask_arr[sig_b] = True
        mask_arr[sig_c] = True

        # Also test a second case where sig_a does NOT exit early (hits Jan cliff) so sig_b cooldown is tested!
        mask_cd = np.zeros(len(day_isos), dtype=bool)
        mask_cd[jan_pos - 4] = True  # enters jan_pos - 3, stays open into jan_pos
        mask_cd[jan_pos - 2] = True  # inside cooldown=5 -> MUST remain suppressed even when jan_pos-4 is quarantined!

        bundles = {}
        cd_bundles = {}
        for name, mult in (("base", 1.0), ("cliff_10x", 10.0), ("cliff_crash80", 0.20)):
            feat, _ = strategy_lab.build_kline_features(_make_df(mult))
            ctx = build_kline_context(feat)
            bundles[name] = simulate_grid_trades(
                ctx, mask_arr, config_id="t", coord=(0, 0, 0), direction="long",
                primary_horizon=20, stop_pct=6.0, target_pct=12.0, cooldown_days=5, exit_policy="bracket_trailing",
            )
            cd_bundles[name] = simulate_grid_trades(
                ctx, mask_cd, config_id="cd", coord=(0, 0, 0), direction="long",
                primary_horizon=20, stop_pct=6.0, target_pct=12.0, cooldown_days=5, exit_policy="bracket_trailing",
            )

        for pois in ("cliff_10x", "cliff_crash80"):
            b0, bp = bundles["base"], bundles[pois]
            # Already-closed sig_a MUST be retained bit-identically in both base and poisoned!
            self.assertIn(sig_a, b0.signal_row_idx.tolist())
            self.assertIn(sig_a, bp.signal_row_idx.tolist())
            self.assertNotIn(sig_b, bp.signal_row_idx.tolist())
            idx0 = b0.signal_row_idx.tolist().index(sig_a)
            idxp = bp.signal_row_idx.tolist().index(sig_a)
            self.assertEqual(int(b0.exit_row_idx[idx0]), int(bp.exit_row_idx[idxp]))
            self.assertEqual(int(b0.holding_bars[idx0]), int(bp.holding_bars[idxp]))
            self.assertAlmostEqual(float(b0.net_returns[idx0]), float(bp.net_returns[idxp]), places=12)
            # Open sig_c crossing Jan cliff is quarantined (dropped), NOT kept with distorted return
            self.assertNotIn(sig_c, bp.signal_row_idx.tolist())
            # Cooldown consumed causally at jan_pos-4 must NOT be freed to let jan_pos-2 enter!
            self.assertNotIn(jan_pos - 2, cd_bundles[pois].signal_row_idx.tolist())

        # Part B: End-to-end walk-forward calibration invariance under cliff_10x & cliff_crash80
        with tempfile.TemporaryDirectory() as tmp:
            db_base = Path(tmp) / "base.db"
            db_10x = Path(tmp) / "cliff10x.db"
            db_c80 = Path(tmp) / "cliff80.db"
            _build_synthetic_db(db_base, n_stocks=14, n_days=820, start_date=date(2021, 1, 4), seed=31, drift=0.0005, sigma=0.022)
            for dst, mult in ((db_10x, 10.0), (db_c80, 0.20)):
                dst.write_bytes(db_base.read_bytes())
                conn = sqlite3.connect(str(dst))
                conn.execute(
                    "UPDATE kline_technical SET open = open * ?, high = high * ?, low = low * ?, close = close * ? WHERE date >= '2023-01-01'",
                    (mult, mult, mult, mult),
                )
                conn.commit()
                conn.close()

            fams = ["breakout", "persistent_momentum", "trend_filtered_reversion"]
            r_base = run_walk_forward_calibration(db_base, families=fams, include_screeners=False, include_candidates=True, include_market_view=False)
            for label, db_p in (("cliff_10x", db_10x), ("cliff_crash80", db_c80)):
                r_p = run_walk_forward_calibration(db_p, families=fams, include_screeners=False, include_candidates=True, include_market_view=False)
                checked_fams = 0
                for it0, itp in zip(r_base["before_after"], r_p["before_after"]):
                    s0 = {s["test_year"]: s for s in it0["selections_by_year"]}
                    sp = {s["test_year"]: s for s in itp["selections_by_year"]}
                    self.assertEqual(sorted(y for y in s0 if y <= 2023), sorted(y for y in sp if y <= 2023), msg=f"{label} {it0['strategy_id']}")
                    if 2023 in s0:
                        checked_fams += 1
                        self.assertEqual(s0[2023]["selected_config_id"], sp[2023]["selected_config_id"], msg=f"{label} {it0['strategy_id']}")
                        self.assertEqual(s0[2023]["train_sample_count"], sp[2023]["train_sample_count"], msg=f"{label} {it0['strategy_id']}")
                        self.assertEqual(s0[2023]["train_selection_score"], sp[2023]["train_selection_score"], msg=f"{label} {it0['strategy_id']}")
                self.assertGreaterEqual(checked_fams, 2)
                for c0, cp in zip(r_base["candidate_strategies"], r_p["candidate_strategies"]):
                    s0 = {s["test_year"]: s for s in c0["selections_by_year"]}
                    sp = {s["test_year"]: s for s in cp["selections_by_year"]}
                    self.assertEqual(sorted(y for y in s0 if y <= 2023), sorted(y for y in sp if y <= 2023), msg=f"{label} {c0['strategy_id']}")
                    if 2023 in s0:
                        self.assertEqual(s0[2023]["selected_config_id"], sp[2023]["selected_config_id"], msg=f"{label} {c0['strategy_id']}")
                        self.assertEqual(s0[2023]["train_sample_count"], sp[2023]["train_sample_count"], msg=f"{label} {c0['strategy_id']}")
                        self.assertEqual(s0[2023]["train_selection_score"], sp[2023]["train_selection_score"], msg=f"{label} {c0['strategy_id']}")

    def test_smooth_crash_zero_signals_preserves_calendar_year_fold_schedule(self) -> None:
        """Smooth bear crash producing 0 signals in year Y must NOT drop fold Y from selections_by_year."""
        with tempfile.TemporaryDirectory() as tmp:
            db_base = Path(tmp) / "ahp_base.db"
            db_crash = Path(tmp) / "ahp_crash.db"
            # Positive drift 2020..2023 so annual_high_proximity & low_vol_52w_leader have >= 30 train trades < 2023-01-01
            _build_synthetic_db(db_base, n_stocks=14, n_days=1040, start_date=date(2020, 1, 2), seed=41, drift=0.0012, sigma=0.015)
            db_crash.write_bytes(db_base.read_bytes())

            # Apply smooth -7.5%/day crash over first 15 trading days of 2023 (ZERO >35% discontinuities!)
            # and keep prices depressed for the rest of 2023 so 52w-high proximity fires 0 signals in 2023.
            conn = sqlite3.connect(str(db_crash))
            dates_2023 = [
                r[0]
                for r in conn.execute("SELECT DISTINCT date FROM kline_technical WHERE date >= '2023-01-01' ORDER BY date").fetchall()
            ]
            sids = [r[0] for r in conn.execute("SELECT stock_id FROM stock_basic ORDER BY stock_id").fetchall()]
            for sid in sids:
                last_2022 = conn.execute(
                    "SELECT close FROM kline_technical WHERE stock_id = ? AND date < '2023-01-01' ORDER BY date DESC LIMIT 1",
                    (sid,),
                ).fetchone()
                if not last_2022:
                    continue
                px = float(last_2022[0])
                for idx_d, d_i in enumerate(dates_2023):
                    if idx_d < 15:
                        px = max(1.0, px * 0.925)
                    else:
                        px = max(1.0, px * (0.999 if idx_d % 2 == 0 else 1.0005))
                    conn.execute(
                        "UPDATE kline_technical SET open = ?, high = ?, low = ?, close = ? WHERE stock_id = ? AND date = ?",
                        (round(px * 1.005, 2), round(px * 1.01, 2), round(px * 0.99, 2), round(px, 2), sid, d_i),
                    )
            conn.commit()
            conn.close()

            r_base = run_walk_forward_calibration(
                db_base, families=["annual_high_proximity"], include_screeners=False, include_candidates=True, include_market_view=False
            )
            r_crash = run_walk_forward_calibration(
                db_crash, families=["annual_high_proximity"], include_screeners=False, include_candidates=True, include_market_view=False
            )

            ahp_b = {s["test_year"]: s for s in r_base["before_after"][0]["selections_by_year"]}
            ahp_c = {s["test_year"]: s for s in r_crash["before_after"][0]["selections_by_year"]}
            self.assertIn(2023, ahp_b, msg="Non-vacuous check: base must have fold 2023")
            self.assertIn(2023, ahp_c, msg="Fold 2023 must remain present despite 0 signals in 2023")
            self.assertEqual(ahp_c[2023]["test_sample_count"], 0)
            self.assertEqual(ahp_b[2023]["selected_config_id"], ahp_c[2023]["selected_config_id"])
            self.assertEqual(ahp_b[2023]["train_sample_count"], ahp_c[2023]["train_sample_count"])
            self.assertEqual(ahp_b[2023]["train_selection_score"], ahp_c[2023]["train_selection_score"])

            lv_b = next(c for c in r_base["candidate_strategies"] if c["strategy_id"] == "low_vol_52w_leader")
            lv_c = next(c for c in r_crash["candidate_strategies"] if c["strategy_id"] == "low_vol_52w_leader")
            lvb_s = {s["test_year"]: s for s in lv_b["selections_by_year"]}
            lvc_s = {s["test_year"]: s for s in lv_c["selections_by_year"]}
            self.assertIn(2023, lvb_s)
            self.assertIn(2023, lvc_s)
            self.assertEqual(lvc_s[2023]["test_sample_count"], 0)
            self.assertEqual(lvb_s[2023]["selected_config_id"], lvc_s[2023]["selected_config_id"])
            self.assertEqual(lvb_s[2023]["train_sample_count"], lvc_s[2023]["train_sample_count"])

    def test_unsynchronized_halt_market_view_max_exit_code_invariance_and_insufficient_reasons(self) -> None:
        """Unsynchronized Dec-end halt + Jan 2 discontinuity must NOT leak Dec dates into market_view fold 2023."""
        with tempfile.TemporaryDirectory() as tmp:
            db_halt = Path(tmp) / "mv_halt.db"
            db_pois = Path(tmp) / "mv_halt_cliff10x.db"
            sids, _ = _build_synthetic_db(db_halt, n_stocks=10, n_days=800, start_date=date(2021, 1, 4), seed=73, drift=0.0005)
            # Delete final 3 trading days of Dec 2022 on sids[0] so its 5-bar exit from Dec 20-22 lands in Jan 2023
            conn = sqlite3.connect(str(db_halt))
            last3 = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT date FROM kline_technical WHERE date < '2023-01-01' ORDER BY date DESC LIMIT 3"
                ).fetchall()
            ]
            conn.executemany("DELETE FROM kline_technical WHERE stock_id = ? AND date = ?", [(sids[0], d_i) for d_i in last3])
            conn.commit()
            conn.close()

            db_pois.write_bytes(db_halt.read_bytes())
            conn2 = sqlite3.connect(str(db_pois))
            conn2.execute(
                "UPDATE kline_technical SET open = open * 10.0, high = high * 10.0, low = low * 10.0, close = close * 10.0 WHERE date >= '2023-01-01'"
            )
            conn2.commit()
            conn2.close()

            r1 = run_walk_forward_calibration(db_halt, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=True)
            r2 = run_walk_forward_calibration(db_pois, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=True)

            mv1 = {s["test_year"]: s for s in r1["market_view_calibration"]["selections_by_year"]}
            mv2 = {s["test_year"]: s for s in r2["market_view_calibration"]["selections_by_year"]}
            self.assertIn(2023, mv1)
            self.assertIn(2023, mv2)
            self.assertEqual(mv1[2023]["selected_config_id"], mv2[2023]["selected_config_id"])
            self.assertEqual(mv1[2023]["train_ic_days"], mv2[2023]["train_ic_days"])
            self.assertEqual(mv1[2023]["train_spearman_rank_ic"], mv2[2023]["train_spearman_rank_ic"])
            self.assertEqual(mv1[2023]["train_ic_ir"], mv2[2023]["train_ic_ir"])

            # Also verify 2-year insufficient market_view populates explicit diagnostic reason_codes
            db_short2y = Path(tmp) / "mv_short2y.db"
            _build_synthetic_db(db_short2y, n_stocks=8, n_days=50, start_date=date(2025, 11, 20), seed=9)
            r_s = run_walk_forward_calibration(db_short2y, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=True)
            mv_s = r_s["market_view_calibration"]
            self.assertEqual(mv_s["status"], "insufficient")
            self.assertEqual(mv_s["promotion_decision"], "diagnostic_only")
            self.assertTrue(
                any(rc in mv_s["reason_codes"] for rc in ("oos_years_insufficient", "oos_ic_days_insufficient")),
                msg=f"Expected explicit insufficient reason_codes, got {mv_s['reason_codes']}",
            )

    def test_late_year_zero_volume_and_suspension_future_delisting_invariance(self) -> None:
        """Late-Dec volume=0 / 3-day suspension + >=2024-01-01 delisting must NEVER leak into fold[2024] training,
        and an already-delisted (>14d pre-cutoff) stock must NOT drop 2023 dates or differ on >=2024 resumption."""
        with tempfile.TemporaryDirectory() as tmp:
            db_full = Path(tmp) / "mv_full.db"
            sids, _ = _build_synthetic_db(
                db_full,
                n_stocks=12,
                n_days=1150,
                start_date=date(2020, 1, 2),
                seed=83,
                drift=0.0005,
                include_adjusted=True,
            )
            target_sid = sids[0]
            conn0 = sqlite3.connect(str(db_full))
            last3_2023 = [
                r[0]
                for r in conn0.execute(
                    "SELECT DISTINCT date FROM kline_technical WHERE date < '2024-01-01' ORDER BY date DESC LIMIT 3"
                ).fetchall()
            ]
            last1_2023 = last3_2023[0]
            self.assertEqual(len(last3_2023), 3)
            # Capture 2024+ rows of target_sid for the early-delist vs early-resume test
            fut_k_rows = conn0.execute(
                "SELECT date, stock_id, open, high, low, close, volume FROM kline_technical "
                "WHERE stock_id = ? AND date >= '2024-01-01'",
                (target_sid,),
            ).fetchall()
            fut_a_rows = conn0.execute(
                "SELECT stock_id, date, adj_close, dividend, split_ratio FROM kline_adjusted_research "
                "WHERE stock_id = ? AND date >= '2024-01-01'",
                (target_sid,),
            ).fetchall()
            conn0.close()
            self.assertGreater(len(fut_k_rows), 20)

            def _assert_fold_2024_invariant(rep_a: dict, rep_b: dict, label: str) -> int:
                mv_a = {s["test_year"]: s for s in rep_a["market_view_calibration"]["selections_by_year"]}
                mv_b = {s["test_year"]: s for s in rep_b["market_view_calibration"]["selections_by_year"]}
                self.assertIn(2024, mv_a, msg=f"{label}: missing 2024 fold in A")
                self.assertIn(2024, mv_b, msg=f"{label}: missing 2024 fold in B")
                self.assertGreater(mv_a[2024]["train_ic_days"], 500, msg=f"{label}: vacuous train_ic_days")
                for k in ("selected_config_id", "selected_weights", "train_ic_days", "train_spearman_rank_ic", "train_ic_ir"):
                    self.assertEqual(mv_a[2024][k], mv_b[2024][k], msg=f"{label}: mv fold[2024] mismatch on {k}")

                for surface in ("before_after", "candidate_strategies"):
                    by_id_a = {e["strategy_id"]: e for e in rep_a[surface]}
                    by_id_b = {e["strategy_id"]: e for e in rep_b[surface]}
                    self.assertEqual(set(by_id_a.keys()), set(by_id_b.keys()))
                    for sid_k in by_id_a:
                        fa = {s["test_year"]: s for s in by_id_a[sid_k]["selections_by_year"]}
                        fb = {s["test_year"]: s for s in by_id_b[sid_k]["selections_by_year"]}
                        if 2024 in fa or 2024 in fb:
                            self.assertIn(2024, fa, msg=f"{label}/{surface}/{sid_k}: 2024 missing in A")
                            self.assertIn(2024, fb, msg=f"{label}/{surface}/{sid_k}: 2024 missing in B")
                            for k in ("selected_config_id", "train_sample_count", "train_selection_score"):
                                self.assertEqual(fa[2024][k], fb[2024][k], msg=f"{label}/{surface}/{sid_k} mismatch on {k}")
                return int(mv_a[2024]["train_ic_days"])

            # Scenario 1: 1-day volume=0 on final trading day of 2023 + future >=2024-01-01 permanent delisting
            db_v0_base = Path(tmp) / "v0_base.db"
            db_v0_delist = Path(tmp) / "v0_delist.db"
            db_v0_base.write_bytes(db_full.read_bytes())
            c = sqlite3.connect(str(db_v0_base))
            c.execute("UPDATE kline_technical SET volume = 0 WHERE stock_id = ? AND date = ?", (target_sid, last1_2023))
            c.commit()
            c.close()

            db_v0_delist.write_bytes(db_v0_base.read_bytes())
            c = sqlite3.connect(str(db_v0_delist))
            c.execute("DELETE FROM kline_technical WHERE stock_id = ? AND date >= '2024-01-01'", (target_sid,))
            c.execute("DELETE FROM kline_adjusted_research WHERE stock_id = ? AND date >= '2024-01-01'", (target_sid,))
            c.commit()
            c.close()

            # Scenario 2: 3-day late-Dec suspension (final 3 trading days of 2023) + future >=2024-01-01 delisting
            db_susp_base = Path(tmp) / "susp_base.db"
            db_susp_delist = Path(tmp) / "susp_delist.db"
            db_susp_base.write_bytes(db_full.read_bytes())
            c = sqlite3.connect(str(db_susp_base))
            c.executemany("DELETE FROM kline_technical WHERE stock_id = ? AND date = ?", [(target_sid, d) for d in last3_2023])
            c.executemany("DELETE FROM kline_adjusted_research WHERE stock_id = ? AND date = ?", [(target_sid, d) for d in last3_2023])
            c.commit()
            c.close()

            db_susp_delist.write_bytes(db_susp_base.read_bytes())
            c = sqlite3.connect(str(db_susp_delist))
            c.execute("DELETE FROM kline_technical WHERE stock_id = ? AND date >= '2024-01-01'", (target_sid,))
            c.execute("DELETE FROM kline_adjusted_research WHERE stock_id = ? AND date >= '2024-01-01'", (target_sid,))
            c.commit()
            c.close()

            # Scenario 3: Already-delisted stock (> 14 calendar days before 2024-01-01: last bar 2023-11-15)
            # vs resuming on >= 2024-01-01
            db_early_delist = Path(tmp) / "early_delist.db"
            db_early_resume = Path(tmp) / "early_resume.db"
            db_early_delist.write_bytes(db_full.read_bytes())
            c = sqlite3.connect(str(db_early_delist))
            c.execute("DELETE FROM kline_technical WHERE stock_id = ? AND date > '2023-11-15'", (target_sid,))
            c.execute("DELETE FROM kline_adjusted_research WHERE stock_id = ? AND date > '2023-11-15'", (target_sid,))
            c.commit()
            c.close()

            db_early_resume.write_bytes(db_early_delist.read_bytes())
            c = sqlite3.connect(str(db_early_resume))
            c.executemany(
                "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                fut_k_rows,
            )
            c.executemany(
                "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
                fut_a_rows,
            )
            c.commit()
            c.close()

            for inc_adj in (False, True):
                kw = dict(
                    families=["breakout", "annual_high_proximity"],
                    include_screeners=False,
                    include_candidates=True,
                    include_market_view=True,
                    include_adjusted=inc_adj,
                )
                r_v0_b = run_walk_forward_calibration(db_v0_base, **kw)
                r_v0_d = run_walk_forward_calibration(db_v0_delist, **kw)
                v0_days = _assert_fold_2024_invariant(r_v0_b, r_v0_d, f"1d_vol0_adj={inc_adj}")

                r_sp_b = run_walk_forward_calibration(db_susp_base, **kw)
                r_sp_d = run_walk_forward_calibration(db_susp_delist, **kw)
                sp_days = _assert_fold_2024_invariant(r_sp_b, r_sp_d, f"3d_susp_adj={inc_adj}")
                # 3-day late-Dec suspension must exclude 2 more trailing 2023 dates than 1-day vol=0
                self.assertLess(sp_days, v0_days)

                r_ed = run_walk_forward_calibration(db_early_delist, **kw)
                r_er = run_walk_forward_calibration(db_early_resume, **kw)
                ed_days = _assert_fold_2024_invariant(r_ed, r_er, f"early_delist_vs_resume_adj={inc_adj}")
                # Already-delisted (>14d pre-cutoff) stock must NOT drop late-2023 training days of other stocks
                self.assertGreater(ed_days, v0_days)

    def test_pattern_rankings_cross_sectional_ic_no_double_counting(self) -> None:
        """pattern_rankings portfolio legs must pass score=None so IC/quintiles never double-count stocks."""
        from unittest.mock import patch

        captured_pat_cfgs: list[dict] = []
        orig_eval = so_mod._evaluate_screener_grid

        def _spy_eval(sid, *args, **kwargs):
            if sid == "pattern_rankings":
                cfgs = kwargs.get("grid_configs")
                if cfgs is None and len(args) >= 5:
                    cfgs = args[4]
                if cfgs:
                    captured_pat_cfgs.extend(cfgs)
            return orig_eval(sid, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pat_ic.db"
            _build_synthetic_db(db_path, n_stocks=14, n_days=140, start_date=date(2025, 3, 3), seed=27, sigma=0.028)
            with patch.object(so_mod, "_evaluate_screener_grid", side_effect=_spy_eval):
                rep = run_walk_forward_calibration(
                    db_path, families=["breakout"], include_screeners=True, include_candidates=False, include_market_view=False
                )

        self.assertGreater(len(captured_pat_cfgs), 0, msg="pattern_rankings grid_configs were not evaluated")
        total_portfolio_recs = 0
        total_ic_recs = 0
        for cfg in captured_pat_cfgs:
            seen_ic_pairs: set[tuple[str, str]] = set()
            for d_iso, st_id, _t_dir, sc, inc_p in cfg["records"]:
                if inc_p:
                    total_portfolio_recs += 1
                    self.assertIsNone(sc, msg="Portfolio leg in pattern_rankings must pass score=None to prevent IC duplication")
                if sc is not None:
                    total_ic_recs += 1
                    key = (d_iso, st_id)
                    self.assertNotIn(key, seen_ic_pairs, msg=f"Duplicate IC record for {key} in {cfg['config_id']}")
                    seen_ic_pairs.add(key)
        self.assertGreater(total_portfolio_recs, 0, msg="Non-vacuous check: expected real pattern portfolio picks")
        self.assertGreater(total_ic_recs, 0, msg="Non-vacuous check: expected real pattern IC records")
        self.assertIn("pattern_rankings", rep["screener_calibration"])

    def test_end_to_end_schema_and_all_five_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rich.db"
            _build_synthetic_db(
                db_path, n_stocks=10, n_days=780, start_date=date(2021, 1, 4),
                seed=99, include_multimodal=True, include_adjusted=True,
            )
            report = run_walk_forward_calibration(
                db_path, include_screeners=True, include_candidates=True, include_market_view=True, include_adjusted=True
            )

        # Strict allow_nan=False JSON validation
        raw_json = json.dumps(report, ensure_ascii=False, allow_nan=False)
        self.assertGreater(len(raw_json), 1000)

        self.assertEqual(report["schema_version"], "strategy-calibration-v1")
        self.assertTrue(report["database_unchanged"])
        self.assertEqual(report["database_sha256_before"], report["database_sha256_after"])

        # Multiple testing metadata
        mt = report["multiple_testing"]
        self.assertGreater(mt["total_trials"], 150)
        self.assertEqual(mt["fdr_alpha"], 0.10)
        self.assertGreater(mt["bonferroni_t_threshold"], 3.0)

        # Surface 1: all 9 Strategy Lab families with flat metrics
        self.assertEqual(len(report["before_after"]), 9)
        for item in report["before_after"]:
            self.assertIn(item["promotion_decision"], {"promote", "retain_baseline", "diagnostic_only"})
            for side in ("baseline", "calibrated"):
                for k in ("sample_count", "avg_return_pct", "avg_net_return_pct", "excess_return_pct", "profit_factor", "daily_t_stat", "stress_pass", "positive_years", "years_tested"):
                    self.assertIn(k, item[side])
            self.assertIn("neighbor_pass_ratio", item["plateau_stability"])
            self.assertIn("is_stable_plateau", item["plateau_stability"])

        # Surface 2: market_view_calibration
        mv = report["market_view_calibration"]
        self.assertEqual(mv["status"], "ready")
        self.assertIn("industry_relative_strength", mv["factor_diagnostics"])
        self.assertIn("spearman_rank_ic", mv["calibrated"])
        self.assertIn("by_horizon", mv["calibrated"])

        # Surface 3: all 12 screeners present
        self.assertEqual(set(report["screener_calibration"].keys()), set(SCREENER_STRATEGY_IDS))

        # Surface 4: all 6 predeclared candidates present
        self.assertEqual(len(report["candidate_strategies"]), 6)
        for cand in report["candidate_strategies"]:
            self.assertIn(cand["promotion_decision"], {"promote", "retain_baseline", "diagnostic_only"})
            self.assertIn("oos_metrics", cand)

        # Surface 5: ex_dividend_sensitivity
        self.assertTrue(report["ex_dividend_sensitivity"]["available"])
        self.assertGreater(report["ex_dividend_sensitivity"]["matched_rows"], 0)

    def test_screener_below_250_days_forces_diagnostic_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "short_sc.db"
            _build_synthetic_db(db_path, n_stocks=8, n_days=120, start_date=date(2025, 1, 2), seed=19, include_multimodal=True)
            report = run_walk_forward_calibration(
                db_path, families=["breakout"], include_screeners=True, include_candidates=False, include_market_view=False
            )
        for s_id, entry in report["screener_calibration"].items():
            self.assertLess(entry["evaluated_trading_days"], 250)
            self.assertIsNotNone(entry["sample_depth_warning"], msg=f"{s_id} missing sample_depth_warning")
            self.assertEqual(entry["promotion_decision"], "diagnostic_only", msg=f"{s_id} must be diagnostic_only")
            self.assertIn("sample_depth_below_250_trading_days", entry["reason_codes"])

    def test_candidate_zero_signals_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tiny.db"
            _build_synthetic_db(db_path, n_stocks=4, n_days=60, start_date=date(2025, 6, 2), seed=5)
            report = run_walk_forward_calibration(
                db_path, families=["annual_high_proximity"], include_screeners=False, include_candidates=True, include_market_view=False
            )
        json.dumps(report, allow_nan=False)
        for cand in report["candidate_strategies"]:
            self.assertEqual(cand["status"], "insufficient")
            self.assertEqual(cand["sample_count"], 0)
            self.assertEqual(cand["promotion_decision"], "diagnostic_only")

    def test_pure_random_walk_market_never_promotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rw.db"
            _build_synthetic_db(
                db_path, n_stocks=20, n_days=1250, start_date=date(2020, 1, 2),
                seed=777, drift=0.0, sigma=0.02,
            )
            report = run_walk_forward_calibration(
                db_path, include_screeners=False, include_candidates=True, include_market_view=True
            )
        for item in report["before_after"]:
            self.assertNotEqual(item["promotion_decision"], "promote", msg=f"Noise promoted {item['strategy_id']}")
        for cand in report["candidate_strategies"]:
            self.assertNotEqual(cand["promotion_decision"], "promote", msg=f"Noise promoted {cand['strategy_id']}")


# ---------------------------------------------------------------------------
# 4. Ex-Dividend Sensitivity Tests
# ---------------------------------------------------------------------------


class TestExDividendSensitivity(unittest.TestCase):
    def test_missing_and_empty_adjusted_table_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case A: table missing
            db_missing = Path(tmp) / "no_adj.db"
            _build_synthetic_db(db_missing, n_stocks=4, n_days=90, seed=1, include_adjusted=False)
            rep_a = run_walk_forward_calibration(
                db_missing, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False, include_adjusted=True
            )
            ex_a = rep_a["ex_dividend_sensitivity"]
            self.assertTrue(ex_a["requested"])
            self.assertFalse(ex_a["available"])
            self.assertEqual(ex_a["matched_rows"], 0)
            self.assertEqual(ex_a["dividend_events"], 0)
            self.assertIsNone(ex_a["benchmark_raw_vs_adjusted"])
            self.assertIsNone(ex_a["ex_dividend_gap_summary"])

            # Case B: table exists but empty
            db_empty = Path(tmp) / "empty_adj.db"
            _build_synthetic_db(db_empty, n_stocks=4, n_days=90, seed=1, include_adjusted=True)
            conn = sqlite3.connect(str(db_empty))
            conn.execute("DELETE FROM kline_adjusted_research")
            conn.commit()
            conn.close()
            rep_b = run_walk_forward_calibration(
                db_empty, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False, include_adjusted=True
            )
            ex_b = rep_b["ex_dividend_sensitivity"]
            self.assertTrue(ex_b["requested"])
            self.assertFalse(ex_b["available"])
            self.assertEqual(ex_b["matched_rows"], 0)
            self.assertEqual(ex_b["dividend_events"], 0)
            self.assertIsNone(ex_b["benchmark_raw_vs_adjusted"])
            self.assertIsNone(ex_b["ex_dividend_gap_summary"])

            # Case C: include_adjusted=False -> not_requested and benchmark_raw_vs_adjusted is None
            rep_c = run_walk_forward_calibration(
                db_empty, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False, include_adjusted=False
            )
            ex_c = rep_c["ex_dividend_sensitivity"]
            self.assertFalse(ex_c["requested"])
            self.assertFalse(ex_c["available"])
            self.assertEqual(ex_c["status"], "not_requested")
            self.assertIsNone(ex_c["benchmark_raw_vs_adjusted"])
            self.assertIsNone(ex_c["ex_dividend_gap_summary"])

    def test_phantom_stop_out_and_return_distortion(self) -> None:
        """Construct a clean breakout_base trade crossing an unquarantined -10% ex-dividend drop."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "exdiv.db"
            conn = sqlite3.connect(str(db_path))
            _init_minimal_schema(conn, include_adjusted=True)
            conn.execute(
                "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) VALUES ('2603', '長榮', '航運業', '2000-01-01', 'twse', '2026-01-01')"
            )
            days = _trading_days(date(2025, 1, 2), 110)
            # Bars 0..79: gentle uptrend 90 -> 100 so ma20_slope > 0, close > ma20
            # Bar 80: clean breakout_base signal (close=102 > prior60_high, volume_ratio >= 1.5)
            # Bar 81: t+1 entry at open=102.0 (raw stop at 6% = 95.88)
            # Bar 83: ex-dividend $10.0 -> raw open/close drops -10% to 91.8 (below 35% quarantine,
            #         triggers phantom gap_stop on raw OHLC, while adjusted total-return OHLC stays flat!)
            k_rows = []
            a_rows = []
            ex_div_idx = 83
            div_amt = 10.2
            adj_factor_pre = (102.0 - div_amt) / 102.0  # 0.90 (Yahoo total-return convention)

            for i, d_obj in enumerate(days):
                di = d_obj.isoformat()
                if i < 80:
                    c = 90.0 + (i / 79.0) * 10.0
                    o, h, l = c - 0.3, c + 0.4, c - 0.5
                    v = 1000
                elif i == 80:
                    # Breakout bar: above prior60_high (~100.4), volume_ratio=2.5
                    o, h, l, c = 100.5, 102.5, 100.2, 102.0
                    v = 2500
                elif i < ex_div_idx:
                    o, h, l, c = 102.0, 102.8, 101.5, 102.0
                    v = 1200
                else:
                    # Ex-dividend drop -10% raw (91.8), flat thereafter
                    o, h, l, c = 91.8, 92.5, 91.2, 92.2
                    v = 1200
                k_rows.append((di, "2603", o, h, l, c, v))
                if i < ex_div_idx:
                    a_rows.append(("2603", di, c * adj_factor_pre, 0.0, 1.0))
                elif i == ex_div_idx:
                    a_rows.append(("2603", di, c, div_amt, 1.0))
                else:
                    a_rows.append(("2603", di, c, 0.0, 1.0))

            conn.executemany(
                "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                k_rows,
            )
            conn.executemany(
                "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
                a_rows,
            )
            conn.commit()
            conn.close()

            report = run_walk_forward_calibration(
                db_path, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False, include_adjusted=True
            )

        ex = report["ex_dividend_sensitivity"]
        self.assertTrue(ex["available"])
        self.assertEqual(ex["dividend_events"], 1)
        gap_s = ex["ex_dividend_gap_summary"]
        self.assertGreaterEqual(gap_s["unquarantined_dividend_events"], 1)
        self.assertEqual(gap_s["quarantined_by_35pct_count"], 0)
        self.assertGreaterEqual(gap_s["severe_unquarantined_gaps_ge_5pct"], 1)
        self.assertIsNotNone(gap_s["avg_gap_distortion_pct"])
        self.assertEqual(gap_s["mean_gap_adjustment_pct"], gap_s["avg_gap_distortion_pct"])
        self.assertGreater(gap_s["mean_gap_adjustment_pct"], 5.0)
        self.assertIsInstance(ex["benchmark_raw_vs_adjusted"], dict)
        self.assertEqual(set(ex["benchmark_raw_vs_adjusted"].keys()), {"1d", "3d", "5d", "10d", "20d"})

        bk = ex["by_family"]["strategy_lab:breakout"]
        self.assertGreaterEqual(bk["matched_trade_count"], 1)
        self.assertGreaterEqual(bk["trades_crossing_dividend_count"], 1)
        self.assertGreaterEqual(bk["phantom_stop_outs_count"], 1)
        self.assertGreater(bk["return_delta_pct"], 5.0)

    def test_entry_bar_dividend_excluded_from_trades_crossing_dividend_count(self) -> None:
        """A dividend strictly on entry_i (t+1 open bar) occurs BEFORE entry and must NOT count as crossed."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "exdiv_entry_bar.db"
            conn = sqlite3.connect(str(db_path))
            _init_minimal_schema(conn, include_adjusted=True)
            conn.execute(
                "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) VALUES ('2603', '長榮', '航運業', '2000-01-01', 'twse', '2026-01-01')"
            )
            days = _trading_days(date(2025, 1, 2), 110)
            # Bar 80: breakout_base signal; Bar 81 = entry_i (t+1 open) carries the SOLE ex-dividend!
            # Bars 81..109 have constant adjusted factor = 1.0 (zero dividends on [entry_i + 1 .. prim_end - 1]).
            k_rows = []
            a_rows = []
            entry_div_idx = 81
            div_amt = 5.0
            adj_factor_pre = (102.0 - div_amt) / 102.0

            for i, d_obj in enumerate(days):
                di = d_obj.isoformat()
                if i < 80:
                    c = 90.0 + (i / 79.0) * 10.0
                    o, h, lo = c - 0.3, c + 0.4, c - 0.5
                    v = 1000
                elif i == 80:
                    o, h, lo, c = 100.5, 102.5, 100.2, 102.0
                    v = 2500
                else:
                    # Enters at open=97.0 post-dividend on bar 81 and trades steadily afterwards
                    o, h, lo, c = 97.0, 97.8, 96.5, 97.4
                    v = 1200
                k_rows.append((di, "2603", o, h, lo, c, v))
                if i < entry_div_idx:
                    a_rows.append(("2603", di, c * adj_factor_pre, 0.0, 1.0))
                elif i == entry_div_idx:
                    a_rows.append(("2603", di, c, div_amt, 1.0))
                else:
                    a_rows.append(("2603", di, c, 0.0, 1.0))

            conn.executemany(
                "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                k_rows,
            )
            conn.executemany(
                "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
                a_rows,
            )
            conn.commit()
            conn.close()

            report = run_walk_forward_calibration(
                db_path, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False, include_adjusted=True
            )

        ex = report["ex_dividend_sensitivity"]
        self.assertTrue(ex["available"])
        self.assertEqual(ex["dividend_events"], 1)
        bk = ex["by_family"]["strategy_lab:breakout"]
        self.assertGreaterEqual(bk["matched_trade_count"], 1)
        self.assertEqual(bk["trades_crossing_dividend_count"], 0)
        self.assertEqual(bk["phantom_stop_outs_count"], 0)
        self.assertAlmostEqual(bk["return_delta_pct"], 0.0, places=3)

    def test_benchmark_raw_vs_adjusted_parity_and_zero_dividend_guard(self) -> None:
        """ex_dividend_sensitivity['benchmark_raw_vs_adjusted'] must match strategy_regression.py exactly
        and must report 0.0 delta / None gap adjustment on a zero-dividend DB."""
        from backend.services.strategy_regression import run_full_strategy_regression

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Exact parity against strategy_regression.py on an adjusted DB with genuine -10.2% ex-dividend gaps
            db_div = Path(tmp) / "exdiv_parity.db"
            sids_div, days_div = _build_synthetic_db(db_div, n_stocks=6, n_days=140, seed=17, include_adjusted=True)
            exdiv_day_iso = days_div[70].isoformat()
            prev_day_iso = days_div[69].isoformat()
            conn_div = sqlite3.connect(str(db_div))
            for ex_sid in sids_div[:2]:
                prev_close = float(
                    conn_div.execute(
                        "SELECT close FROM kline_technical WHERE stock_id = ? AND date = ?",
                        (ex_sid, prev_day_iso),
                    ).fetchone()[0]
                )
                drop_factor = 0.898
                div_amt = round(prev_close * (1.0 - drop_factor), 4)
                # Raw OHLC drops 10.2% from ex-div day onward; pre-ex-div adj_close scales by drop_factor
                # so adjusted prices remain continuous across the ex-dividend date.
                conn_div.execute(
                    """
                    UPDATE kline_technical
                    SET open = ROUND(open * ?, 2),
                        high = ROUND(high * ?, 2),
                        low = ROUND(low * ?, 2),
                        close = ROUND(close * ?, 2)
                    WHERE stock_id = ? AND date >= ?
                    """,
                    (drop_factor, drop_factor, drop_factor, drop_factor, ex_sid, exdiv_day_iso),
                )
                conn_div.execute(
                    """
                    UPDATE kline_adjusted_research
                    SET adj_close = adj_close * ?
                    WHERE stock_id = ? AND date < ?
                    """,
                    (drop_factor, ex_sid, exdiv_day_iso),
                )
                conn_div.execute(
                    """
                    UPDATE kline_adjusted_research
                    SET adj_close = (
                        SELECT close FROM kline_technical
                        WHERE kline_technical.stock_id = kline_adjusted_research.stock_id
                          AND kline_technical.date = kline_adjusted_research.date
                    ),
                        dividend = CASE WHEN date = ? THEN ? ELSE 0.0 END
                    WHERE stock_id = ? AND date >= ?
                    """,
                    (exdiv_day_iso, div_amt, ex_sid, exdiv_day_iso),
                )
            conn_div.commit()
            conn_div.close()

            cal_rep = run_walk_forward_calibration(
                db_div,
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            reg_rep = run_full_strategy_regression(
                db_div,
                strategies=["strategy_lab:breakout"],
                horizons=(1, 3, 5, 10, 20),
                include_adjusted=True,
            )

            cal_ex = cal_rep["ex_dividend_sensitivity"]
            reg_adj = reg_rep["adjusted_comparison"]
            self.assertTrue(cal_ex["available"])
            self.assertEqual(cal_ex["dividend_events"], 2)
            self.assertIsNotNone(cal_ex["benchmark_raw_vs_adjusted"])
            self.assertEqual(
                cal_ex["benchmark_raw_vs_adjusted"],
                reg_adj["benchmark_raw_vs_adjusted"],
            )
            self.assertEqual(
                set(cal_ex["benchmark_raw_vs_adjusted"].keys()),
                {"1d", "3d", "5d", "10d", "20d"},
            )
            self.assertTrue(
                any(
                    (cal_ex["benchmark_raw_vs_adjusted"][hk]["delta_pct"] or 0.0) > 0.0
                    for hk in ("3d", "5d", "10d", "20d")
                ),
                f"Expected positive adjusted benchmark uplift on ex-dividend DB, got {cal_ex['benchmark_raw_vs_adjusted']}",
            )
            gap_s = cal_ex["ex_dividend_gap_summary"]
            self.assertEqual(gap_s["mean_gap_adjustment_pct"], gap_s["avg_gap_distortion_pct"])
            self.assertGreater(gap_s["mean_gap_adjustment_pct"], 0.0)

            # 2. Zero-dividend DB (adj_close == close, dividend == 0) -> 0.0 deltas and None gap adjustment
            db_nodiv = Path(tmp) / "zero_div.db"
            _build_synthetic_db(db_nodiv, n_stocks=6, n_days=120, seed=19, include_adjusted=False)
            conn = sqlite3.connect(str(db_nodiv))
            conn.execute(
                """
                CREATE TABLE kline_adjusted_research (
                    stock_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    adj_close REAL,
                    dividend REAL,
                    split_ratio REAL,
                    PRIMARY KEY (stock_id, date)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio)
                SELECT stock_id, date, close, 0.0, 1.0 FROM kline_technical
                """
            )
            conn.commit()
            conn.close()

            nodiv_rep = run_walk_forward_calibration(
                db_nodiv,
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            nodiv_ex = nodiv_rep["ex_dividend_sensitivity"]
            self.assertTrue(nodiv_ex["available"])
            self.assertEqual(nodiv_ex["dividend_events"], 0)
            self.assertIsNone(nodiv_ex["ex_dividend_gap_summary"]["avg_gap_distortion_pct"])
            self.assertIsNone(nodiv_ex["ex_dividend_gap_summary"]["mean_gap_adjustment_pct"])
            self.assertIsInstance(nodiv_ex["benchmark_raw_vs_adjusted"], dict)
            for hk in ("1d", "3d", "5d", "10d", "20d"):
                row = nodiv_ex["benchmark_raw_vs_adjusted"][hk]
                self.assertEqual(row["delta_pct"], 0.0, f"Expected 0.0 delta on zero-div DB for {hk}, got {row}")
                self.assertEqual(row["raw_avg_return_pct"], row["adjusted_avg_return_pct"])
            json.dumps(nodiv_rep, allow_nan=False)


# ---------------------------------------------------------------------------
# 5. Read-Only Tri-File SHA-256, CLI Guards, Fetcher Guards & AST Check
# ---------------------------------------------------------------------------


class TestReadOnlyAndCLIGuards(unittest.TestCase):
    def test_read_only_tri_file_sha256_journal_and_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for mode_name, wal in (("journal", False), ("wal", True)):
                db_path = Path(tmp) / f"ro_{mode_name}.db"
                _build_synthetic_db(db_path, n_stocks=5, n_days=120, seed=13, wal_mode=wal)
                before = _snapshot_sqlite_hashes(db_path)
                report = run_walk_forward_calibration(
                    db_path, families=["breakout"], include_screeners=False, include_candidates=False, include_market_view=False
                )
                after = _snapshot_sqlite_hashes(db_path)
                self.assertTrue(report["database_unchanged"])
                self.assertEqual(before["db"], after["db"])
                self.assertEqual(before["wal"], after["wal"])
                if not wal:
                    self.assertIsNone(after["wal"])
                    self.assertIsNone(after["shm"])

    def test_calibration_cli_success_and_errors(self) -> None:
        cli = REPO_ROOT / "scripts" / "run_strategy_calibration.py"
        env = dict(os.environ, SCHEDULER_ENABLED="false")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            out_dir = Path(tmp) / "out"
            _build_synthetic_db(db_path, n_stocks=6, n_days=300, seed=21)

            # Valid run
            proc = subprocess.run(
                [sys.executable, str(cli), "--database", str(db_path), "--output-dir", str(out_dir), "--families", "breakout,annual_high_proximity", "--skip-screeners", "--skip-candidates"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            json_p = out_dir / "calibration_report.json"
            md_p = out_dir / "calibration_report.md"
            self.assertTrue(json_p.is_file())
            self.assertTrue(md_p.is_file())
            parsed = json.loads(json_p.read_text(encoding="utf-8"))
            self.assertEqual(parsed["schema_version"], "strategy-calibration-v1")
            self.assertEqual(len(parsed["before_after"]), 2)
            self.assertIn("Walk-Forward Strategy Calibration", md_p.read_text(encoding="utf-8"))

            # Error cases: missing DB, unknown family, empty family, bad as-of
            for bad_args in (
                ["--database", str(Path(tmp) / "missing.db"), "--output-dir", str(out_dir)],
                ["--database", str(db_path), "--output-dir", str(out_dir), "--families", "nonexistent_family"],
                ["--database", str(db_path), "--output-dir", str(out_dir), "--families", " , "],
                ["--database", str(db_path), "--output-dir", str(out_dir), "--as-of", "2026-02-30"],
            ):
                err_p = subprocess.run(
                    [sys.executable, str(cli), *bad_args],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertNotEqual(err_p.returncode, 0, msg=f"Expected nonzero for {bad_args}")
                self.assertIn("Error:", err_p.stderr)

    def test_fetch_dataset_repo_db_symlink_relative_and_bounds(self) -> None:
        fetcher = REPO_ROOT / "scripts" / "fetch_research_dataset.py"
        repo_db = REPO_ROOT / "chip_strategy.db"
        repo_sha_before = hashlib.sha256(repo_db.read_bytes()).hexdigest()
        env = dict(os.environ, SCHEDULER_ENABLED="false")

        with tempfile.TemporaryDirectory() as tmp:
            sym_file = Path(tmp) / "link_to_repo.db"
            sym_file.symlink_to(repo_db)
            sym_dir = Path(tmp) / "link_to_repo_dir"
            sym_dir.symlink_to(REPO_ROOT)

            # All 4 repo-DB path vectors MUST fail without --allow-repo-db
            for target_arg in (
                str(repo_db),
                "scripts/../chip_strategy.db",
                str(sym_file),
                str(sym_dir / "chip_strategy.db"),
            ):
                p = subprocess.run(
                    [sys.executable, str(fetcher), "--output-db", target_arg],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, env=env, check=False,
                )
                self.assertNotEqual(p.returncode, 0, msg=f"Guard failed for {target_arg}")
                self.assertIn("chip_strategy.db", p.stderr)
                self.assertIn("--allow-repo-db", p.stderr)

            # Invalid numeric CLI bounds MUST fail before any network/DB activity
            scratch_db = str(Path(tmp) / "never_created.db")
            for bad_bound in (
                ["--output-db", scratch_db, "--max-stocks", "0"],
                ["--output-db", scratch_db, "--max-stocks", "-5"],
                ["--output-db", scratch_db, "--years", "0"],
                ["--output-db", scratch_db, "--years", "-2"],
                ["--output-db", scratch_db, "--inst-days", "-1"],
            ):
                p = subprocess.run(
                    [sys.executable, str(fetcher), *bad_bound],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, env=env, check=False,
                )
                self.assertNotEqual(p.returncode, 0, msg=f"Bounds guard failed for {bad_bound}")
                self.assertFalse(Path(scratch_db).exists())

        repo_sha_after = hashlib.sha256(repo_db.read_bytes()).hexdigest()
        self.assertEqual(repo_sha_before, repo_sha_after)

    def test_fetch_dataset_pure_helpers_tz_sanitize_indicators(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "fetch_research_dataset_mod", REPO_ROOT / "scripts" / "fetch_research_dataset.py"
        )
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        # 1. Asia/Taipei TZ conversion (1798074000 = 2026-12-24 09:00 +08:00 = 2026-12-23 17:00 PST!)
        self.assertEqual(mod.unix_ts_to_taipei_iso(1798074000), "2026-12-24")

        # 2. Suffix mapping
        self.assertEqual(mod.yahoo_symbols_for_stock("8358", "tpex"), ["8358.TWO", "8358.TW"])
        self.assertEqual(mod.yahoo_symbols_for_stock("2330", "twse"), ["2330.TW", "2330.TWO"])

        # 3. sanitize_adjusted_row validation
        good = mod.sanitize_adjusted_row("2603", "2026-06-17", 194.0, dividend=16.0, split_ratio=1.0)
        self.assertEqual(good, {"stock_id": "2603", "date": "2026-06-17", "adj_close": 194.0, "dividend": 16.0, "split_ratio": 1.0})
        for bad_adj in (None, True, 0.0, -5.0, float("nan"), float("inf"), "bad"):
            self.assertIsNone(mod.sanitize_adjusted_row("2330", "2026-12-24", bad_adj))
        san = mod.sanitize_adjusted_row("2330", "2026-12-24", 100.0, dividend=-2.0, split_ratio=0.0)
        self.assertEqual(san["dividend"], 0.0)
        self.assertEqual(san["split_ratio"], 1.0)
        san2 = mod.sanitize_adjusted_row("2330", "2026-12-24", 100.0, dividend=float("nan"), split_ratio=float("inf"))
        self.assertEqual(san2["dividend"], 0.0)
        self.assertEqual(san2["split_ratio"], 1.0)

        # 4. Paired spike sanitization drops isolated spike from both, preserves permanent step change
        k_rows = [
            {"date": "2025-01-02", "open": 100.0, "high": 102.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"date": "2025-01-03", "open": 160.0, "high": 165.0, "low": 158.0, "close": 160.0, "volume": 1000},  # isolated spike
            {"date": "2025-01-06", "open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 1000},
            {"date": "2025-01-07", "open": 250.0, "high": 255.0, "low": 248.0, "close": 252.0, "volume": 1000},  # permanent split/reduction
            {"date": "2025-01-08", "open": 251.0, "high": 256.0, "low": 249.0, "close": 253.0, "volume": 1000},
        ]
        a_rows = [{"stock_id": "2603", "date": r["date"], "adj_close": r["close"], "dividend": 0.0, "split_ratio": 1.0} for r in k_rows]
        kk, aa = mod.sanitize_yahoo_spikes_paired(k_rows, a_rows)
        self.assertEqual([r["date"] for r in kk], ["2025-01-02", "2025-01-06", "2025-01-07", "2025-01-08"])
        self.assertEqual([r["date"] for r in aa], [r["date"] for r in kk])

        # 5. Indicator parity against public_data_loader.py formulas (ddof=1 Bollinger, com=2 KD)
        days_30 = _trading_days(date(2025, 1, 2), 30)
        sample_rows = [
            {"date": d.isoformat(), "stock_id": "2330", "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i, "volume": 1000}
            for i, d in enumerate(days_30)
        ]
        ind_rows = mod.compute_kline_indicators(sample_rows)
        c_s = pd.Series([r["close"] for r in sample_rows], dtype="float64")
        ma20_ref = c_s.rolling(20).mean()
        std20_ref = c_s.rolling(20).std()  # ddof=1
        self.assertAlmostEqual(ind_rows[-1]["ma20"], float(ma20_ref.iloc[-1]), places=12)
        self.assertAlmostEqual(ind_rows[-1]["boll_upper"], float(ma20_ref.iloc[-1] + 2.0 * std20_ref.iloc[-1]), places=12)
        self.assertIsNotNone(ind_rows[-1]["kd_k"])
        self.assertIsNotNone(ind_rows[-1]["ma20_slope_pct"])

    def test_no_forbidden_third_party_imports(self) -> None:
        forbidden = {"scipy", "sklearn", "statsmodels", "pytest"}
        targets = [
            REPO_ROOT / "backend" / "services" / "strategy_optimizer.py",
            REPO_ROOT / "scripts" / "run_strategy_calibration.py",
            REPO_ROOT / "scripts" / "fetch_research_dataset.py",
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden, msg=f"Forbidden import {top} in {path}")
                        if path.name == "strategy_optimizer.py":
                            self.assertNotEqual(top, "scripts", msg="strategy_optimizer.py must not import scripts.*")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden, msg=f"Forbidden import {top} in {path}")
                    if path.name == "strategy_optimizer.py":
                        self.assertNotEqual(top, "scripts", msg="strategy_optimizer.py must not import scripts.*")


# ---------------------------------------------------------------------------
# 5b. Decoupled Stage 1 Streaming, Ctx Benchmark Parity & No-M1-Loader Guard
# ---------------------------------------------------------------------------


class TestDecoupledStage1StreamingAndBenchmarkParity(unittest.TestCase):
    def _build_parity_db(self, db_path: Path, *, low_vol_only: bool = False) -> tuple[date, list[str]]:
        conn = sqlite3.connect(str(db_path))
        _init_minimal_schema(conn, include_adjusted=True)
        days = _trading_days(date(2024, 1, 2), 90)
        day_isos = [d.isoformat() for d in days]
        eq_sids = ["2001", "2002", "2003", "2004", "2005", "2006"]
        etf_sids = ["0050", "0056"]

        conn.executemany(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(s, f"股{s}", "半導體業", "2010-01-01", "twse", "2025-01-01") for s in eq_sids],
        )
        conn.executemany(
            "INSERT INTO etf_basic (etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at) "
            "VALUES (?, ?, ?, 'Test', 'equity', 1, 1, '2015-01-01', 1000000, '2025-01-01')",
            [(e, f"ETF{e}", f"ETF {e}") for e in etf_sids],
        )

        rng = np.random.default_rng(314)
        k_rows: list[tuple] = []
        a_rows: list[tuple] = []
        for sid in eq_sids + etf_sids:
            px = 100.0
            for t, di in enumerate(day_isos):
                if sid == "2001" and t == 40:
                    # Unquarantined -12% ex-dividend drop (adjusted total-return smooth)
                    o = px * 0.88
                    c = o * 1.005
                    h = c * 1.01
                    lo = o * 0.995
                elif sid == "2002" and t == 45:
                    # 2-for-1 split (-50% raw jump > 35% quarantine, continuous when adjusted!)
                    o = px * 0.50
                    c = o * 1.01
                    h = c * 1.01
                    lo = o * 0.99
                elif sid == "2004" and t == 30:
                    # Limit-up locked open bar (open >= prev_close * 1.095, high == low)
                    o = h = lo = c = round(px * 1.099, 2)
                else:
                    r = float(rng.normal(0.0005, 0.014))
                    o = px * (1.0 + float(rng.normal(0.0, 0.003)))
                    c = max(5.0, px * (1.0 + r))
                    h = max(o, c) * 1.008
                    lo = min(o, c) * 0.992
                if low_vol_only:
                    vol = 120
                elif sid == "2005" and t % 3 == 0:
                    vol = 200  # below 500 liquid threshold
                else:
                    vol = 1500
                k_rows.append((di, sid, round(o, 4), round(h, 4), round(lo, 4), round(c, 4), vol))

                # Adjusted prices:
                # - 2001: pre-t=40 scaled by 0.88 (ex-dividend)
                # - 2002: pre-t=45 scaled by 0.50 (2:1 split removes >35% raw quarantine!)
                # - 2003: PARTIAL coverage (omit t=10 -> MUST NOT splice, must fall back to raw!)
                # - others: complete coverage (factor 1.0)
                if sid == "2003" and t == 10:
                    px = c
                    continue
                if sid == "2001" and t < 40:
                    adj_c, dv, sp = round(c, 4) * 0.88, 0.0, 1.0
                elif sid == "2001" and t == 40:
                    adj_c, dv, sp = round(c, 4), 12.0, 1.0
                elif sid == "2002" and t < 45:
                    adj_c, dv, sp = round(c, 4) * 0.50, 0.0, 1.0
                elif sid == "2002" and t == 45:
                    adj_c, dv, sp = round(c, 4), 0.0, 2.0
                else:
                    adj_c, dv, sp = round(c, 4), 0.0, 1.0
                a_rows.append((sid, di, adj_c, dv, sp))
                px = c

        conn.executemany(
            "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            k_rows,
        )
        conn.executemany(
            "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
            a_rows,
        )
        conn.commit()
        conn.close()
        return days[-1], day_isos

    def test_ctx_benchmark_and_streamed_adjusted_bit_exact_parity_vs_m1(self) -> None:
        from sqlalchemy.orm import Session
        from backend.services.strategy_regression import (
            WARMUP_CALENDAR_DAYS,
            _inspect_schema,
            _load_kline_and_price_index,
            compute_equal_weight_benchmark,
            create_read_only_engine,
        )

        with tempfile.TemporaryDirectory() as tmp:
            for low_vol in (False, True):
                db_path = Path(tmp) / f"parity_lv{int(low_vol)}.db"
                as_of_d, _ = self._build_parity_db(db_path, low_vol_only=low_vol)
                load_start_iso = (as_of_d - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)).isoformat()

                engine = create_read_only_engine(db_path)
                try:
                    with Session(engine) as db:
                        tables, cols = _inspect_schema(db)
                        for inc_adj in (False, True):
                            # M1 reference
                            m1_pi, _, m1_eq_sids, m1_meta = _load_kline_and_price_index(
                                db, tables, cols, as_of=as_of_d, start_date=None, include_adjusted=inc_adj
                            )
                            m1_use_adj = bool(inc_adj and m1_meta.get("available"))
                            m1_bdict, m1_daily = compute_equal_weight_benchmark(
                                m1_pi,
                                m1_eq_sids,
                                eval_start_iso=None,
                                eval_end_iso=as_of_d.isoformat(),
                                horizons=so_mod.CALIBRATION_HORIZONS,
                                use_adjusted=m1_use_adj,
                            )

                            # Streamed price_index path
                            eq_sids_sb = so_mod._load_equity_sids_from_stock_basic(db, tables)
                            st_pi, st_eq_sids, st_use_adj_pi = so_mod._stream_price_index(
                                db, tables, cols, as_of_d=as_of_d, equity_sids=eq_sids_sb, include_adjusted=inc_adj
                            )
                            self.assertEqual(st_eq_sids, m1_eq_sids)
                            self.assertEqual(st_use_adj_pi, m1_use_adj)
                            if inc_adj:
                                # Partial-coverage stock 2003 MUST NOT splice!
                                self.assertFalse(st_pi.get("2003").adjusted_applied)
                                self.assertFalse(m1_pi.get("2003").adjusted_applied)
                                self.assertTrue(st_pi.get("2001").adjusted_applied)
                                self.assertTrue(st_pi.get("2002").adjusted_applied)
                            st_bdict, st_daily = compute_equal_weight_benchmark(
                                st_pi,
                                st_eq_sids,
                                eval_start_iso=None,
                                eval_end_iso=as_of_d.isoformat(),
                                horizons=so_mod.CALIBRATION_HORIZONS,
                                use_adjusted=st_use_adj_pi,
                            )
                            self.assertEqual(st_bdict, m1_bdict)

                            # Decoupled ctx-only path (no price_index!)
                            eq_df, eq_sids_c = so_mod._stream_equity_raw_df(
                                db, tables, as_of_d=as_of_d, equity_sids=eq_sids_sb
                            )
                            feat, _ = strategy_lab.build_kline_features(eq_df, as_of=as_of_d)
                            ctx = build_kline_context(feat, None, daily_bench_by_h=None, use_adjusted=False)
                            ctx_use_adj = (
                                so_mod._apply_streamed_adjusted_to_ctx(
                                    db, tables, cols, ctx, load_start_iso=load_start_iso, as_of_d=as_of_d
                                )
                                if inc_adj
                                else False
                            )
                            self.assertEqual(ctx_use_adj, m1_use_adj)
                            if inc_adj:
                                # Verify 2003 partial coverage falls back strictly to raw (zero splicing)
                                sc_2003 = ctx.unique_stocks.index("2003")
                                m_2003 = ctx.stock_codes == sc_2003
                                np.testing.assert_array_equal(ctx.eval_close[m_2003], ctx.raw_close[m_2003])
                                np.testing.assert_array_equal(ctx.eval_seg[m_2003], ctx.raw_seg[m_2003])
                                # Verify 2002 adjusted split removes >35% raw discontinuity identically to M1
                                sc_2002 = ctx.unique_stocks.index("2002")
                                m_2002 = ctx.stock_codes == sc_2002
                                ser_2002 = m1_pi.get("2002")
                                np.testing.assert_allclose(ctx.eval_close[m_2002], ser_2002.eval_closes, rtol=0, atol=1e-12)
                                np.testing.assert_array_equal(ctx.eval_disc[m_2002], ser_2002.eval_discontinuity)
                                np.testing.assert_array_equal(ctx.eval_seg[m_2002], ser_2002.eval_segment_id)

                            ctx_bdict, ctx_daily = so_mod.compute_equal_weight_benchmark_from_ctx(
                                ctx,
                                eval_start_iso=None,
                                eval_end_iso=as_of_d.isoformat(),
                                horizons=so_mod.CALIBRATION_HORIZONS,
                                use_adjusted=ctx_use_adj,
                            )
                            self.assertEqual(ctx_bdict, m1_bdict)
                            for h in so_mod.CALIBRATION_HORIZONS:
                                self.assertEqual(set(ctx_daily[h].keys()), set(m1_daily[h].keys()))
                                self.assertEqual(set(st_daily[h].keys()), set(m1_daily[h].keys()))
                                for d_s, v_m1 in m1_daily[h].items():
                                    self.assertAlmostEqual(ctx_daily[h][d_s], v_m1, places=12)
                                    self.assertAlmostEqual(st_daily[h][d_s], v_m1, places=12)
                finally:
                    engine.dispose()

            # Degenerate empty and single-day ctx benchmark parity vs M1
            empty_ctx = build_kline_context(pd.DataFrame())
            eb, ed = so_mod.compute_equal_weight_benchmark_from_ctx(empty_ctx, horizons=(1, 5))
            self.assertEqual(eb["horizons"]["1d"]["date_count"], 0)
            self.assertIsNone(eb["horizons"]["1d"]["close_to_close_pct"])
            self.assertEqual(ed, {1: {}, 5: {}})

            one_df = pd.DataFrame({
                "stock_id": ["2330"], "date": [pd.Timestamp("2025-01-02")],
                "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [1000.0],
            })
            f1, _ = strategy_lab.build_kline_features(one_df, as_of=date(2025, 1, 2))
            c1 = build_kline_context(f1)
            b1, d1 = so_mod.compute_equal_weight_benchmark_from_ctx(c1, horizons=(1, 5))
            self.assertEqual(b1["horizons"]["1d"]["date_count"], 0)
            self.assertEqual(d1, {1: {}, 5: {}})

    def test_include_screeners_true_vs_false_parity_and_all_12_screeners_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "parity_sc.db"
            sids, days = _build_synthetic_db(
                db_path,
                n_stocks=10,
                n_days=760,
                start_date=date(2022, 1, 3),
                seed=77,
                include_multimodal=True,
                include_adjusted=True,
            )
            # Inject an ex-dividend drop on first stock and partial adjusted coverage on last stock
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "DELETE FROM kline_adjusted_research WHERE stock_id = ? AND date = ?",
                (sids[-1], days[50].isoformat()),
            )
            conn.commit()
            conn.close()

            for inc_adj in (False, True):
                rep_t = run_walk_forward_calibration(
                    db_path,
                    families=["breakout", "annual_high_proximity"],
                    include_screeners=True,
                    include_candidates=True,
                    include_market_view=True,
                    include_adjusted=inc_adj,
                )
                rep_f = run_walk_forward_calibration(
                    db_path,
                    families=["breakout", "annual_high_proximity"],
                    include_screeners=False,
                    include_candidates=True,
                    include_market_view=True,
                    include_adjusted=inc_adj,
                )
                # All 12 screeners present & etf_recommendations intact when include_screeners=True
                self.assertEqual(set(rep_t["screener_calibration"].keys()), set(SCREENER_STRATEGY_IDS))
                self.assertEqual(rep_f["screener_calibration"], {})
                etf_entry = rep_t["screener_calibration"]["etf_recommendations"]
                self.assertGreater(etf_entry["evaluated_trading_days"], 0)
                self.assertIn(etf_entry["status"], {"ready", "insufficient"})

                # Exact parity of all non-M-dependent fields across before_after, candidates, market_view, ex_div
                self.assertEqual(rep_t["ex_dividend_sensitivity"], rep_f["ex_dividend_sensitivity"])
                for k in ("status", "factor_diagnostics", "baseline_weights", "calibrated_weights", "baseline", "calibrated", "delta", "selections_by_year", "two_sided_p_value"):
                    self.assertEqual(rep_t["market_view_calibration"][k], rep_f["market_view_calibration"][k], msg=f"mv mismatch on {k} (adj={inc_adj})")
                for bt, bf in zip(rep_t["before_after"], rep_f["before_after"]):
                    for k in ("strategy_id", "baseline", "calibrated", "calibrated_params", "delta", "selections_by_year", "plateau_stability", "two_sided_p_value"):
                        self.assertEqual(bt[k], bf[k], msg=f"family {bt['strategy_id']} mismatch on {k} (adj={inc_adj})")
                for ct, cf in zip(rep_t["candidate_strategies"], rep_f["candidate_strategies"]):
                    for k in ("strategy_id", "oos_metrics", "calibrated_params", "selections_by_year", "plateau_stability", "two_sided_p_value"):
                        self.assertEqual(ct[k], cf[k], msg=f"cand {ct['strategy_id']} mismatch on {k} (adj={inc_adj})")

    def test_never_imports_or_calls_m1_monolithic_loaders(self) -> None:
        from unittest import mock
        from backend.services import strategy_regression as sr_mod

        # 1. Static AST verification: forbidden M1 monolithic loader names never appear in strategy_optimizer.py
        src_path = REPO_ROOT / "backend" / "services" / "strategy_optimizer.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        forbidden_syms = {"_load_kline_and_price_index", "_load_adjusted_research_map"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.assertNotIn(alias.name, forbidden_syms)
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, forbidden_syms)
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, forbidden_syms)

        # 2. Runtime guard across ALL 4 modes
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "no_m1_loader.db"
            _build_synthetic_db(
                db_path, n_stocks=6, n_days=160, start_date=date(2024, 1, 2),
                seed=19, include_multimodal=True, include_adjusted=True,
            )

            def _forbid(*args, **kwargs):
                raise AssertionError("strategy_optimizer must NEVER call M1 monolithic loaders")

            with mock.patch.object(sr_mod, "_load_kline_and_price_index", side_effect=_forbid), \
                 mock.patch.object(sr_mod, "_load_adjusted_research_map", side_effect=_forbid):
                for inc_sc in (False, True):
                    for inc_adj in (False, True):
                        rep = run_walk_forward_calibration(
                            db_path,
                            families=["breakout"],
                            include_screeners=inc_sc,
                            include_candidates=False,
                            include_market_view=False,
                            include_adjusted=inc_adj,
                        )
                        self.assertTrue(rep["database_unchanged"])

    def test_out_of_bounds_ns_date_2262_06_01_safely_ignored(self) -> None:
        """Dates outside safe datetime64[ns] -> datetime64[D] bounds [1677-09-23, 2262-04-10] must be ignored cleanly
        during DB loading & as_of auto-resolution, and rejected with ValueError (never OverflowError) when passed as as_of."""
        # 1. Exact safe ordinal bounds & _parse_cached_kline_date boundary checks
        self.assertEqual(so_mod._MIN_NS_ORDINAL, 612413)
        self.assertEqual(so_mod._MIN_NS_ORDINAL, date(1677, 9, 23).toordinal())
        self.assertEqual(so_mod._MAX_NS_ORDINAL, 825913)
        self.assertEqual(so_mod._MAX_NS_ORDINAL, date(2262, 4, 10).toordinal())

        for bad_d in ("1677-09-22", "1677-09-21", "2262-04-11", "2262-06-01", "2262-06-01 00:00:00", "9999-12-31", "0001-01-01"):
            self.assertIsNone(so_mod._parse_cached_kline_date(bad_d, {}), msg=f"Expected OOB rejection for {bad_d}")
        for ok_d in ("1677-09-23", "2262-04-10"):
            self.assertIsNotNone(so_mod._parse_cached_kline_date(ok_d, {}), msg=f"Expected boundary acceptance for {ok_d}")

        def _start_date_ending_on(end_d: date, n_days: int) -> date:
            cur = end_d
            rem = n_days - 1
            while rem > 0:
                cur -= timedelta(days=1)
                if cur.weekday() < 5:
                    rem -= 1
            return cur

        def _inject_oob_rows(db_path: Path, sid: str, oob_dates: list[str]) -> None:
            conn = sqlite3.connect(str(db_path))
            conn.executemany(
                "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(d_s, sid, 100.0, 101.0, 99.0, 100.5, 1000) for d_s in oob_dates],
            )
            conn.executemany(
                "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?, ?, ?, ?, ?)",
                [(sid, d_s, 100.5, 0.0, 1.0) for d_s in oob_dates],
            )
            conn.commit()
            conn.close()

        with tempfile.TemporaryDirectory() as tmp:
            # 2. Modern 2021..2024 DB + injected {2262-06-01, 2262-04-11, 1677-09-22, 1677-09-21} with as_of=None
            db_clean = Path(tmp) / "oob_modern_clean.db"
            db_oob = Path(tmp) / "oob_modern_dirty.db"
            sids, modern_days = _build_synthetic_db(
                db_clean,
                n_stocks=6,
                n_days=800,
                start_date=date(2021, 1, 4),
                seed=29,
                include_multimodal=False,
                include_adjusted=True,
            )
            db_oob.write_bytes(db_clean.read_bytes())
            _inject_oob_rows(db_oob, sids[0], ["2262-06-01", "2262-04-11", "1677-09-22", "1677-09-21"])

            modern_kw = dict(
                families=["breakout"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=True,
                include_adjusted=True,
            )
            rep_clean = run_walk_forward_calibration(db_clean, **modern_kw)
            rep_oob_no_asof = run_walk_forward_calibration(db_oob, **modern_kw)
            self.assertEqual(rep_clean["as_of"], modern_days[-1].isoformat())
            self.assertEqual(rep_oob_no_asof["as_of"], rep_clean["as_of"])
            self.assertGreater(rep_clean["before_after"][0]["baseline"]["sample_count"], 0)
            self.assertEqual(rep_clean["market_view_calibration"]["status"], "ready")
            self.assertEqual(rep_clean["ex_dividend_sensitivity"]["status"], "applied")
            self.assertEqual(rep_oob_no_asof["before_after"], rep_clean["before_after"])
            self.assertEqual(rep_oob_no_asof["market_view_calibration"], rep_clean["market_view_calibration"])
            self.assertEqual(rep_oob_no_asof["ex_dividend_sensitivity"], rep_clean["ex_dividend_sensitivity"])
            self.assertEqual(rep_oob_no_asof["screener_calibration"], rep_clean["screener_calibration"])
            self.assertTrue(rep_oob_no_asof["database_unchanged"])
            json.dumps(rep_oob_no_asof, allow_nan=False)

            rep_oob_explicit = run_walk_forward_calibration(
                db_oob,
                as_of="2024-12-31",
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            self.assertEqual(rep_oob_explicit["as_of"], "2024-12-31")
            self.assertTrue(rep_oob_explicit["database_unchanged"])

            # 3. Boundary-valid 2262-04-10 DB + injected {2262-06-01, 2262-04-11, 1677-09-22} with as_of=None
            db_2262_clean = Path(tmp) / "oob_2262_clean.db"
            db_2262_oob = Path(tmp) / "oob_2262_dirty.db"
            sids_2262, days_2262 = _build_synthetic_db(
                db_2262_clean,
                n_stocks=6,
                n_days=600,
                start_date=_start_date_ending_on(date(2262, 4, 10), 600),
                seed=31,
                include_adjusted=True,
            )
            self.assertEqual(days_2262[-1], date(2262, 4, 10))
            db_2262_oob.write_bytes(db_2262_clean.read_bytes())
            _inject_oob_rows(db_2262_oob, sids_2262[0], ["2262-06-01", "2262-04-11", "1677-09-22"])

            boundary_kw = dict(
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=True,
                include_adjusted=True,
            )
            rep_2262_clean = run_walk_forward_calibration(db_2262_clean, **boundary_kw)
            rep_2262_oob = run_walk_forward_calibration(db_2262_oob, **boundary_kw)
            self.assertEqual(rep_2262_clean["as_of"], "2262-04-10")
            self.assertEqual(rep_2262_oob["as_of"], "2262-04-10")
            self.assertEqual(rep_2262_clean["ex_dividend_sensitivity"]["status"], "applied")
            self.assertEqual(rep_2262_oob["before_after"], rep_2262_clean["before_after"])
            self.assertEqual(rep_2262_oob["market_view_calibration"], rep_2262_clean["market_view_calibration"])
            self.assertEqual(rep_2262_oob["ex_dividend_sensitivity"], rep_2262_clean["ex_dividend_sensitivity"])
            self.assertTrue(rep_2262_oob["database_unchanged"])
            json.dumps(rep_2262_oob, allow_nan=False)

            # 4. Boundary-valid 1677-09-23 DB + injected {1677-09-22, 1677-09-21} with as_of=None & explicit as_of="1677-09-23"
            db_1677_clean = Path(tmp) / "oob_1677_clean.db"
            db_1677_oob = Path(tmp) / "oob_1677_dirty.db"
            sids_1677, days_1677 = _build_synthetic_db(
                db_1677_clean,
                n_stocks=6,
                n_days=80,
                start_date=date(1677, 9, 23),
                seed=37,
                include_adjusted=True,
            )
            self.assertEqual(days_1677[0], date(1677, 9, 23))
            db_1677_oob.write_bytes(db_1677_clean.read_bytes())
            _inject_oob_rows(db_1677_oob, sids_1677[0], ["1677-09-22", "1677-09-21"])

            rep_1677_clean = run_walk_forward_calibration(db_1677_clean, **boundary_kw)
            rep_1677_oob = run_walk_forward_calibration(db_1677_oob, **boundary_kw)
            self.assertEqual(rep_1677_clean["as_of"], days_1677[-1].isoformat())
            self.assertEqual(rep_1677_oob["as_of"], rep_1677_clean["as_of"])
            self.assertGreaterEqual(rep_1677_oob["as_of"], "1677-09-23")
            self.assertEqual(rep_1677_oob["before_after"], rep_1677_clean["before_after"])
            self.assertEqual(rep_1677_oob["market_view_calibration"], rep_1677_clean["market_view_calibration"])
            self.assertEqual(rep_1677_oob["ex_dividend_sensitivity"], rep_1677_clean["ex_dividend_sensitivity"])
            self.assertTrue(rep_1677_oob["database_unchanged"])
            json.dumps(rep_1677_oob, allow_nan=False)

            rep_1677_exact = run_walk_forward_calibration(db_1677_oob, as_of="1677-09-23", **boundary_kw)
            self.assertEqual(rep_1677_exact["as_of"], "1677-09-23")
            self.assertTrue(rep_1677_exact["database_unchanged"])
            json.dumps(rep_1677_exact, allow_nan=False)

            # 5. OOB-only DB ({2262-06-01, 2262-04-11, 1677-09-22}) with as_of=None -> resolves as_of=None cleanly
            db_only_oob = Path(tmp) / "oob_only.db"
            conn_only = sqlite3.connect(str(db_only_oob))
            _init_minimal_schema(conn_only, include_adjusted=True)
            conn_only.execute(
                "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("2001", "測試股2001", "半導體業", "2010-01-01", "twse", "2026-01-01"),
            )
            conn_only.commit()
            conn_only.close()
            _inject_oob_rows(db_only_oob, "2001", ["2262-06-01", "2262-04-11", "1677-09-22"])

            rep_only_oob = run_walk_forward_calibration(db_only_oob, **boundary_kw)
            self.assertIsNone(rep_only_oob["as_of"])
            self.assertTrue(rep_only_oob["database_unchanged"])
            json.dumps(rep_only_oob, allow_nan=False)

            # 6. Explicit out-of-bounds as_of raises ValueError (NEVER OverflowError) via API & clean rc=1 via CLI
            for bad_as_of in ("2262-06-01", "2262-04-11", "1677-09-22", "0001-01-01"):
                with self.assertRaises(ValueError, msg=f"Expected ValueError for explicit as_of={bad_as_of}"):
                    run_walk_forward_calibration(db_2262_clean, as_of=bad_as_of, **boundary_kw)

            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "run_strategy_calibration.py"),
                    "--database",
                    str(db_2262_clean),
                    "--output-dir",
                    str(Path(tmp) / "cli_oob_out"),
                    "--as-of",
                    "2262-06-01",
                    "--families",
                    "breakout",
                    "--skip-screeners",
                    "--skip-candidates",
                ],
                env={**os.environ, "SCHEDULER_ENABLED": "false"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_proc.returncode, 1)
            self.assertIn("Error:", cli_proc.stderr)
            self.assertNotIn("OverflowError", cli_proc.stderr)


# ---------------------------------------------------------------------------
# 6. Performance Budget Test (25 stocks x 6.5 years <= 30s)
# ---------------------------------------------------------------------------


class TestPerformanceBudget(unittest.TestCase):
    def test_25_stocks_6_5_years_under_30s(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "perf_25x6_5y.db"
            _build_synthetic_db(
                db_path, n_stocks=25, n_days=1625, start_date=date(2019, 1, 2),
                seed=55, include_multimodal=True, include_adjusted=True,
            )
            t0 = time.monotonic()
            report = run_walk_forward_calibration(
                db_path, include_screeners=True, include_candidates=True, include_market_view=True, include_adjusted=True
            )
            elapsed = time.monotonic() - t0

        self.assertLessEqual(elapsed, 30.0, msg=f"25x6.5y calibration took {elapsed:.2f}s (> 30s budget)")
        self.assertTrue(report["database_unchanged"])
        json.dumps(report, allow_nan=False)

    def test_metric_pf_passes_bool_and_exact_100_parity_and_fetch_sidecar_guard(self) -> None:
        import importlib.util

        self.assertTrue(so_mod._metric_pf_passes({"profit_factor": None, "win_rate_pct": 100.0}))
        self.assertFalse(so_mod._metric_pf_passes({"profit_factor": None, "win_rate_pct": 99.99}))
        self.assertFalse(so_mod._metric_pf_passes({"profit_factor": None, "win_rate_pct": 101.0}))
        self.assertFalse(so_mod._metric_pf_passes({"profit_factor": False, "win_rate_pct": 100.0}))
        self.assertFalse(so_mod._metric_pf_passes({"profit_factor": True, "win_rate_pct": 100.0}))
        self.assertFalse(so_mod._metric_pf_passes({"profit_factor": float("nan"), "win_rate_pct": 100.0}))
        self.assertTrue(so_mod._metric_pf_passes({"profit_factor": 1.05, "win_rate_pct": 50.0}))

        spec = importlib.util.spec_from_file_location(
            "fetch_research_dataset_guard_mod", REPO_ROOT / "scripts" / "fetch_research_dataset.py"
        )
        fmod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(fmod)
        for suffix in ("-wal", "-shm", "-journal"):
            with self.assertRaises(PermissionError):
                fmod._guard_output_db_path(str(REPO_ROOT / f"chip_strategy.db{suffix}"), allow_repo_db=False)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                fmod._guard_output_db_path(tmp, allow_repo_db=False)

    def test_evaluate_screener_grid_252d_single_year_and_249_vs_250_two_year_boundary(self) -> None:
        from backend.services.strategy_regression import ForwardPriceIndex, StockPriceSeries

        def _make_price_index(days: list[date], sids: list[str]) -> ForwardPriceIndex:
            d_isos = [d.isoformat() for d in days]
            ords = np.asarray([d.toordinal() for d in days], dtype=np.int32)
            n = len(days)
            series_map = {}
            for s_i, sid in enumerate(sids):
                # Steady upward prices for first half, flat for second half so configs beat benchmark
                growth = 1.006 if s_i < len(sids) // 2 else 1.0
                px = np.asarray([100.0 * (growth ** i) for i in range(n)], dtype=np.float64)
                disc = np.zeros(n, dtype=bool)
                seg = np.zeros(n, dtype=np.int32)
                series_map[sid] = StockPriceSeries(
                    stock_id=sid,
                    dates=d_isos,
                    date_to_idx={di: idx for idx, di in enumerate(d_isos)},
                    date_ordinals=ords,
                    opens=px,
                    highs=px * 1.005,
                    lows=px * 0.995,
                    closes=px,
                    volumes=np.full(n, 2000.0),
                    eval_opens=px,
                    eval_highs=px * 1.005,
                    eval_lows=px * 0.995,
                    eval_closes=px,
                    discontinuity=disc,
                    segment_id=seg,
                    eval_discontinuity=disc,
                    eval_segment_id=seg,
                    adjusted_applied=False,
                )
            return ForwardPriceIndex(series_map)

        # 1. C2-G1: 252 single-year trading days -> split_sample, years_tested=1, require_two_years=True forces diagnostic_only!
        days_1yr = _trading_days(date(2024, 1, 2), 258)
        eval_1yr = days_1yr[:252]
        pidx_1yr = _make_price_index(days_1yr, ["2330", "2317"])
        recs_base = [(d.isoformat(), "2317", "long", 50.0, True) for d in eval_1yr]
        recs_cal = [(d.isoformat(), "2330", "long", 90.0, True) for d in eval_1yr]
        cfgs_1yr = [
            {"config_id": "base", "coord": (0,), "params": {"p": 0}, "records": recs_base},
            {"config_id": "cal", "coord": (1,), "params": {"p": 1}, "records": recs_cal},
        ]
        bench_1yr = {5: {d.isoformat(): 0.1 for d in days_1yr}}
        entry_1yr, _, _ = so_mod._evaluate_screener_grid(
            "rising_storm",
            primary_horizon=5,
            eval_dates=eval_1yr,
            total_window_dates=len(eval_1yr),
            sampling_stride=1,
            grid_configs=cfgs_1yr,
            price_index=pidx_1yr,
            daily_bench_by_h=bench_1yr,
            use_adjusted=False,
            pit_caveats=[],
        )
        self.assertEqual(entry_1yr["evaluated_trading_days"], 252)
        self.assertEqual(entry_1yr["evaluated_dates"], 252)
        self.assertEqual(entry_1yr["evaluation_mode"], "split_sample")
        self.assertEqual(entry_1yr["calibrated"]["years_tested"], 1)
        dec_1yr, reasons_1yr = so_mod.evaluate_promotion_gate(
            entry_1yr["calibrated"],
            baseline_metrics=entry_1yr["baseline"],
            direction=entry_1yr["direction"],
            fdr_q_value=0.001,
            deflated_sharpe_prob=0.95,
            plateau_stability={"is_stable_plateau": True, "neighbor_pass_ratio": 1.0},
            evaluated_trading_days=entry_1yr["evaluated_trading_days"],
            require_250_days=True,
            require_two_years=True,
        )
        self.assertEqual(dec_1yr, "diagnostic_only")
        self.assertIn("oos_years_insufficient", reasons_1yr)

        # 2. C2-G7: 249 vs 250 two-year trading days -> split_sample+warning vs walk_forward+no warning
        days_2yr = _trading_days(date(2024, 6, 3), 260)
        pidx_2yr = _make_price_index(days_2yr, ["2330", "2317"])
        bench_2yr = {5: {d.isoformat(): 0.1 for d in days_2yr}}
        for n_eval, exp_mode, has_warn in ((249, "split_sample", True), (250, "walk_forward", False)):
            ev = days_2yr[:n_eval]
            cfgs = [
                {"config_id": "base", "coord": (0,), "params": {"p": 0}, "records": [(d.isoformat(), "2317", "long", 50.0, True) for d in ev]},
                {"config_id": "cal", "coord": (1,), "params": {"p": 1}, "records": [(d.isoformat(), "2330", "long", 90.0, True) for d in ev]},
            ]
            ent, _, _ = so_mod._evaluate_screener_grid(
                "rising_storm",
                primary_horizon=5,
                eval_dates=ev,
                total_window_dates=n_eval,
                sampling_stride=1,
                grid_configs=cfgs,
                price_index=pidx_2yr,
                daily_bench_by_h=bench_2yr,
                use_adjusted=False,
                pit_caveats=[],
            )
            self.assertEqual(ent["evaluated_trading_days"], n_eval)
            self.assertEqual(ent["evaluated_dates"], n_eval)
            self.assertEqual(ent["evaluation_mode"], exp_mode)
            if has_warn:
                self.assertIsNotNone(ent["sample_depth_warning"])
            else:
                self.assertIsNone(ent["sample_depth_warning"])


if __name__ == "__main__":
    unittest.main()
