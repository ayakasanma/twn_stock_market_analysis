"""Comprehensive unit, known-value math, PIT invariance, read-only WAL, and CLI tests
for backend/services/strategy_regression.py and scripts/run_strategy_regression.py.

Pure stdlib unittest + numpy + pandas + SQLAlchemy on isolated temporary SQLite fixtures.
Never touches repo root chip_strategy.db.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.database import Base
import backend.models  # noqa: F401 - register all ORM tables on Base.metadata
from backend.services import strategy_lab
from backend.services.pattern_ranker import compute_pattern_rankings_pit
from backend.services.screening_engine import generate_signal as scalar_generate_signal
from backend.services.screening_engine import screening_high_risk, screening_seven_factors
from backend.services.strategy_regression import (
    CANONICAL_STRATEGY_IDS,
    SCHEMA_VERSION,
    STRATEGY_LAB_FAMILY_IDS,
    SignalRecord,
    _CachedReadOnlySession,
    _apply_date_budget,
    _compute_horizon_metrics_from_codes,
    _compute_pattern_rankings_pit_fast,
    _evaluate_signal_records_strategy,
    _inspect_schema,
    _load_kline_and_price_index,
    _precompute_weekly_runs,
    _slice_precomputed_weekly_bars,
    _snapshot_sqlite_hashes,
    _summarize_regime_and_year,
    _summarize_variant_dataframe,
    compute_cross_sectional_metrics,
    compute_equal_weight_benchmark,
    compute_horizon_metrics,
    compute_market_view_history,
    compute_portfolio_diagnostics,
    create_read_only_engine,
    render_regression_markdown,
    run_full_strategy_regression,
    wilson_ci95_pct,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "run_strategy_regression.py"


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _create_all_tables(db_path: Path) -> None:
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(eng)
    finally:
        eng.dispose()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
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
                name TEXT,
                full_name TEXT,
                issuer TEXT,
                fund_type TEXT,
                is_active INTEGER DEFAULT 0,
                is_domestic INTEGER DEFAULT 1,
                listed_date TEXT,
                units_outstanding REAL,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS etf_holdings (
                date TEXT NOT NULL,
                etf_id TEXT NOT NULL,
                stock_id TEXT NOT NULL,
                stock_name TEXT,
                weight_pct REAL,
                shares REAL,
                updated_at TEXT,
                PRIMARY KEY (date, etf_id, stock_id)
            );
            CREATE TABLE IF NOT EXISTS valuation_snapshot (
                stock_id TEXT PRIMARY KEY,
                as_of TEXT,
                forecast_eps REAL,
                forecast_method TEXT,
                forecast_low_eps REAL,
                forecast_high_eps REAL,
                forecast_confidence TEXT,
                forecast_signal_count INTEGER,
                ttm_eps REAL,
                annual_eps_est REAL,
                pe_q1 REAL, pe_q2 REAL, pe_q3 REAL, pe_q4 REAL, pe_q5 REAL,
                price_b1 REAL, price_b2 REAL, price_b3 REAL, price_b4 REAL, price_b5 REAL,
                current_close REAL,
                tier TEXT,
                cycle_tier TEXT,
                eps_grade TEXT,
                pe_percentile REAL,
                months_covered INTEGER,
                status TEXT,
                updated_at TEXT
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
                issued_common_shares REAL,
                diluted_shares REAL,
                updated_at TEXT,
                PRIMARY KEY (date, stock_id)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _build_rich_fixture(db_path: Path, *, num_days: int = 115) -> dict[str, object]:
    """Create a rich multi-table isolated SQLite fixture covering all 22 canonical strategies."""
    _create_all_tables(db_path)
    days = _trading_days(date(2025, 1, 2), num_days)
    stocks = [
        ("2330", "台積電", "半導體業", "AI晶圓代工"),
        ("2317", "鴻海", "其他電子業", "AI晶圓代工"),
        ("2454", "聯發科", "半導體業", "AI晶圓代工"),
        ("2382", "廣達", "電腦及週邊設備業", "AI伺服器"),
        ("3231", "緯創", "電腦及週邊設備業", "AI伺服器"),
        ("2303", "聯電", "半導體業", "AI伺服器"),
    ]
    etfs = [
        ("0050", "元大台灣50", "元大投信", 0),
        ("00981A", "主動統一台股增長", "統一投信", 1),
    ]

    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        for sid, name, ind, grp in stocks:
            cur.execute(
                "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, ?, ?)",
                (sid, name, ind, "twse"),
            )
            cur.execute(
                "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags) VALUES (?, ?, ?, ?, ?)",
                (sid, name, ind, grp, json.dumps([grp], ensure_ascii=False)),
            )

        for eid, ename, issuer, is_act in etfs:
            cur.execute(
                "INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES (?, ?, ?, ?, 1)",
                (eid, ename, issuer, is_act),
            )

        # Price series with varied trends & breakout / dip dynamics so multiple strategies trigger
        for s_idx, (sid, _, _, _) in enumerate(stocks):
            base_px = 50.0 + s_idx * 25.0
            closes: list[float] = []
            for d_idx, d_obj in enumerate(days):
                if s_idx == 0:
                    # Strong steady uptrend with breakout spike around day 85
                    drift = 0.0045 if d_idx < 85 else (0.045 if d_idx == 85 else 0.003)
                elif s_idx == 1:
                    # Uptrend then sharp surge + high-risk distribution bar around day 90
                    drift = 0.003 if d_idx < 84 else (0.026 if d_idx <= 89 else -0.015)
                elif s_idx == 2:
                    # Moderate steady uptrend
                    drift = 0.0025
                elif s_idx == 3:
                    # Oscillating pattern with pullback
                    drift = 0.002 * math.sin(d_idx / 5.0) + 0.001
                elif s_idx == 4:
                    # Mild downtrend
                    drift = -0.002
                else:
                    # Downtrend with oversold bounce
                    drift = -0.003 if d_idx < 88 else 0.006

                prev_c = base_px if d_idx == 0 else closes[-1]
                close_px = round(max(10.0, prev_c * (1.0 + drift)), 2)
                open_px = round(max(10.0, prev_c * (1.0 + drift * 0.3)), 2)
                if s_idx == 1 and d_idx == 89:
                    # Big surge with close near high and big volume (triggers next_day_pressure & high_risk)
                    close_px = round(prev_c * 1.055, 2)
                    open_px = round(prev_c * 1.005, 2)
                high_px = round(max(open_px, close_px) * 1.012, 2)
                low_px = round(min(open_px, close_px) * 0.988, 2)
                vol = 3000 + s_idx * 400
                if s_idx == 0 and d_idx in (84, 85, 86):
                    vol = 9500
                if s_idx == 1 and d_idx == 89:
                    vol = 12000

                closes.append(close_px)
                ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else close_px
                prev_ma20 = float(np.mean(closes[-21:-1])) if len(closes) >= 21 else ma20
                slope = ((ma20 / prev_ma20) - 1.0) * 100.0 if prev_ma20 > 0 else 0.0
                # Controlled KD cross
                if d_idx % 7 == 0:
                    kd_k, kd_d = 45.0, 50.0
                elif d_idx % 7 == 1:
                    kd_k, kd_d = 58.0, 52.0  # golden cross
                elif d_idx % 7 == 4:
                    kd_k, kd_d = 65.0, 60.0
                elif d_idx % 7 == 5:
                    kd_k, kd_d = 52.0, 58.0  # death cross
                else:
                    kd_k, kd_d = 55.0, 54.0

                cur.execute(
                    """
                    INSERT INTO kline_technical
                    (date, stock_id, open, high, low, close, volume, kd_k, kd_d, ma20, ma20_slope_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d_obj.isoformat(), sid, open_px, high_px, low_px, close_px, vol,
                        kd_k, kd_d, round(ma20, 2), round(slope, 4),
                    ),
                )

        # ETF K-lines (4-char and 6-char alphanumeric IDs!)
        for e_idx, (eid, _, _, _) in enumerate(etfs):
            epx = 120.0 if e_idx == 0 else 15.0
            for d_idx, d_obj in enumerate(days):
                drift = 0.0025 if e_idx == 0 else 0.0035
                open_e = round(epx * (1.0 + drift * 0.2), 2)
                close_e = round(epx * (1.0 + drift), 2)
                high_e = round(max(open_e, close_e) * 1.008, 2)
                low_e = round(min(open_e, close_e) * 0.992, 2)
                cur.execute(
                    """
                    INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (d_obj.isoformat(), eid, open_e, high_e, low_e, close_e, 5000 + e_idx * 2000),
                )
                epx = close_e

        # Institutional flows (in SHARES: lots * 1000) & daily_chip (in LOTS) on trailing flow window
        flow_start = max(0, len(days) - 50)
        flow_days = days[flow_start:]
        surge_flow_idx = max(0, min(len(flow_days) - 1, 89 - flow_start))
        for d_idx, d_obj in enumerate(flow_days):
            d_iso = d_obj.isoformat()
            for s_idx, (sid, _, _, _) in enumerate(stocks):
                if s_idx in (0, 2):
                    # Strong foreign & trust buying: 300 lots/day = 300,000 shares
                    cur.execute(
                        "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                        (d_iso, sid, "Foreign_Investor", 500_000, 100_000),
                    )
                    cur.execute(
                        "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                        (d_iso, sid, "Investment_Trust", 450_000, 50_000),
                    )
                    # Concentrated broker branch buying (in lots)
                    cur.execute(
                        "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_iso, sid, "1020", "合庫總公司", 100.0, 900, 100),
                    )
                    cur.execute(
                        "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_iso, sid, "9200", "凱基總公司", 100.0, 300, 50),
                    )
                elif s_idx == 1:
                    # Heavy institutional selling (except surge day)
                    if d_idx == surge_flow_idx:
                        cur.execute(
                            "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                            (d_iso, sid, "Foreign_Investor", 2_500_000, 100_000),
                        )
                    else:
                        cur.execute(
                            "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                            (d_iso, sid, "Foreign_Investor", 100_000, 700_000),
                        )
                        cur.execute(
                            "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                            (d_iso, sid, "Investment_Trust", 50_000, 450_000),
                        )
                    cur.execute(
                        "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_iso, sid, "1020", "合庫總公司", 100.0, 100, 950),
                    )
                else:
                    cur.execute(
                        "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
                        (d_iso, sid, "Foreign_Investor", 200_000, 180_000),
                    )
                    cur.execute(
                        "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_iso, sid, "1020", "合庫總公司", 60.0, 180, 120),
                    )

        # TDCC snapshots (3 historical dates scaled to fixture length)
        tdcc_indices = [
            max(0, min(len(days) - 1, int(len(days) * 0.45))),
            max(0, min(len(days) - 1, int(len(days) * 0.55))),
            max(0, min(len(days) - 1, int(len(days) * 0.65))),
        ]
        tdcc_dates = sorted({days[i] for i in tdcc_indices})
        for t_idx, td in enumerate(tdcc_dates):
            for s_idx, (sid, _, _, _) in enumerate(stocks):
                # s_idx == 1 has increasing retail & total holders (high_risk trigger!)
                if s_idx == 1:
                    small_p = 10000 + t_idx * 1500
                    tot_p = 15000 + t_idx * 2000
                else:
                    small_p = 12000 - t_idx * 500
                    tot_p = 18000 - t_idx * 600
                cur.execute(
                    "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, percent, unit) "
                    "VALUES (?, ?, '1', ?, 15.0, 1000000)",
                    (td.isoformat(), sid, small_p),
                )
                cur.execute(
                    "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, percent, unit) "
                    "VALUES (?, ?, '15', ?, 65.0, 8000000)",
                    (td.isoformat(), sid, 50),
                )
                cur.execute(
                    "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, percent, unit) "
                    "VALUES (?, ?, '17', ?, 100.0, 10000000)",
                    (td.isoformat(), sid, tot_p),
                )

        # Fundamentals: monthly_revenue (2024 Q1..2025 Q1), quarterly_eps (2024 Q1..Q4), monthly_pe (24 months), capital
        for s_idx, (sid, _, _, _) in enumerate(stocks):
            for yr in (2023, 2024):
                for m in range(1, 13):
                    ym = f"{yr}-{m:02d}"
                    pe_val = 10.0 + (m % 6) * 2.5 + s_idx * 1.2
                    cur.execute(
                        "INSERT INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe) VALUES (?, ?, ?, ?, ?)",
                        (ym, sid, 80.0, 6.0, pe_val),
                    )
                    cur.execute(
                        "INSERT INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (f"{yr}-{m:02d}-01", sid, 1_000_000.0 + s_idx * 100_000.0, yr, m, 22.0 + s_idx),
                    )
            for q_idx, (q_end, eps_val) in enumerate(
                [("2024-03-31", 2.0), ("2024-06-30", 2.4), ("2024-09-30", 2.6), ("2024-12-31", 3.0)],
                start=1,
            ):
                cur.execute(
                    "INSERT INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter) "
                    "VALUES (?, ?, ?, ?, 'test', 2024, ?)",
                    (q_end, sid, eps_val + s_idx * 0.2, eps_val + s_idx * 0.2, q_idx),
                )
            cur.execute(
                "INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares) "
                "VALUES (?, ?, ?, ?)",
                ("2024-12-31", sid, 1_000_000_000.0, 1_000_000_000.0),
            )

        # ETF holdings on scaled window holding stocks 2330, 2454, 2382 (high bullish market_view)
        etf_start = max(0, int(len(days) * 0.65))
        etf_end = min(len(days), max(etf_start + 1, int(len(days) * 0.80)))
        for d_obj in days[etf_start:etf_end]:
            d_iso = d_obj.isoformat()
            for eid, weights in (
                ("0050", [("2330", "台積電", 50.0), ("2454", "聯發科", 30.0), ("2317", "鴻海", 20.0)]),
                ("00981A", [("2330", "台積電", 45.0), ("2454", "聯發科", 35.0), ("2382", "廣達", 20.0)]),
            ):
                for c_sid, c_name, w_pct in weights:
                    cur.execute(
                        "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (d_iso, eid, c_sid, c_name, w_pct, 500_000),
                    )

        conn.commit()
    finally:
        conn.close()
    return {"days": days, "stocks": stocks, "etfs": etfs}


class TestStatisticalScorecardMath(unittest.TestCase):
    """Known-value analytical math tests for every scorecard formula & degenerate case."""

    def test_1d_decomposition_tw_costs_and_avoid_zero_short_costs(self):
        # Exact prices: C[t]=100, O[t+1]=102, H[t+1]=106, L[t+1]=101, C[t+1]=105, C[t+5]=110
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "math.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 3, 3), 10)
            bars = [
                (100.0, 101.0, 99.0, 100.0, 2000),   # t=0 (signal)
                (102.0, 106.0, 101.0, 105.0, 2000),  # t+1 (entry + 1d exit)
                (105.0, 107.0, 104.0, 106.0, 2000),  # t+2
                (106.0, 108.0, 105.0, 107.0, 2000),  # t+3
                (107.0, 109.0, 106.0, 108.0, 2000),  # t+4
                (108.0, 111.0, 107.0, 110.0, 2000),  # t+5
                (110.0, 112.0, 109.0, 111.0, 2000),  # t+6
            ]
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi')")
            for d_obj, (o, h, l, c, v) in zip(days, bars):
                conn.execute(
                    "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) "
                    "VALUES (?, '2330', ?, ?, ?, ?, ?)",
                    (d_obj.isoformat(), o, h, l, c, v),
                )
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, eq_sids, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=days[-1], start_date=None, include_adjusted=False
                    )
                    _, daily_b = compute_equal_weight_benchmark(
                        pidx, eq_sids, eval_start_iso=None, eval_end_iso=None, horizons=(1, 3, 5)
                    )
            finally:
                eng.dispose()

            sig_d = days[0].isoformat()
            long_res = _evaluate_signal_records_strategy(
                "rising_storm",
                [SignalRecord("rising_storm", "2330", sig_d, "long", score=80.0)],
                [sig_d],
                pidx,
                horizons=(1, 3, 5),
                daily_bench_by_h=daily_b,
                regime_by_date={sig_d: "bull_normal_vol"},
                pit_caveats=[],
                use_adjusted=False,
            )
            h1 = long_res["horizons"]["1d"]
            h5 = long_res["horizons"]["5d"]
            expected_o2c_gross = round((105.0 / 102.0 - 1.0) * 100.0, 3)
            expected_1d_net = round(strategy_lab._net_long_return(102.0, 105.0), 3)
            expected_5d_gross = round((110.0 / 102.0 - 1.0) * 100.0, 3)
            expected_5d_net = round(strategy_lab._net_long_return(102.0, 110.0), 3)
            self.assertEqual(h1["close_to_close_avg_pct"], 5.0)
            self.assertEqual(h1["close_to_close_hit_rate_pct"], 100.0)
            self.assertEqual(h1["overnight_gap_avg_pct"], 2.0)
            self.assertEqual(h1["open_to_close_gross_avg_pct"], expected_o2c_gross)
            self.assertEqual(h1["avg_gross_return_pct"], expected_o2c_gross)
            self.assertEqual(h1["avg_net_return_pct"], expected_1d_net)
            self.assertEqual(h5["avg_gross_return_pct"], expected_5d_gross)
            self.assertEqual(h5["avg_net_return_pct"], expected_5d_net)

            avoid_res = _evaluate_signal_records_strategy(
                "high_risk",
                [SignalRecord("high_risk", "2330", sig_d, "avoid", score=3.0)],
                [sig_d],
                pidx,
                horizons=(1, 3, 5),
                daily_bench_by_h=daily_b,
                regime_by_date={sig_d: "bull_normal_vol"},
                pit_caveats=[],
                use_adjusted=False,
            )
            ah1 = avoid_res["horizons"]["1d"]
            ah5 = avoid_res["horizons"]["5d"]
            self.assertEqual(ah1["close_to_close_avg_pct"], -5.0)
            # Overnight gap is ALWAYS raw unsigned!
            self.assertEqual(ah1["overnight_gap_avg_pct"], 2.0)
            # Zero fabricated short costs: net == gross == -(open_to_close_gross)!
            self.assertEqual(ah1["open_to_close_gross_avg_pct"], -expected_o2c_gross)
            self.assertEqual(ah1["avg_net_return_pct"], -expected_o2c_gross)
            self.assertEqual(ah5["avg_net_return_pct"], -expected_5d_gross)
            self.assertIsNone(ah1["stress_avg_net_return_pct"])
            self.assertIsNone(ah1["stress_pass"])
            self.assertIsNone(ah5["stress_avg_net_return_pct"])
            self.assertIsNone(ah5["stress_pass"])

    def test_cost_stress_boundary_and_directional_stress(self):
        m_fail = compute_horizon_metrics(
            [0.15, 0.15], [0.95, 0.95], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_fail["stress_avg_net_return_pct"], -0.05)
        self.assertIs(m_fail["stress_pass"], False)

        m_pass = compute_horizon_metrics(
            [0.50, 0.50], [1.30, 1.30], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_pass["stress_avg_net_return_pct"], 0.3)
        self.assertIs(m_pass["stress_pass"], True)

        m_empty_long = compute_horizon_metrics([], strategy_direction="long", horizon_days=1.0)
        self.assertIsNone(m_empty_long["stress_avg_net_return_pct"])
        self.assertIs(m_empty_long["stress_pass"], False)

        m_empty_avoid = compute_horizon_metrics([], strategy_direction="avoid", horizon_days=1.0)
        self.assertIsNone(m_empty_avoid["stress_avg_net_return_pct"])
        self.assertIsNone(m_empty_avoid["stress_pass"])

        # Directional with only avoid trades => None/None; with long + avoid => -0.20% on long legs, 0.0% on avoid legs across full vector!
        m_dir_avoid_only = compute_horizon_metrics(
            [2.0, 3.0], [2.0, 3.0], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            trade_directions=["avoid", "avoid"], strategy_direction="directional", horizon_days=1.0,
        )
        self.assertIsNone(m_dir_avoid_only["stress_avg_net_return_pct"])
        self.assertIsNone(m_dir_avoid_only["stress_pass"])

        m_dir_mixed = compute_horizon_metrics(
            [0.50, 5.0], [1.30, 5.0], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            trade_directions=["long", "avoid"], strategy_direction="directional", horizon_days=1.0,
        )
        # Full vector stressed: [(0.50 - 0.20), 5.0] => mean = 2.65 <= 2.75
        self.assertEqual(m_dir_mixed["avg_net_return_pct"], 2.75)
        self.assertEqual(m_dir_mixed["stress_avg_net_return_pct"], 2.65)
        self.assertIs(m_dir_mixed["stress_pass"], True)

        # Monotonicity regression (DEFECT-1): deeply losing avoid leg must NOT be dropped under cost stress!
        m_dir_loss = compute_horizon_metrics(
            [1.0, -10.0], [1.8, -10.0], ["2025-01-03", "2025-01-06"], ["2025-01-02", "2025-01-03"],
            trade_directions=["long", "avoid"], strategy_direction="directional", horizon_days=1.0,
        )
        self.assertEqual(m_dir_loss["avg_net_return_pct"], -4.5)
        self.assertEqual(m_dir_loss["stress_avg_net_return_pct"], -4.6)
        self.assertLessEqual(m_dir_loss["stress_avg_net_return_pct"], m_dir_loss["avg_net_return_pct"])
        self.assertIs(m_dir_loss["stress_pass"], False)

        # Exact parity between general path and integer-code fast path
        m_fast_loss = _compute_horizon_metrics_from_codes(
            np.array([1.0, -10.0], dtype=np.float64),
            np.array([1.8, -10.0], dtype=np.float64),
            np.array([1, 2], dtype=np.int32),
            np.array([0, 1], dtype=np.int32),
            np.array([True, False], dtype=bool),
            strategy_direction="directional",
            horizon_days=1.0,
        )
        self.assertEqual(m_fast_loss["avg_net_return_pct"], m_dir_loss["avg_net_return_pct"])
        self.assertEqual(m_fast_loss["stress_avg_net_return_pct"], m_dir_loss["stress_avg_net_return_pct"])
        self.assertIs(m_fast_loss["stress_pass"], m_dir_loss["stress_pass"])

        m_fast_avoid_only = _compute_horizon_metrics_from_codes(
            np.array([2.0, 3.0], dtype=np.float64),
            np.array([2.0, 3.0], dtype=np.float64),
            np.array([1, 2], dtype=np.int32),
            np.array([0, 1], dtype=np.int32),
            np.array([False, False], dtype=bool),
            strategy_direction="directional",
            horizon_days=1.0,
        )
        self.assertIsNone(m_fast_avoid_only["stress_avg_net_return_pct"])
        self.assertIsNone(m_fast_avoid_only["stress_pass"])

    def test_equal_weight_liquid_benchmark_and_long_avoid_alpha(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bench.db"
            _create_all_tables(db_path)
            conn = sqlite3.connect(str(db_path))
            # 2 liquid stocks (+2%, +4% => B=+3.0%), 1 illiquid (+50% excluded!), 1 limit-up locked open (excluded!)
            for sid in ("1101", "1102", "1103", "1104"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Ind')", (sid, sid))
            d0, d1 = "2025-02-03", "2025-02-04"
            # 1101 liquid: O[t+1]=100 -> C[t+1]=102 (+2%)
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1101',100,101,99,100,600)", (d0,))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1101',100,103,99,102,600)", (d1,))
            # 1102 liquid: O[t+1]=100 -> C[t+1]=104 (+4%)
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1102',100,101,99,100,800)", (d0,))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1102',100,105,99,104,800)", (d1,))
            # 1103 illiquid (vol=100 < 500): +50% MUST be excluded from benchmark!
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1103',100,101,99,100,100)", (d0,))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1103',100,150,100,150,100)", (d1,))
            # 1104 limit-up locked open: O=H=L=C=110 (after 100) MUST be excluded from benchmark!
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1104',100,101,99,100,1000)", (d0,))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'1104',110,110,110,110,1000)", (d1,))
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, eq_sids, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=date(2025, 2, 4), start_date=None, include_adjusted=False
                    )
                    bench_dict, daily_b = compute_equal_weight_benchmark(
                        pidx, eq_sids, eval_start_iso=None, eval_end_iso=None, horizons=(1,)
                    )
            finally:
                eng.dispose()

            self.assertAlmostEqual(daily_b[1][d0], 3.0, places=6)
            self.assertEqual(bench_dict["horizons"]["1d"]["avg_return_pct"], 3.0)
            self.assertEqual(bench_dict["horizons"]["1d"]["avg_universe_size"], 2.0)

            # Long alpha: net_ret=+5.0, B=+3.0 => excess=+2.0
            m_long = compute_horizon_metrics(
                [5.0], [5.8], [d1], [d0], strategy_direction="long", horizon_days=1.0, benchmark_by_date=daily_b[1]
            )
            self.assertEqual(m_long["benchmark_return_pct"], 3.0)
            self.assertEqual(m_long["excess_return_pct"], 2.0)

            # Avoid alpha: stock fell -3% (avoid_ret=+3.0) while B=+3.0 => excess=+6.0
            m_avoid_rally = compute_horizon_metrics(
                [3.0], [3.0], [d1], [d0], strategy_direction="avoid", horizon_days=1.0, benchmark_by_date={d0: 3.0}
            )
            self.assertEqual(m_avoid_rally["benchmark_return_pct"], 3.0)
            self.assertEqual(m_avoid_rally["excess_return_pct"], 6.0)

            # Avoid alpha in market crash: stock fell -1% (avoid_ret=+1.0) while B=-4.0 => excess=-3.0
            m_avoid_crash = compute_horizon_metrics(
                [1.0], [1.0], [d1], [d0], strategy_direction="avoid", horizon_days=1.0, benchmark_by_date={d0: -4.0}
            )
            self.assertEqual(m_avoid_crash["benchmark_return_pct"], -4.0)
            self.assertEqual(m_avoid_crash["excess_return_pct"], -3.0)

    def test_wilson_ci_and_all_degenerate_edge_cases(self):
        self.assertEqual(wilson_ci95_pct(50, 100), [40.38, 59.62])
        self.assertEqual(wilson_ci95_pct(0, 10)[0], 0.0)
        self.assertEqual(wilson_ci95_pct(10, 10)[1], 100.0)
        self.assertEqual(wilson_ci95_pct(0, 0), [None, None])

        # N=0
        m0 = compute_horizon_metrics([], strategy_direction="long")
        self.assertEqual(m0["sample_count"], 0)
        self.assertEqual(m0["win_rate_ci95"], [None, None])
        self.assertIsNone(m0["profit_factor"])
        self.assertIsNone(m0["daily_t_stat"])

        # N=1 win
        m1w = compute_horizon_metrics([2.5], [3.3], ["2025-01-02"], ["2025-01-01"], strategy_direction="long")
        self.assertEqual(m1w["sample_count"], 1)
        self.assertEqual(m1w["win_rate_pct"], 100.0)
        self.assertEqual(m1w["win_rate_ci95"], [20.65, 100.0])
        self.assertIsNone(m1w["profit_factor"])
        self.assertIsNone(m1w["payoff_ratio"])
        self.assertIsNone(m1w["daily_t_stat"])
        self.assertIsNone(m1w["annualized_sharpe"])
        self.assertIsNone(m1w["annualized_sortino"])
        self.assertEqual(m1w["sleeve_max_drawdown_pct"], 0.0)

        # N=1 loss
        m1l = compute_horizon_metrics([-4.0], [-3.2], ["2025-01-02"], ["2025-01-01"], strategy_direction="long")
        self.assertEqual(m1l["win_rate_pct"], 0.0)
        self.assertEqual(m1l["profit_factor"], 0.0)
        self.assertIsNone(m1l["payoff_ratio"])
        self.assertEqual(m1l["sleeve_max_drawdown_pct"], -4.0)

        # All wins across multiple days -> PF None, payoff None, Sortino None
        m_wins = compute_horizon_metrics(
            [1.0, 2.0, 3.0], [1.8, 2.8, 3.8],
            ["2025-01-02", "2025-01-03", "2025-01-04"],
            ["2025-01-01", "2025-01-02", "2025-01-03"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertIsNone(m_wins["profit_factor"])
        self.assertIsNone(m_wins["payoff_ratio"])
        self.assertIsNone(m_wins["annualized_sortino"])
        self.assertIsNotNone(m_wins["annualized_sharpe"])

        # All losses across multiple days -> PF 0.0, payoff None, Sortino < 0
        m_losses = compute_horizon_metrics(
            [-1.0, -2.0, -3.0], [-0.2, -1.2, -2.2],
            ["2025-01-02", "2025-01-03", "2025-01-04"],
            ["2025-01-01", "2025-01-02", "2025-01-03"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_losses["profit_factor"], 0.0)
        self.assertIsNone(m_losses["payoff_ratio"])
        self.assertLess(m_losses["annualized_sortino"], 0.0)

        # Constant returns across multiple days -> daily_t_stat None, annualized_sharpe None
        m_const = compute_horizon_metrics(
            [2.0, 2.0, 2.0], [2.8, 2.8, 2.8],
            ["2025-01-02", "2025-01-03", "2025-01-04"],
            ["2025-01-01", "2025-01-02", "2025-01-03"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertIsNone(m_const["daily_t_stat"])
        self.assertIsNone(m_const["annualized_sharpe"])

        # NaN / Inf values filtered cleanly
        m_nan = compute_horizon_metrics(
            [float("nan"), float("inf"), 1.0, -1.0],
            [float("nan"), float("inf"), 1.8, -0.2],
            ["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-04"],
            ["2025-01-01", "2025-01-01", "2025-01-02", "2025-01-03"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_nan["sample_count"], 2)
        self.assertEqual(m_nan["avg_net_return_pct"], 0.0)

    def test_petersen_daily_t_stat_simpsons_paradox_and_student_t_parity(self):
        # Simpson's paradox crash cluster: 30 losers (-5%) on day 1 + 30 winners (+2%) across 20 days
        rets = [-5.0] * 30 + [2.0] * 30
        ex_dates = ["2025-01-02"] * 30 + [f"2025-02-{(i % 20) + 1:02d}" for i in range(30)]
        df_sl = pd.DataFrame({"return_pct": rets, "exit_date": ex_dates, "year": [2025] * 60})
        sl_ref = strategy_lab.summarize_trades(df_sl)
        reg = compute_horizon_metrics(rets, rets, ex_dates, ex_dates, strategy_direction="long", horizon_days=1.0)
        self.assertEqual(reg["avg_net_return_pct"], -1.5)
        self.assertLess(reg["daily_t_stat"], 0.0)
        self.assertEqual(reg["daily_t_stat"], sl_ref["daily_t_stat"])
        self.assertEqual(reg["sleeve_max_drawdown_pct"], sl_ref["sleeve_max_drawdown_pct"])

        # G == N single-trade-per-day => equals classical Student t
        vals = np.array([1.0, 3.0, -1.0, 5.0, 2.0], dtype=np.float64)
        ds = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08"]
        expected_t = round(float(vals.mean() / (vals.std(ddof=1) / math.sqrt(len(vals)))), 3)
        reg_t = compute_horizon_metrics(vals, vals, ds, ds, strategy_direction="long", horizon_days=1.0)
        self.assertEqual(reg_t["daily_t_stat"], expected_t)

    def test_sleeve_mdd_sharpe_sortino_and_clamping(self):
        # Known values: sleeve_daily = [2.0, -1.0, 3.0, -2.0], H=1, 1 trade/day
        s = [2.0, -1.0, 3.0, -2.0]
        ds = [date(2025, 1, 2), "2025-01-03", pd.Timestamp("2025-01-06"), "2025-01-07"]
        m = compute_horizon_metrics(s, s, ds, ds, strategy_direction="long", horizon_days=1.0)
        self.assertEqual(m["annualized_sharpe"], 3.334)
        self.assertEqual(m["annualized_sortino"], 7.099)

        # Initial loss from unit capital 1.0: [-10%, +5%], H=5 => sleeve_daily = [-2.0, +1.0] => MDD = -2.0
        m2 = compute_horizon_metrics(
            [-10.0, 5.0], [-10.0, 5.0], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            strategy_direction="long", horizon_days=5.0,
        )
        self.assertEqual(m2["sleeve_max_drawdown_pct"], -2.0)

        # Wipeout -120% clamped to -100.0 (never flips sign)
        m_wipe = compute_horizon_metrics(
            [-120.0], [-120.0], ["2025-01-02"], ["2025-01-01"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_wipe["sleeve_max_drawdown_pct"], -100.0)

    def test_cross_sectional_tied_spearman_ic_ir_and_permutation_invariant_quintiles(self):
        # Exact analytical tied Spearman: x=[1,1,2,3,4], y=[10,20,30,40,50] => sqrt(0.95) == 0.9747
        panel_tied = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5,
                "stock_id": ["A", "B", "C", "D", "E"],
                "score": [1.0, 1.0, 2.0, 3.0, 4.0],
                "raw_return_5d_pct": [10.0, 20.0, 30.0, 40.0, 50.0],
            }
        )
        cs_tied = compute_cross_sectional_metrics(panel_tied, horizons=(5,), min_cross_section=5)
        self.assertEqual(cs_tied["spearman_rank_ic"], round(math.sqrt(0.95), 4))
        self.assertEqual(cs_tied["spearman_rank_ic"], 0.9747)

        # Multi-day IC-IR
        d1_ic = math.sqrt(0.95)  # 0.974679...
        d2_ic = 1.0
        d3_ic = -1.0
        panel_multi = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5 + ["2025-01-03"] * 5 + ["2025-01-06"] * 5,
                "stock_id": ["A", "B", "C", "D", "E"] * 3,
                "score": [1, 1, 2, 3, 4] + [1, 2, 3, 4, 5] + [5, 4, 3, 2, 1],
                "raw_return_5d_pct": [10, 20, 30, 40, 50] + [1, 2, 3, 4, 5] + [1, 2, 3, 4, 5],
            }
        )
        cs_m = compute_cross_sectional_metrics(panel_multi, horizons=(5,), min_cross_section=5)
        expected_ir = round(float(np.mean([d1_ic, d2_ic, d3_ic]) / np.std([d1_ic, d2_ic, d3_ic], ddof=1)), 4)
        self.assertEqual(cs_m["ic_ir"], expected_ir)

        # Tied quintiles: permutation-invariant!
        base_rows = [
            ("2025-01-02", "S1", 1.0, -4.0),
            ("2025-01-02", "S2", 1.0, -2.0),
            ("2025-01-02", "S3", 2.0, 0.0),
            ("2025-01-02", "S4", 3.0, 2.0),
            ("2025-01-02", "S5", 3.0, 6.0),
        ]
        for perm in (base_rows, list(reversed(base_rows)), [base_rows[4], base_rows[0], base_rows[2], base_rows[3], base_rows[1]]):
            p = pd.DataFrame(perm, columns=["signal_date", "stock_id", "score", "raw_return_5d_pct"])
            cs_q = compute_cross_sectional_metrics(p, horizons=(5,), min_cross_section=5)
            self.assertEqual(cs_q["top_quintile_return_pct"], 4.0)
            self.assertEqual(cs_q["bottom_quintile_return_pct"], -3.0)
            self.assertEqual(cs_q["top_bottom_spread_pct"], 7.0)

        # Constant scores & small cross-section (< 5) skipped cleanly
        panel_deg = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5 + ["2025-01-03"] * 4,
                "stock_id": ["S1", "S2", "S3", "S4", "S5", "S1", "S2", "S3", "S4"],
                "score": [5.0] * 5 + [1.0, 2.0, 3.0, 4.0],
                "raw_return_5d_pct": [1.0, 2.0, 3.0, 4.0, 5.0, 1.0, 2.0, 3.0, 4.0],
            }
        )
        cs_deg = compute_cross_sectional_metrics(panel_deg, horizons=(5,), min_cross_section=5)
        self.assertIsNone(cs_deg["pearson_ic"])
        self.assertIsNone(cs_deg["spearman_rank_ic"])
        self.assertIsNone(cs_deg["top_bottom_spread_pct"])

        # DEFECT-9: Near-constant float noise (ptp <= 1e-12) must yield None for Spearman RankIC too!
        panel_noise_x = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5,
                "stock_id": ["S1", "S2", "S3", "S4", "S5"],
                "score": [1.0 + i * 1e-15 for i in range(5)],
                "raw_return_5d_pct": [1.0, 2.0, 3.0, 4.0, 5.0],
            }
        )
        cs_nx = compute_cross_sectional_metrics(panel_noise_x, horizons=(5,), min_cross_section=5)
        self.assertIsNone(cs_nx["pearson_ic"])
        self.assertIsNone(cs_nx["spearman_rank_ic"])
        self.assertIsNone(cs_nx["top_bottom_spread_pct"])

        panel_noise_y = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5,
                "stock_id": ["S1", "S2", "S3", "S4", "S5"],
                "score": [1.0, 2.0, 3.0, 4.0, 5.0],
                "raw_return_5d_pct": [2.0 + i * 1e-15 for i in range(5)],
            }
        )
        cs_ny = compute_cross_sectional_metrics(panel_noise_y, horizons=(5,), min_cross_section=5)
        self.assertIsNone(cs_ny["pearson_ic"])
        self.assertIsNone(cs_ny["spearman_rank_ic"])

    def test_portfolio_diagnostics_turnover(self):
        # Day 1 {2330,2317}, Day 2 {2317,2454}, Day 3 {2317,2454}
        diag = compute_portfolio_diagnostics(
            ["2025-01-02", "2025-01-02", "2025-01-03", "2025-01-03", "2025-01-06", "2025-01-06"],
            ["2330", "2317", "2317", "2454", "2317", "2454"],
        )
        self.assertEqual(diag["avg_daily_picks"], 2.0)
        self.assertEqual(diag["max_daily_picks"], 2)
        self.assertEqual(diag["distinct_stocks"], 3)
        self.assertEqual(diag["turnover_pct"], 25.0)

        diag_one = compute_portfolio_diagnostics(["2025-01-02"], ["2330"])
        self.assertIsNone(diag_one["turnover_pct"])
        diag_empty = compute_portfolio_diagnostics([], [])
        self.assertEqual(diag_empty, {"avg_daily_picks": 0.0, "max_daily_picks": 0, "turnover_pct": None, "distinct_stocks": 0})

    def test_limit_up_skip_avoid_non_skip_exit_limit_down_and_35pct_discontinuity(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "locks.db"
            _create_all_tables(db_path)
            conn = sqlite3.connect(str(db_path))
            for sid in ("2001", "2002", "2003", "2004", "2005"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Ind')", (sid, sid))
            days = _trading_days(date(2025, 4, 1), 10)

            # 2001: Limit-up locked open on t+1 (O=H=L=C=110 after C[t]=100)
            for idx, d in enumerate(days[:4]):
                px = 100.0 if idx == 0 else 110.0
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2001',?,?,?,?,2000)",
                    (d.isoformat(), px, px, px, px),
                )

            # 2002: Normal entry on t+1, then limit-down locked exit on t+5 (O=H=L=C=90 after prev_close=100)
            bars_2002 = [
                (100, 101, 99, 100),   # t=0
                (100, 102, 99, 101),   # t+1 entry
                (101, 102, 100, 101),  # t+2
                (101, 102, 100, 100),  # t+3
                (100, 101, 99, 100),   # t+4
                (90, 90, 90, 90),      # t+5 limit-down locked!
            ]
            for d, (o, h, l, c) in zip(days, bars_2002):
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2002',?,?,?,?,2000)",
                    (d.isoformat(), o, h, l, c),
                )

            # 2003: Exact +35.0% jump (100 -> 135) MUST NOT be quarantined!
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2003',100,101,99,100,2000)", (days[0].isoformat(),))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2003',102,136,101,135,2000)", (days[1].isoformat(),))

            # 2004: +35.1% jump (100 -> 135.1) MUST be quarantined!
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2004',100,101,99,100,2000)", (days[0].isoformat(),))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2004',102,136,101,135.1,2000)", (days[1].isoformat(),))

            # 2005: 15-calendar-day gap MUST be quarantined!
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2005',100,101,99,100,2000)", ("2025-04-01",))
            conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2005',100,101,99,101,2000)", ("2025-04-16",))
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, eq_sids, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=date(2025, 4, 20), start_date=None, include_adjusted=False
                    )
            finally:
                eng.dispose()

            d0 = days[0].isoformat()
            # Long on 2001 skipped; avoid on 2001 NOT skipped
            r_long_lim = _evaluate_signal_records_strategy(
                "rising_storm", [SignalRecord("rising_storm", "2001", d0, "long")], [d0],
                pidx, horizons=(1, 5), daily_bench_by_h={}, regime_by_date={}, pit_caveats=[], use_adjusted=False,
            )
            self.assertEqual(r_long_lim["skipped_counts"]["limit_locked"], 1)
            self.assertEqual(r_long_lim["horizons"]["1d"]["sample_count"], 0)

            r_avoid_lim = _evaluate_signal_records_strategy(
                "high_risk", [SignalRecord("high_risk", "2001", d0, "avoid")], [d0],
                pidx, horizons=(1, 5), daily_bench_by_h={}, regime_by_date={}, pit_caveats=[], use_adjusted=False,
            )
            self.assertEqual(r_avoid_lim["skipped_counts"]["limit_locked"], 0)
            self.assertEqual(r_avoid_lim["horizons"]["1d"]["sample_count"], 1)

            # Long on 2002: exit limit-down tracked WITHOUT dropping the -10% crash!
            r_ld = _evaluate_signal_records_strategy(
                "rising_storm", [SignalRecord("rising_storm", "2002", d0, "long")], [d0],
                pidx, horizons=(1, 5), daily_bench_by_h={}, regime_by_date={}, pit_caveats=[], use_adjusted=False,
            )
            self.assertEqual(r_ld["skipped_counts"]["exit_limit_down_locked"], 1)
            self.assertEqual(r_ld["horizons"]["5d"]["sample_count"], 1)
            self.assertLess(r_ld["horizons"]["5d"]["avg_net_return_pct"], -10.0)

            # Exact +35.0% allowed; +35.1% and 15-day gap quarantined
            r_disc = _evaluate_signal_records_strategy(
                "rising_storm",
                [
                    SignalRecord("rising_storm", "2003", d0, "long"),
                    SignalRecord("rising_storm", "2004", d0, "long"),
                    SignalRecord("rising_storm", "2005", "2025-04-01", "long"),
                ],
                [d0],
                pidx, horizons=(1,), daily_bench_by_h={}, regime_by_date={}, pit_caveats=[], use_adjusted=False,
            )
            self.assertEqual(r_disc["horizons"]["1d"]["sample_count"], 1)  # only 2003 entered
            self.assertEqual(r_disc["skipped_counts"]["discontinuity_quarantine"], 2)  # 2004 and 2005


class TestParityPITAndEndToEndRegression(unittest.TestCase):
    """End-to-end 22-strategy schema, exact parity, PIT invariance, units, adjusted, WAL, and CLI tests."""

    def test_vectorized_market_view_matches_scalar_market_view_bit_for_bit(self):
        days = _trading_days(date(2025, 1, 2), 65)
        rows = []
        # Stock A: continuous normal history + flat tie-breaker bars
        px = 100.0
        for idx, d in enumerate(days):
            if idx < 10:
                c = 100.0
                o = 99.5 if idx % 2 == 0 else 100.5
            else:
                px = round(px * (1.0 + 0.008 * math.sin(idx / 4.0) + 0.003), 2)
                c = px
                o = round(px * 0.998, 2)
            rows.append(
                {"stock_id": "2330", "date": d.isoformat(), "open": o, "high": max(o, c) * 1.01, "low": min(o, c) * 0.99, "close": c, "volume": 1500 + idx * 10}
            )
        # Stock B: includes a >14 calendar day gap AND a >35% price jump boundary
        d_b = date(2025, 1, 2)
        for idx in range(55):
            if idx == 12:
                d_b += timedelta(days=18)  # >14d calendar gap!
            else:
                d_b += timedelta(days=1)
                while d_b.weekday() >= 5:
                    d_b += timedelta(days=1)
            c = 50.0 + idx * 0.5
            if idx == 35:
                c *= 1.45  # >35% price jump!
            rows.append(
                {"stock_id": "2317", "date": d_b.isoformat(), "open": c * 0.99, "high": c * 1.02, "low": c * 0.98, "close": c, "volume": 2000}
            )

        raw = pd.DataFrame(rows)
        features, _ = strategy_lab.build_kline_features(raw)
        vec = compute_market_view_history(features)

        # Compare EVERY historical bar against scalar strategy_lab._market_view on true PIT prefix (lag_days=0)!
        for sid, grp in features.groupby("stock_id", sort=False):
            idxs = grp.index.to_numpy()
            for pos in range(len(grp)):
                row_i = int(idxs[pos])
                hist_slice = grp.iloc[: pos + 1].copy()
                hist_slice["research_latest_bar_lag_days"] = 0
                scalar = strategy_lab._market_view(hist_slice)
                self.assertEqual(str(vec["stance"][row_i]), scalar["stance"], f"stance mismatch {sid} pos={pos}")
                self.assertAlmostEqual(float(vec["score"][row_i]), float(scalar["score"]), places=2, msg=f"score mismatch {sid} pos={pos}")
                self.assertEqual(str(vec["confidence"][row_i]), scalar["confidence"], f"conf mismatch {sid} pos={pos}")
                self.assertAlmostEqual(float(vec["coverage_ratio"][row_i]), float(scalar["coverage_ratio"]), places=2, msg=f"cov mismatch {sid} pos={pos}")

    def test_bulk_generate_signal_matches_scalar_generate_signal_bit_for_bit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gen_sig.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 25)
            target_d = days[18]
            conn = sqlite3.connect(str(db_path))
            # 6 stocks crafted to hit all 6 labels: strong_buy, normal_buy, observe_buy, neutral, normal_sell, strong_sell
            sids = ["3001", "3002", "3003", "3004", "3005", "3006"]
            for sid in sids:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Ind')", (sid, sid))
            for s_idx, sid in enumerate(sids):
                px = 100.0
                for d_idx, d_obj in enumerate(days):
                    if sid == "3006" and 13 <= d_idx <= 18:
                        px = round(px * 1.03, 2)  # >15% 5d rise for high_risk -> strong_sell
                    else:
                        px = round(px * 1.001, 2)
                    kd_k, kd_d = 50.0, 50.0
                    if d_idx == 17:
                        if sid in ("3001", "3002"):
                            kd_k, kd_d = 40.0, 45.0
                        elif sid == "3005":
                            kd_k, kd_d = 60.0, 55.0
                    elif d_idx == 18:
                        if sid in ("3001", "3002"):
                            kd_k, kd_d = 55.0, 48.0  # golden
                        elif sid == "3005":
                            kd_k, kd_d = 48.0, 54.0  # death
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                        "VALUES (?,?,?,?,?,?,2000,?,?)",
                        (d_obj.isoformat(), sid, px, px * 1.01, px * 0.99, px, kd_k, kd_d),
                    )
                for d_idx, d_obj in enumerate(days[:19]):
                    d_iso = d_obj.isoformat()
                    if sid == "3001":  # strong_buy (count_bull >= 5)
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3001','Foreign_Investor',600000,100000)", (d_iso,))
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3001','Investment_Trust',600000,100000)", (d_iso,))
                        conn.execute("INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'3001','1020','B1',100,800,10)", (d_iso,))
                        conn.execute("INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'3001','1021','B2',100,10,200)", (d_iso,))
                    elif sid == "3002":  # normal_buy (inst 1/5/10 > 0 + golden, count_bull < 5)
                        buy_s = 300000 if d_idx != 16 else 50000
                        sell_s = 100000 if d_idx != 16 else 100000
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3002','Foreign_Investor',?,?)", (d_iso, buy_s, sell_s))
                    elif sid == "3003":  # observe_buy (m1 > 0, no golden)
                        buy_s = 400000 if d_idx == 18 else 50000
                        sell_s = 100000 if d_idx == 18 else 200000
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3003','Foreign_Investor',?,?)", (d_iso, buy_s, sell_s))
                    elif sid == "3004":  # neutral
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3004','Foreign_Investor',100000,100000)", (d_iso,))
                    elif sid == "3005":  # normal_sell (m1 < 0, m5 < 0, death)
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3005','Foreign_Investor',50000,400000)", (d_iso,))
                    elif sid == "3006":  # strong_sell via high_risk
                        conn.execute("INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'3006','Foreign_Investor',50000,500000)", (d_iso,))
            # TDCC snapshots for 3006 high_risk
            for t_i, td in enumerate((days[5], days[10])):
                conn.execute("INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,'3006','1',?,20.0,1000)", (td.isoformat(), 1000 + t_i * 500))
                conn.execute("INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,'3006','17',?,100.0,5000)", (td.isoformat(), 2000 + t_i * 800))
            conn.commit()
            conn.close()

            report = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=target_d.isoformat(),
                end_date=target_d.isoformat(),
                strategies=["generate_signal"],
            )
            sub_b = report["strategies"]["generate_signal"]["sub_buckets"]

            # Compute scalar reference labels directly via screening_engine.generate_signal
            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    seven_map = {
                        x["stock_id"]: x
                        for x in screening_seven_factors(db, target_d, min_volume=1000, consecutive_days=3, use_branch=True, strict_recency=True)
                    }
                    hr_map = {
                        x["stock_id"]: x
                        for x in screening_high_risk(db, target_d, lookback_short=5, rise_threshold_pct=10.0, min_volume=1000, use_branch_for_main=True, strict_recency=True, strict_pit=True)
                    }
                    expected_counts: dict[str, int] = {}
                    for sid in sids:
                        res = scalar_generate_signal(
                            db, sid, target_d, seven_result=seven_map.get(sid), high_risk_result=hr_map.get(sid), strict_recency=True
                        )
                        lbl = res["signal_type"]
                        expected_counts[lbl] = expected_counts.get(lbl, 0) + 1
            finally:
                eng.dispose()

            # Assert all 6 labels appeared and bulk counts match scalar bit-for-bit!
            self.assertEqual(set(expected_counts.keys()), {"strong_buy", "normal_buy", "observe_buy", "neutral", "normal_sell", "strong_sell"})
            for lbl, cnt in expected_counts.items():
                self.assertIn(lbl, sub_b, f"missing label {lbl} in sub_buckets")
                self.assertEqual(sub_b[lbl]["horizons"]["1d"]["sample_count"], cnt, f"count mismatch for {lbl}")

    def test_full_22_strategy_end_to_end_schema_and_strict_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "full22.db"
            _build_rich_fixture(db_path, num_days=115)

            report = run_full_strategy_regression(db_path)

            # Top-level schema verification (PROJECT.md §2)
            self.assertEqual(report["schema_version"], SCHEMA_VERSION)
            self.assertTrue(report["database_unchanged"])
            self.assertEqual(report["database_sha256_before"], report["database_sha256_after"])
            for top_key in (
                "schema_version", "generated_at", "as_of", "database_sha256_before",
                "database_sha256_after", "database_unchanged", "coverage", "methodology",
                "benchmark", "strategies", "strategy_lab_variants",
            ):
                self.assertIn(top_key, report)

            # Benchmark 1d decomposition keys
            b1d = report["benchmark"]["horizons"]["1d"]
            for bk in ("close_to_close_pct", "overnight_gap_pct", "open_to_close_pct", "avg_return_pct"):
                self.assertIn(bk, b1d)

            # Exact 22 canonical strategy IDs & 28 Strategy Lab variants
            self.assertEqual(list(report["strategies"].keys()), list(CANONICAL_STRATEGY_IDS))
            self.assertEqual(len(report["strategy_lab_variants"]), len(strategy_lab.STRATEGIES))
            self.assertEqual(len(report["strategy_lab_variants"]), 28)

            base_h_keys = {
                "sample_count", "win_rate_pct", "win_rate_ci95", "avg_gross_return_pct",
                "avg_net_return_pct", "median_net_return_pct", "p10_net_return_pct",
                "worst_net_return_pct", "benchmark_return_pct", "excess_return_pct",
                "profit_factor", "payoff_ratio", "daily_t_stat", "exit_day_count",
                "sleeve_max_drawdown_pct", "annualized_sharpe", "annualized_sortino",
                "stress_avg_net_return_pct", "stress_pass",
            }
            extra_1d_keys = {
                "close_to_close_hit_rate_pct", "close_to_close_avg_pct",
                "overnight_gap_avg_pct", "open_to_close_gross_avg_pct",
            }
            for sid in CANONICAL_STRATEGY_IDS:
                s = report["strategies"][sid]
                for k in (
                    "strategy_id", "display_name", "category", "direction", "status",
                    "data_window", "skipped_counts", "horizons", "managed_metrics",
                    "cross_sectional", "portfolio_diagnostics", "by_regime", "by_year",
                    "positive_years", "years_tested", "sub_buckets",
                ):
                    self.assertIn(k, s, f"{sid} missing {k}")
                self.assertIsInstance(s["by_regime"], dict, f"{sid} by_regime must be dict")
                self.assertIsInstance(s["by_year"], dict, f"{sid} by_year must be dict")
                for r_key, r_entry in s["by_regime"].items():
                    self.assertIsInstance(r_key, str)
                    self.assertIsInstance(r_entry, dict)
                    self.assertEqual(r_entry.get("regime"), r_key)
                for y_key, y_entry in s["by_year"].items():
                    self.assertIsInstance(y_key, str)
                    self.assertIsInstance(y_entry, dict)
                    self.assertEqual(str(y_entry.get("year")), y_key)
                self.assertIn(s["status"], {"ready", "insufficient", "unavailable"})
                self.assertEqual(set(s["horizons"].keys()), {"1d", "3d", "5d", "10d", "20d"})
                self.assertTrue(base_h_keys | extra_1d_keys <= set(s["horizons"]["1d"].keys()))
                for hk in ("3d", "5d", "10d", "20d"):
                    self.assertTrue(base_h_keys <= set(s["horizons"][hk].keys()))
                if sid in STRATEGY_LAB_FAMILY_IDS:
                    self.assertIsNotNone(s["managed_metrics"])
                    self.assertIsNone(s["cross_sectional"])
                else:
                    self.assertIsNotNone(s["cross_sectional"])

            # Verify strict JSON serialization (allow_nan=False) and Markdown rendering
            dumped = json.dumps(report, ensure_ascii=False, allow_nan=False)
            self.assertIn('"strategy-regression-v1"', dumped)
            md = render_regression_markdown(report)
            self.assertIn("# Multi-Strategy Historical Regression Report", md)
            self.assertIn("`strategy_lab:market_view`", md)
            self.assertIn("`etf_recommendations`", md)

    def test_etf_recommendations_6char_pricing_pit_market_view_and_unavailable_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "etf_ok.db"
            _build_rich_fixture(db_path, num_days=115)
            rep = run_full_strategy_regression(db_path, strategies=["etf_recommendations"])
            etf_s = rep["strategies"]["etf_recommendations"]
            self.assertNotEqual(etf_s["status"], "unavailable")
            # Because PIT market_view was injected for 2330/2454/2382, ETFs are actively recommended (not 100% 資料待補)!
            self.assertGreater(etf_s["data_window"]["signal_count"], 0)
            self.assertIn("active_etf", etf_s["sub_buckets"])
            self.assertGreater(etf_s["sub_buckets"]["active_etf"]["horizons"]["1d"]["sample_count"], 0)
            self.assertTrue(
                "優先布局" in etf_s["sub_buckets"] or "分批觀察" in etf_s["sub_buckets"],
                f"Expected actionable ETF recommendations via PIT market_view, got {list(etf_s['sub_buckets'])}",
            )

            # Now remove all ETF rows from kline_technical -> graceful unavailable!
            conn = sqlite3.connect(str(db_path))
            conn.execute("DELETE FROM kline_technical WHERE stock_id IN ('0050', '00981A')")
            conn.commit()
            conn.close()
            rep_no_px = run_full_strategy_regression(db_path, strategies=["etf_recommendations"])
            self.assertEqual(rep_no_px["strategies"]["etf_recommendations"]["status"], "unavailable")
            self.assertEqual(rep_no_px["strategies"]["etf_recommendations"]["reason"], "no_etf_kline_prices")

    def test_suspended_stock_excluded_from_entry_signal_and_valuation_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "susp.db"
            fx = _build_rich_fixture(db_path, num_days=45)
            days = fx["days"]
            # Halt stock 2330 after day 10
            halt_after = days[10].isoformat()
            conn = sqlite3.connect(str(db_path))
            conn.execute("DELETE FROM kline_technical WHERE stock_id = '2330' AND date > ?", (halt_after,))
            conn.commit()
            conn.close()

            eval_d = days[30].isoformat()
            rep = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=eval_d,
                end_date=eval_d,
                strategies=["entry_signal", "valuation_engine"],
            )
            # 2330 was halted 20 days prior -> zero invalid_entry skips from halted 2330!
            self.assertEqual(rep["strategies"]["entry_signal"]["skipped_counts"]["invalid_entry"], 0)
            self.assertEqual(rep["strategies"]["valuation_engine"]["skipped_counts"]["invalid_entry"], 0)
            # Only the 5 active stocks can appear in distinct_stocks (<= 5)
            self.assertLessEqual(rep["strategies"]["entry_signal"]["data_window"]["distinct_stocks"], 5)
            self.assertLessEqual(rep["strategies"]["valuation_engine"]["data_window"]["distinct_stocks"], 5)

    def test_1000x_share_vs_lot_unit_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "units.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 30)
            conn = sqlite3.connect(str(db_path))
            for sid in ("2330", "2317"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
            for d_idx, d_obj in enumerate(days):
                d_iso = d_obj.isoformat()
                px = round(100.0 + d_idx * 0.5, 2)
                for sid in ("2330", "2317"):
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,2000)",
                        (d_iso, sid, px, px + 1.0, px - 1.0, px),
                    )
                # 2330: 5,000,000 shares (= 5,000 lots >= min_net=2000 lots) => triggers swing_main
                # 2317: 5,000 shares (= 5 lots << min_net=2000 lots) => MUST NOT trigger swing_main!
                if d_idx == 20:
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'2330','Foreign_Investor',5000000,0)",
                        (d_iso,),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'2317','Foreign_Investor',5000,0)",
                        (d_iso,),
                    )
            conn.commit()
            conn.close()

            target_iso = days[20].isoformat()
            rep = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=target_iso,
                end_date=target_iso,
                strategies=["swing_main"],
            )
            sm = rep["strategies"]["swing_main"]
            self.assertEqual(sm["data_window"]["signal_count"], 1)
            self.assertEqual(sm["data_window"]["distinct_stocks"], 1)

    def test_minimal_2table_db_and_warmup_start_date_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "minimal.db"
            days = _trading_days(date(2024, 1, 2), 320)
            conn = sqlite3.connect(str(db_path))
            # Create ONLY stock_basic and minimal kline_technical (no kd_k, no ma20, no auxiliary tables!)
            conn.execute("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)")
            conn.execute(
                "CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
            )
            conn.execute("INSERT INTO stock_basic VALUES ('2330', 'TSMC', 'Semi')")
            px = 100.0
            for idx, d_obj in enumerate(days):
                px = round(px * 1.0018, 2)
                conn.execute(
                    "INSERT INTO kline_technical VALUES (?, '2330', ?, ?, ?, ?, 3000)",
                    (d_obj.isoformat(), round(px * 0.998, 2), round(px * 1.003, 2), round(px * 0.995, 2), px),
                )
            conn.commit()
            conn.close()

            start_d = days[270].isoformat()
            rep = run_full_strategy_regression(db_path, start_date=start_d)
            self.assertTrue(rep["database_unchanged"])
            # Missing tables appear cleanly with rows=0
            self.assertEqual(rep["coverage"]["daily_chip"]["rows"], 0)
            self.assertEqual(rep["coverage"]["etf_holdings"]["rows"], 0)
            # annual_high_proximity requires 252 bars => proves warmup before start_date was loaded!
            ahp = rep["strategies"]["strategy_lab:annual_high_proximity"]
            self.assertGreater(ahp["data_window"]["signal_count"], 0)
            self.assertGreaterEqual(ahp["data_window"]["first_date"], start_d)
            # Screeners needing missing tables degrade cleanly to unavailable
            self.assertEqual(rep["strategies"]["key_branch"]["status"], "unavailable")
            self.assertEqual(rep["strategies"]["etf_recommendations"]["status"], "unavailable")

    def test_include_adjusted_fail_soft_and_ex_dividend_sensitivity(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "exdiv.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 40)
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2603', 'Evergreen', 'Ship')")
            # Steady rise days 0..24, then raw -10% ex-div drop on day 26 (while adj_close stays flat at 90!)
            for idx, d_obj in enumerate(days):
                if idx <= 25:
                    raw_c = 100.0 + idx * 0.5
                    raw_o = raw_c
                else:
                    # Ex-dividend drop of exact -10% overnight at idx=26
                    raw_c = round((100.0 + 25 * 0.5) * 0.90, 4)
                    raw_o = raw_c
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2603',?,?,?,?,2000)",
                    (d_obj.isoformat(), raw_o, raw_c * 1.005, raw_c * 0.995, raw_c),
                )
            conn.commit()
            conn.close()

            # 1) Fail-soft when kline_adjusted_research does not exist
            rep_missing = run_full_strategy_regression(
                db_path, strategies=["strategy_lab:market_view"], include_adjusted=True
            )
            self.assertEqual(rep_missing["methodology"]["adjusted_data_status"], "unavailable")
            self.assertEqual(rep_missing["adjusted_comparison"]["status"], "unavailable")

            # 2) Populate kline_adjusted_research where adj_close removes the exact -10% ex-dividend drop!
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE kline_adjusted_research (stock_id TEXT, date TEXT, adj_close REAL, dividend REAL, split_ratio REAL)"
            )
            for idx, d_obj in enumerate(days):
                if idx <= 25:
                    raw_c = 100.0 + idx * 0.5
                    adj_c = round(raw_c * 0.90, 6)
                    div = 0.0
                else:
                    raw_c = round((100.0 + 25 * 0.5) * 0.90, 4)
                    adj_c = raw_c
                    div = 11.25 if idx == 26 else 0.0
                conn.execute(
                    "INSERT INTO kline_adjusted_research VALUES ('2603', ?, ?, ?, 1.0)",
                    (d_obj.isoformat(), adj_c, div),
                )
            conn.commit()
            conn.close()

            # Evaluate single signal date idx=24 -> entry at idx=25 (pre-ex-div), 1d exit at idx=25 (0%), 5d exit at idx=29 (post-ex-div!)
            sig_iso = days[24].isoformat()
            rep_raw = run_full_strategy_regression(
                db_path, start_date=sig_iso, end_date=sig_iso, strategies=["strategy_lab:market_view"], include_adjusted=False
            )
            rep_adj = run_full_strategy_regression(
                db_path, start_date=sig_iso, end_date=sig_iso, strategies=["strategy_lab:market_view"], include_adjusted=True
            )
            self.assertEqual(rep_adj["methodology"]["adjusted_data_status"], "applied")
            raw_5d_gross = rep_raw["strategies"]["strategy_lab:market_view"]["horizons"]["5d"]["avg_gross_return_pct"]
            adj_5d_gross = rep_adj["strategies"]["strategy_lab:market_view"]["horizons"]["5d"]["avg_gross_return_pct"]
            self.assertAlmostEqual(raw_5d_gross, -10.0, places=2)
            self.assertAlmostEqual(adj_5d_gross, 0.0, places=2)

    def test_pit_invariance_future_append_cache_poison_filing_lag_and_tdcc(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_base = Path(tmp) / "pit_base.db"
            db_mut = Path(tmp) / "pit_mut.db"
            fx = _build_rich_fixture(db_base, num_days=100)
            days = fx["days"]
            cutoff = days[-1]
            eval_end = days[-10]

            # Copy base DB to db_mut and inject extreme future rows + poisoned caches + unlagged filings + Friday TDCC!
            db_mut.write_bytes(db_base.read_bytes())
            conn = sqlite3.connect(str(db_mut))
            try:
                # 1. Poison undated mutable caches: branch_point_nature & valuation_snapshot
                conn.execute(
                    "INSERT OR REPLACE INTO branch_point_nature (securities_trader_id, securities_trader, nature) "
                    "VALUES ('1020', '合庫總公司', '隔日沖')"
                )
                conn.execute(
                    "INSERT OR REPLACE INTO valuation_snapshot (stock_id, as_of, tier, status, current_close) "
                    "VALUES ('2330', '2026-12-31', '瘋狂', 'ok_own_pe', 9999.0)"
                )
                # 2. Extreme future rows after cutoff across kline, institutional, daily_chip, etf_holdings, monthly_pe
                future_d = (cutoff + timedelta(days=5)).isoformat()
                for sid, _, _, _ in fx["stocks"]:
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d,ma20,ma20_slope_pct) "
                        "VALUES (?,?,9000,9500,8500,9200,999999,99,1,9000,50.0)",
                        (future_d, sid),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Foreign_Investor',999000000,0)",
                        (future_d, sid),
                    )
                    conn.execute(
                        "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) "
                        "VALUES (?,?,'9999','FakeFuture',9000,99999,0)",
                        (future_d, sid),
                    )
                    conn.execute(
                        "INSERT INTO monthly_pe (ym,stock_id,close_avg,ttm_eps,pe) VALUES ('2026-12',?,9000,1.0,190.0)",
                        (sid,),
                    )
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) "
                    "VALUES (?,'00981A','2303','聯電',100.0,9999999)",
                    (future_d,),
                )
                # 3. Unlagged filing on cutoff month (revenue_month = cutoff.month is not filed until 10th of next month!)
                conn.execute(
                    "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) "
                    "VALUES (?,'2330',999999999,?,?,999.0)",
                    (date(cutoff.year, cutoff.month, 1).isoformat(), cutoff.year, cutoff.month),
                )
                # 3b. Unlagged quarterly_eps: Q1 2025 (date=2025-03-31) is NOT filed until 2025-05-15 > eval_end!
                conn.execute(
                    "INSERT INTO quarterly_eps (date,stock_id,eps_basic,eps_diluted,source,year,quarter) "
                    "VALUES ('2025-03-31','2330',999.0,999.0,'unlagged',2025,1)"
                )
                # 4. Same-day TDCC snapshot on eval_end (strict_pit=True must exclude date == as_of!)
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                    "VALUES (?,'2330','1',999999,99.0,999999)",
                    (eval_end.isoformat(),),
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                    "VALUES (?,'2330','17',999999,100.0,999999)",
                    (eval_end.isoformat(),),
                )
                conn.commit()
            finally:
                conn.close()

            target_strats = [
                "strategy_lab:breakout",
                "strategy_lab:market_view",
                "rising_storm",
                "high_risk",
                "triple_confirmation",
                "seven_factors",
                "generate_signal",
                "key_branch",
                "entry_signal",
                "valuation_engine",
                "etf_recommendations",
            ]
            rep_base = run_full_strategy_regression(
                db_base, as_of=cutoff.isoformat(), start_date=days[75].isoformat(), end_date=eval_end.isoformat(), strategies=target_strats
            )
            rep_mut = run_full_strategy_regression(
                db_mut, as_of=cutoff.isoformat(), start_date=days[75].isoformat(), end_date=eval_end.isoformat(), strategies=target_strats
            )

            # Future kline/flow/etf/pe rows > as_of must NOT leak into coverage either!
            self.assertEqual(rep_base["coverage"]["kline_technical"], rep_mut["coverage"]["kline_technical"])
            self.assertEqual(rep_base["coverage"]["institutional_daily"], rep_mut["coverage"]["institutional_daily"])
            self.assertEqual(rep_base["coverage"]["daily_chip"], rep_mut["coverage"]["daily_chip"])
            self.assertEqual(rep_base["coverage"]["etf_holdings"], rep_mut["coverage"]["etf_holdings"])
            self.assertEqual(rep_base["coverage"]["monthly_pe"], rep_mut["coverage"]["monthly_pe"])

            # Every strategy's metrics, signals, and IC must be 100% invariant!
            for sid in target_strats:
                self.assertEqual(
                    rep_base["strategies"][sid]["horizons"],
                    rep_mut["strategies"][sid]["horizons"],
                    f"PIT drift detected in {sid} horizons!",
                )
                self.assertEqual(
                    rep_base["strategies"][sid]["cross_sectional"],
                    rep_mut["strategies"][sid]["cross_sectional"],
                    f"PIT drift detected in {sid} cross_sectional!",
                )
                self.assertEqual(
                    rep_base["strategies"][sid]["data_window"]["signal_count"],
                    rep_mut["strategies"][sid]["data_window"]["signal_count"],
                    f"PIT drift detected in {sid} signal_count!",
                )

    def test_read_only_wal_checkpointed_and_active_nonempty_wal_and_mutation_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Checkpointed WAL DB => ?mode=ro&immutable=1, zero -wal/-shm sidecars created!
            db_cp = Path(tmp) / "checkpointed.db"
            _build_rich_fixture(db_cp, num_days=30)
            conn = sqlite3.connect(str(db_cp))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            wal_cp = db_cp.with_name(f"{db_cp.name}-wal")
            shm_cp = db_cp.with_name(f"{db_cp.name}-shm")
            self.assertFalse(wal_cp.exists())
            self.assertFalse(shm_cp.exists())

            rep_cp = run_full_strategy_regression(db_cp, strategies=["strategy_lab:market_view"])
            self.assertTrue(rep_cp["database_unchanged"])
            self.assertIn("immutable=1", rep_cp["database_integrity"]["open_mode"])
            self.assertFalse(wal_cp.exists())
            self.assertFalse(shm_cp.exists())

            # 2. Direct write attempt through create_read_only_engine MUST fail!
            eng = create_read_only_engine(db_cp)
            try:
                with Session(eng) as db:
                    with self.assertRaises(DBAPIError):
                        db.execute(text("INSERT INTO stock_basic (stock_id, name) VALUES ('9999', 'Bad')"))
            finally:
                eng.dispose()

            # 3. Active non-empty -wal DB => ?mode=ro reads WAL-only rows & leaves DB + WAL unchanged!
            db_wal = Path(tmp) / "active_wal.db"
            _build_rich_fixture(db_wal, num_days=30)
            conn_w = sqlite3.connect(str(db_wal))
            conn_w.execute("PRAGMA journal_mode=WAL")
            conn_w.execute("PRAGMA wal_autocheckpoint=0")
            conn_w.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('9876', 'WalOnly', 'Semi')")
            conn_w.execute(
                "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) "
                "VALUES ('2025-02-10','9876',50,51,49,50,2000)"
            )
            conn_w.commit()
            wal_file = db_wal.with_name(f"{db_wal.name}-wal")
            try:
                self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
                before_hashes = _snapshot_sqlite_hashes(db_wal)
                rep_wal = run_full_strategy_regression(db_wal, strategies=["strategy_lab:market_view"])
                after_hashes = _snapshot_sqlite_hashes(db_wal)
                self.assertTrue(rep_wal["database_unchanged"])
                self.assertTrue(rep_wal["database_integrity"]["has_nonempty_wal"])
                self.assertEqual(before_hashes["db"], after_hashes["db"])
                self.assertEqual(before_hashes["wal"], after_hashes["wal"])
                # Prove WAL-only stock 9876 was visible!
                self.assertEqual(rep_wal["coverage"]["stock_basic"]["rows"], 7)
            finally:
                conn_w.close()

            # 4. Mutation detection raises RuntimeError for db, -wal, and immutable -shm changes!
            real_snap = _snapshot_sqlite_hashes
            for tamper_key in ("db", "wal", "shm"):
                call_n = {"n": 0}

                def _tampered_snap(p: Path, _k: str = tamper_key, _c: dict = call_n) -> dict[str, str | None]:
                    res = real_snap(p)
                    _c["n"] += 1
                    if _c["n"] == 2:
                        res[_k] = "0" * 64
                    return res

                with mock.patch("backend.services.strategy_regression._snapshot_sqlite_hashes", side_effect=_tampered_snap):
                    with self.assertRaisesRegex(RuntimeError, "mutation"):
                        run_full_strategy_regression(db_cp, strategies=["strategy_lab:market_view"])

    def test_cli_happy_path_and_all_error_exit_codes(self):
        env = {**os.environ, "SCHEDULER_ENABLED": "false"}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            db_path = tmp_p / "cli_fixture.db"
            out_dir = tmp_p / "out"
            _build_rich_fixture(db_path, num_days=45)

            # 1. Happy path
            proc = subprocess.run(
                [
                    sys.executable,
                    str(CLI_SCRIPT),
                    "--database", str(db_path),
                    "--output-dir", str(out_dir),
                    "--strategies", "strategy_lab:breakout,strategy_lab:market_view,rising_storm",
                    "--min-stock-count", "1",
                ],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
            json_file = out_dir / "regression_report.json"
            md_file = out_dir / "regression_report.md"
            self.assertTrue(json_file.is_file())
            self.assertTrue(md_file.is_file())
            parsed = json.loads(json_file.read_text(encoding="utf-8"))
            self.assertEqual(parsed["schema_version"], SCHEMA_VERSION)
            self.assertTrue(parsed["database_unchanged"])
            self.assertEqual(
                list(parsed["strategies"].keys()),
                ["strategy_lab:breakout", "strategy_lab:market_view", "rising_storm"],
            )
            md_text = md_file.read_text(encoding="utf-8")
            self.assertIn("# Multi-Strategy Historical Regression Report", md_text)
            self.assertIn("strategy_lab:breakout", md_text)

            # 2. Missing DB -> nonzero
            p_miss = subprocess.run(
                [sys.executable, str(CLI_SCRIPT), "--database", str(tmp_p / "nope.db"), "--output-dir", str(tmp_p / "o1")],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_miss.returncode, 0)

            # 3. Corrupt non-SQLite file -> nonzero
            bad_db = tmp_p / "corrupt.db"
            bad_db.write_bytes(b"not a valid sqlite database file at all")
            p_corrupt = subprocess.run(
                [sys.executable, str(CLI_SCRIPT), "--database", str(bad_db), "--output-dir", str(tmp_p / "o2")],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_corrupt.returncode, 0)

            # 4. Invalid date format -> nonzero
            p_baddate = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(tmp_p / "o3"),
                    "--as-of", "2026-02-30",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_baddate.returncode, 0)

            # 5. Inverted date order -> nonzero
            p_inv = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(tmp_p / "o4"),
                    "--start-date", "2026-05-01", "--end-date", "2026-04-01",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_inv.returncode, 0)

            # 6. Unknown strategy ID -> nonzero & stderr lists valid IDs
            p_unk = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(tmp_p / "o5"),
                    "--strategies", "nonexistent_strategy",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_unk.returncode, 0)
            self.assertIn("strategy_lab:breakout", p_unk.stderr)

            # 7. Empty --strategies "" -> nonzero
            p_empty_s = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(tmp_p / "o6"),
                    "--strategies", "",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_empty_s.returncode, 0)

            # 8. stock_count < min_stock_count -> nonzero
            p_min = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(tmp_p / "o7"),
                    "--min-stock-count", "99999",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(p_min.returncode, 0)

            # 9. --output-dir pointing to an existing regular file -> exit 1 with clean Error, zero traceback
            reg_file = tmp_p / "not_a_dir.txt"
            reg_file.write_text("existing regular file", encoding="utf-8")
            p_odir_file = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT),
                    "--database", str(db_path), "--output-dir", str(reg_file),
                    "--strategies", "strategy_lab:market_view",
                ],
                capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            )
            self.assertEqual(p_odir_file.returncode, 1)
            self.assertIn("Error:", p_odir_file.stderr)
            self.assertNotIn("Traceback", p_odir_file.stderr)

    def test_strategy_lab_distribution_warning_avoidance_and_api_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Empty DB with min_stock_count=0 succeeds cleanly with unavailable strategies; min_stock_count=1 raises
            empty_db = Path(tmp) / "empty.db"
            _create_all_tables(empty_db)
            rep_empty = run_full_strategy_regression(empty_db, strategies=["strategy_lab:distribution_warning"])
            self.assertTrue(rep_empty["database_unchanged"])
            self.assertEqual(rep_empty["strategies"]["strategy_lab:distribution_warning"]["status"], "unavailable")
            with self.assertRaises(RuntimeError):
                run_full_strategy_regression(empty_db, min_stock_count=1)
            with self.assertRaises(ValueError):
                run_full_strategy_regression(empty_db, horizons=(0, 5))
            with self.assertRaises(ValueError):
                run_full_strategy_regression(empty_db, min_stock_count=-1)
            with self.assertRaises(ValueError):
                run_full_strategy_regression(empty_db, start_date="2025-05-01", as_of="2025-04-01")

            # 2. Deterministic distribution_warning signal (ret5 >= 10%, vol_ratio >= 1.5, close < open) -> drop -5%
            dw_db = Path(tmp) / "dw.db"
            _create_all_tables(dw_db)
            days = _trading_days(date(2025, 1, 2), 40)
            conn = sqlite3.connect(str(dw_db))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi')")
            for i, d_obj in enumerate(days):
                if i < 20:
                    o, h, l, c, v = 100.0, 101.0, 99.0, 100.0, 1000
                elif i < 24:
                    c = 100.0 + (i - 19) * 4.0
                    o, h, l, v = c - 1.0, c + 1.0, c - 2.0, 1200
                elif i == 24:
                    # ret5 >= 10% (115/100=+15%), vol_ratio >= 1.5 (3000/1040), black K (close 115 < open 120)
                    o, h, l, c, v = 120.0, 121.0, 114.0, 115.0, 3000
                elif i == 25:
                    # Entry open=110 (gap -4.348%), close=104.5 (-5.0% open-to-close => +5.0% avoid!)
                    o, h, l, c, v = 110.0, 111.0, 104.0, 104.5, 1500
                else:
                    o, h, l, c, v = 104.5, 105.0, 104.0, 104.5, 1000
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,?)",
                    (d_obj.isoformat(), o, h, l, c, v),
                )
            conn.commit()
            conn.close()

            rep_dw = run_full_strategy_regression(dw_db, strategies=["strategy_lab:distribution_warning"])
            dw_s = rep_dw["strategies"]["strategy_lab:distribution_warning"]
            h1 = dw_s["horizons"]["1d"]
            self.assertEqual(h1["sample_count"], 1)
            self.assertEqual(h1["avg_gross_return_pct"], 5.0)
            self.assertEqual(h1["avg_net_return_pct"], 5.0)  # zero fabricated short costs!
            self.assertAlmostEqual(h1["overnight_gap_avg_pct"], round((110.0 / 115.0 - 1.0) * 100.0, 3), places=3)
            self.assertIsNone(h1["stress_avg_net_return_pct"])
            self.assertIsNone(h1["stress_pass"])
            self.assertIsNone(dw_s["managed_metrics"]["stress_avg_net_return_pct"])
            self.assertIsNone(dw_s["managed_metrics"]["stress_pass"])

    def test_market_view_end_to_end_mixed_leg_stress_monotonicity_and_horizon_discontinuity(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "mv_mono.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 45)
            conn = sqlite3.connect(str(db_path))
            for sid in ("2330", "2317"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
            # 2330: steady uptrend (bullish market_view), modest +1.5% on t+1 open->close
            # 2317: steady downtrend (bearish market_view), then rallies +6% on t+1 open->close (deep avoid loss!)
            # plus a +40% discontinuity at idx=36 to verify horizon-level discontinuity counting
            px_a = 100.0
            px_b = 100.0
            for idx, d_obj in enumerate(days):
                if idx < 30:
                    px_a = round(px_a * 1.008, 2)
                    px_b = round(px_b * 0.992, 2)
                    oa, ca = round(px_a * 0.999, 2), px_a
                    ob, cb = round(px_b * 1.001, 2), px_b
                elif idx == 30:
                    oa, ca = round(px_a, 2), round(px_a * 1.015, 2)
                    ob, cb = round(px_b, 2), round(px_b * 1.06, 2)
                    px_a, px_b = ca, cb
                elif idx == 36:
                    # +40% jump discontinuity on 2330 (within 10d horizon of idx=29!)
                    px_a = round(px_a * 1.40, 2)
                    oa, ca = px_a, px_a
                    ob, cb = px_b, px_b
                else:
                    oa, ca = px_a, px_a
                    ob, cb = px_b, px_b
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,2000)",
                    (d_obj.isoformat(), oa, max(oa, ca) * 1.005, min(oa, ca) * 0.995, ca),
                )
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2317',?,?,?,?,2000)",
                    (d_obj.isoformat(), ob, max(ob, cb) * 1.005, min(ob, cb) * 0.995, cb),
                )
            conn.commit()
            conn.close()

            sig_iso = days[29].isoformat()
            rep = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=sig_iso,
                end_date=sig_iso,
                strategies=["strategy_lab:market_view"],
            )
            mv = rep["strategies"]["strategy_lab:market_view"]
            h1 = mv["horizons"]["1d"]
            self.assertEqual(h1["sample_count"], 2)
            self.assertEqual(mv["sub_buckets"]["bullish"]["horizons"]["1d"]["sample_count"], 1)
            self.assertEqual(mv["sub_buckets"]["bearish"]["horizons"]["1d"]["sample_count"], 1)
            self.assertLess(h1["avg_net_return_pct"], 0.0)
            self.assertLess(h1["stress_avg_net_return_pct"], h1["avg_net_return_pct"])
            self.assertAlmostEqual(
                h1["stress_avg_net_return_pct"],
                round(h1["avg_net_return_pct"] - 0.10, 3),
                places=2,
            )
            self.assertIs(h1["stress_pass"], False)
            # 2330 entered cleanly on idx=30, then hit +40% discontinuity at idx=36 (inside 10d/20d horizon)
            self.assertGreaterEqual(mv["skipped_counts"]["discontinuity_quarantine"], 1)

    def test_mixed_horizon_walk_forward_benchmark_order_invariance_and_by_year_parity(self):
        # (a) Mixed 10d/20d DataFrame row-order invariance in _summarize_variant_dataframe
        row_20d = {
            "signal_date": "2024-02-01",
            "exit_date": "2024-03-01",
            "direction": "long",
            "primary_horizon": 20,
            "holding_bars": 20.0,
            "return_pct": 4.0,
            "gross_return_pct": 4.8,
            "mfe_pct": 5.0,
            "mae_pct": -1.0,
            "exit_reason": "time_stop",
            "return_10d_pct": 2.0,
            "gross_return_10d_pct": 2.8,
            "exit_date_10d": "2024-02-15",
            "return_20d_pct": 4.0,
            "gross_return_20d_pct": 4.8,
            "exit_date_20d": "2024-03-01",
        }
        row_10d = {
            "signal_date": "2023-02-01",
            "exit_date": "2023-02-15",
            "direction": "long",
            "primary_horizon": 10,
            "holding_bars": 10.0,
            "return_pct": 1.0,
            "gross_return_pct": 1.8,
            "mfe_pct": 2.0,
            "mae_pct": -0.5,
            "exit_reason": "time_stop",
            "return_10d_pct": 1.0,
            "gross_return_10d_pct": 1.8,
            "exit_date_10d": "2023-02-15",
            "return_20d_pct": 2.0,
            "gross_return_20d_pct": 2.8,
            "exit_date_20d": "2023-03-01",
        }
        bench_by_h = {
            10: {"2023-02-01": 1.0, "2024-02-01": 1.0},
            20: {"2023-02-01": 4.0, "2024-02-01": 4.0},
        }
        _, m_a = _summarize_variant_dataframe(
            pd.DataFrame([row_20d, row_10d]), "long", (10, 20), bench_by_h, include_managed=True
        )
        _, m_b = _summarize_variant_dataframe(
            pd.DataFrame([row_10d, row_20d]), "long", (10, 20), bench_by_h, include_managed=True
        )
        self.assertEqual(m_a["benchmark_return_pct"], 2.5)
        self.assertEqual(m_a["excess_return_pct"], 0.0)
        self.assertEqual(m_b["benchmark_return_pct"], 2.5)
        self.assertEqual(m_b["excess_return_pct"], 0.0)

        # (b) Multi-year WF fixture selecting breakout_hold20 (primary_horizon=20 != base 10):
        # managed_metrics and single-year by_year[0] must match identically on benchmark, excess, and MDD!
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wf_hold20.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2022, 1, 3), 760)  # covers 2022, 2023, 2024
            conn = sqlite3.connect(str(db_path))
            sids = [f"40{i:02d}" for i in range(1, 13)]
            for sid in sids:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Tech')", (sid, sid))
            for s_idx, sid in enumerate(sids):
                px = 50.0 + s_idx * 3.0
                for d_idx, d_obj in enumerate(days):
                    # Periodic clean breakout spikes followed by strong 20d continuation so hold20 beats base 10d!
                    cycle = (d_idx + s_idx * 5) % 45
                    if cycle == 30:
                        drift = 0.045
                        vol = 9000
                    elif 31 <= cycle <= 44:
                        drift = 0.008
                        vol = 3000
                    else:
                        drift = 0.001
                        vol = 2000
                    o = round(px * (1.0 + drift * 0.2), 2)
                    c = round(px * (1.0 + drift), 2)
                    h = round(max(o, c) * 1.008, 2)
                    l = round(min(o, c) * 0.992, 2)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                        (d_obj.isoformat(), sid, o, h, l, c, vol),
                    )
                    px = c
            conn.commit()
            conn.close()

            rep = run_full_strategy_regression(db_path, strategies=["strategy_lab:breakout"])
            brk = rep["strategies"]["strategy_lab:breakout"]
            mm = brk["managed_metrics"]
            self.assertEqual(mm["selection_mode"], "walk_forward_oos")
            self.assertTrue(
                any(s.get("selected_strategy_id") == "breakout_hold20" for s in (mm.get("selections") or [])),
                f"Expected breakout_hold20 selection, got {mm.get('selections')}",
            )
            self.assertIsInstance(brk["by_year"], dict)
            self.assertIsInstance(brk["by_regime"], dict)
            self.assertGreaterEqual(len(brk["by_year"]), 1)
            # Weighted mean of by_year benchmark/excess must match managed_metrics
            tot_n = sum(y["sample_count"] for y in brk["by_year"].values())
            self.assertEqual(tot_n, mm["sample_count"])
            w_bench = sum(y["benchmark_return_pct"] * y["sample_count"] for y in brk["by_year"].values()) / tot_n
            w_excess = sum(y["excess_return_pct"] * y["sample_count"] for y in brk["by_year"].values()) / tot_n
            self.assertAlmostEqual(mm["benchmark_return_pct"], w_bench, places=2)
            self.assertAlmostEqual(mm["excess_return_pct"], w_excess, places=2)

            # Single OOS test year (2023 selecting breakout_hold20): managed_metrics == by_year["2023"] identically!
            rep_1yr = run_full_strategy_regression(
                db_path, as_of="2023-12-29", strategies=["strategy_lab:breakout"]
            )
            brk1 = rep_1yr["strategies"]["strategy_lab:breakout"]
            mm1 = brk1["managed_metrics"]
            self.assertEqual(mm1["selection_mode"], "walk_forward_oos")
            self.assertIsInstance(brk1["by_year"], dict)
            self.assertEqual(list(brk1["by_year"].keys()), ["2023"])
            self.assertEqual(mm1["selections"][0]["selected_strategy_id"], "breakout_hold20")
            self.assertEqual(mm1["benchmark_return_pct"], brk1["by_year"]["2023"]["benchmark_return_pct"])
            self.assertEqual(mm1["excess_return_pct"], brk1["by_year"]["2023"]["excess_return_pct"])
            self.assertEqual(mm1["sleeve_max_drawdown_pct"], brk1["by_year"]["2023"]["sleeve_max_drawdown_pct"])

    def test_next_day_pressure_single_day_and_short_window_with_warmup_bars(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ndp_win.db"
            fx = _build_rich_fixture(db_path, num_days=115)
            days = fx["days"]
            surge_d = days[89].isoformat()
            end_4d = days[92].isoformat()

            # Single-day window [surge_d, surge_d] with 89 warmup bars MUST fire!
            rep_1d = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=surge_d,
                end_date=surge_d,
                strategies=["next_day_pressure"],
            )
            ndp_1d = rep_1d["strategies"]["next_day_pressure"]
            self.assertNotEqual(ndp_1d["status"], "unavailable")
            self.assertEqual(ndp_1d["data_window"]["evaluated_dates"], 1)
            self.assertGreaterEqual(ndp_1d["data_window"]["signal_count"], 1)
            self.assertIn("institutional_overheat", ndp_1d["sub_buckets"])

            # 4-day window [surge_d, surge_d+3] MUST NOT drop first 4 dates or return unavailable!
            rep_4d = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=surge_d,
                end_date=end_4d,
                strategies=["next_day_pressure"],
            )
            ndp_4d = rep_4d["strategies"]["next_day_pressure"]
            self.assertNotEqual(ndp_4d["status"], "unavailable")
            self.assertEqual(ndp_4d["data_window"]["evaluated_dates"], 4)
            self.assertGreaterEqual(ndp_4d["data_window"]["signal_count"], 1)

    def test_etf_symbols_never_leak_into_any_equity_screener(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "etf_isolation.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 45)
            conn = sqlite3.connect(str(db_path))
            # Only 2330 is in stock_basic (flat, boring, low vol -> triggers no flow/surge screeners)
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')")
            conn.execute(
                "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags) "
                "VALUES ('2330', 'TSMC', 'Semi', 'AI', '[\"AI\"]')"
            )
            # 0050 and 00981A are ONLY in etf_basic (NOT stock_basic), given aggressive flows/surges/KD/chips!
            conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('0050', 'TW50', 'Yuanta', 0, 1)")
            conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('00981A', 'ActiveTW', 'Uni', 1, 1)")
            for d_idx, d_obj in enumerate(days):
                d_iso = d_obj.isoformat()
                # Flat 2330 with steady uptrend so market_view is bullish for ETF recommendation
                c2330 = round(100.0 + d_idx * 0.4, 2)
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d,ma20,ma20_slope_pct) "
                    "VALUES (?,'2330',?,?,?,?,200,50,50,?,0.2)",
                    (d_iso, c2330, c2330 * 1.005, c2330 * 0.995, c2330, c2330 * 0.98),
                )
                for eid in ("0050", "00981A"):
                    base_e = 100.0 + d_idx * 0.5
                    is_surge = d_idx == 30
                    c_e = round(base_e * 1.07, 2) if is_surge else round(base_e, 2)
                    o_e = round(base_e * 1.005, 2) if is_surge else round(base_e * 0.999, 2)
                    h_e = round(c_e * 1.005, 2)
                    l_e = round(o_e * 0.995, 2)
                    v_e = 15000 if is_surge else 3000
                    kd_k, kd_d = (60.0, 52.0) if d_idx == 30 else (45.0, 50.0)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d,ma20,ma20_slope_pct) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,0.5)",
                        (d_iso, eid, o_e, h_e, l_e, c_e, v_e, kd_k, kd_d, round(base_e * 0.96, 2)),
                    )
                    if d_idx >= 15:
                        conn.execute(
                            "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Foreign_Investor',3000000,0)",
                            (d_iso, eid),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',2000000,0)",
                            (d_iso, eid),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) "
                            "VALUES (?,?,'1020','B1',100,1500,50)",
                            (d_iso, eid),
                        )
            for t_i, td in enumerate((days[10], days[20])):
                for eid in ("0050", "00981A"):
                    conn.execute(
                        "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                        "VALUES (?,?,'1',?,20.0,1000)",
                        (td.isoformat(), eid, 1000 + t_i * 500),
                    )
                    conn.execute(
                        "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                        "VALUES (?,?,'17',?,100.0,5000)",
                        (td.isoformat(), eid, 2000 + t_i * 800),
                    )
            for eid in ("0050", "00981A"):
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) "
                    "VALUES (?,?,'2330','TSMC',100.0,500000)",
                    (days[30].isoformat(), eid),
                )
            conn.commit()
            conn.close()

            equity_screeners = [
                "rising_storm", "high_risk", "triple_confirmation", "seven_factors",
                "generate_signal", "pattern_rankings", "next_day_pressure",
                "swing_main", "key_branch", "entry_signal", "valuation_engine",
            ]
            rep = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=days[30].isoformat(),
                end_date=days[30].isoformat(),
                strategies=[*equity_screeners, "etf_recommendations"],
            )
            # Zero signals from ETFs 0050 / 00981A may leak into any flow/surge/chip equity screener!
            for sid in ("rising_storm", "high_risk", "seven_factors", "generate_signal", "next_day_pressure", "swing_main", "key_branch"):
                self.assertEqual(
                    rep["strategies"][sid]["data_window"]["signal_count"],
                    0,
                    f"ETF leaked into equity screener {sid}!",
                )
            # entry_signal may emit only 2330 (distinct_stocks <= 1), never 0050 or 00981A
            self.assertLessEqual(rep["strategies"]["entry_signal"]["data_window"]["distinct_stocks"], 1)
            # etf_recommendations MUST continue pricing both 0050 and 00981A!
            etf_s = rep["strategies"]["etf_recommendations"]
            self.assertGreaterEqual(etf_s["data_window"]["signal_count"], 2)
            self.assertIn("active_etf", etf_s["sub_buckets"])
            self.assertIn("passive_etf", etf_s["sub_buckets"])

    def test_pit_invariance_unfiled_revenue_eps_active_window_and_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_base = Path(tmp) / "pit_cov_base.db"
            db_mut = Path(tmp) / "pit_cov_mut.db"
            _create_all_tables(db_base)
            days = _trading_days(date(2025, 1, 2), 115)  # reaches ~2025-06-11
            conn = sqlite3.connect(str(db_base))
            for sid in ("2330", "2317", "2454"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
                conn.execute(
                    "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags) "
                    "VALUES (?, ?, 'Semi', 'AI', '[\"AI\"]')",
                    (sid, sid),
                )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares) "
                    "VALUES ('2025-01-01', ?, 1000000000.0, 1000000000.0)",
                    (sid,),
                )
                # Exactly 11 eligible monthly_revenue rows (2024-06..2025-04 -> all filed <= 2025-05-10)
                for yr, mo in [
                    (2024, 6), (2024, 7), (2024, 8), (2024, 9), (2024, 10), (2024, 11), (2024, 12),
                    (2025, 1), (2025, 2), (2025, 3), (2025, 4),
                ]:
                    conn.execute(
                        "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) "
                        "VALUES (?,?,1000000.0,?,?,-5.0)",
                        (f"{yr}-{mo:02d}-01", sid, yr, mo),
                    )
                conn.execute(
                    "INSERT INTO monthly_pe (ym,stock_id,close_avg,ttm_eps,pe) VALUES ('2025-04',?,100,5,20)",
                    (sid,),
                )
            for d_obj in days:
                d_iso = d_obj.isoformat()
                for sid in ("2330", "2317", "2454"):
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct) "
                        "VALUES (?,?,100,101,99,100,2000,98,0.5)",
                        (d_iso, sid),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',300000,0)",
                        (d_iso, sid),
                    )
            conn.execute(
                "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                "VALUES ('2025-05-02','2330','17',10000,100.0,5000000)"
            )
            conn.commit()
            conn.close()

            # Mutated DB appends 4 real-world post-cutoff arrivals with date <= as_of (2025-05-14)!
            # 1) Unfiled 12th monthly_revenue (May 2025, yoy=+50%, filed June 10 > May 14)
            # 2) Unfiled Q1 2025 quarterly_eps (2025-03-31, eps=+5.0, filed May 15 > May 14)
            # 3) Current-month monthly_pe (ym='2025-05' == as_of_ym)
            # 4) Same-day TDCC snapshot (date='2025-05-14' == as_of)
            db_mut.write_bytes(db_base.read_bytes())
            conn_m = sqlite3.connect(str(db_mut))
            for sid in ("2330", "2317", "2454"):
                conn_m.execute(
                    "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) "
                    "VALUES ('2025-05-01',?,1000000.0,2025,5,50.0)",
                    (sid,),
                )
                conn_m.execute(
                    "INSERT INTO quarterly_eps (date,stock_id,eps_basic,eps_diluted,source,year,quarter) "
                    "VALUES ('2025-03-31',?,5.0,5.0,'test',2025,1)",
                    (sid,),
                )
                conn_m.execute(
                    "INSERT INTO monthly_pe (ym,stock_id,close_avg,ttm_eps,pe) VALUES ('2025-05',?,100,5,20)",
                    (sid,),
                )
            conn_m.execute(
                "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                "VALUES ('2025-05-14','2330','17',12000,100.0,5000000)"
            )
            conn_m.commit()
            conn_m.close()

            as_of_iso = "2025-05-14"
            rep_base = run_full_strategy_regression(
                db_base, as_of=as_of_iso, end_date=as_of_iso, strategies=["valuation_engine", "triple_confirmation"]
            )
            rep_mut = run_full_strategy_regression(
                db_mut, as_of=as_of_iso, end_date=as_of_iso, strategies=["valuation_engine", "triple_confirmation"]
            )
            # DEFECT-5: valuation_engine & triple_confirmation status, reason, and data_window must be 100% invariant!
            self.assertEqual(rep_base["strategies"]["valuation_engine"], rep_mut["strategies"]["valuation_engine"])
            self.assertEqual(rep_base["strategies"]["triple_confirmation"], rep_mut["strategies"]["triple_confirmation"])
            self.assertEqual(rep_mut["strategies"]["valuation_engine"]["status"], "unavailable")
            self.assertEqual(rep_mut["strategies"]["triple_confirmation"]["reason"], "no_eligible_revenue_or_eps")
            # DEFECT-6: coverage for all 4 PIT-lagged tables must be 100% invariant!
            for tbl in ("monthly_revenue", "quarterly_eps", "monthly_pe", "custodian_shareholders"):
                self.assertEqual(rep_base["coverage"][tbl], rep_mut["coverage"][tbl], f"PIT leak in coverage[{tbl}]")

            # Once as_of advances to 2025-06-10, all 4 newly-eligible items become visible!
            rep_later = run_full_strategy_regression(
                db_mut, as_of="2025-06-10", end_date="2025-06-10", strategies=["valuation_engine"]
            )
            self.assertEqual(rep_later["coverage"]["monthly_revenue"]["rows"], 36)
            self.assertEqual(rep_later["coverage"]["quarterly_eps"]["rows"], 3)
            self.assertEqual(rep_later["coverage"]["monthly_pe"]["rows"], 6)
            self.assertEqual(rep_later["coverage"]["custodian_shareholders"]["rows"], 2)
            self.assertNotEqual(rep_later["strategies"]["valuation_engine"]["status"], "unavailable")

    def test_compute_market_view_history_sliced_features_parity(self):
        days = _trading_days(date(2025, 1, 2), 95)
        rows = []
        px = 50.0
        for idx, d in enumerate(days):
            px = round(px * (1.0 + 0.005 * math.sin(idx / 3.0) + 0.002), 2)
            o = round(px * 0.998, 2)
            rows.append(
                {
                    "stock_id": "1001",
                    "date": d.isoformat(),
                    "open": o,
                    "high": round(max(o, px) * 1.01, 2),
                    "low": round(min(o, px) * 0.99, 2),
                    "close": px,
                    "volume": 2000 + idx * 15,
                }
            )
        features, _ = strategy_lab.build_kline_features(pd.DataFrame(rows))

        # DEFECT-7: Both short (len=10 < 19) and long (len=50) mid-history slices must match _market_view bit-for-bit!
        for sl in (
            features.iloc[40:50].reset_index(drop=True),
            features.iloc[40:90].reset_index(drop=True),
        ):
            vec = compute_market_view_history(sl)
            for k in range(len(sl)):
                prefix = sl.iloc[: k + 1].copy()
                prefix["research_latest_bar_lag_days"] = 0
                scalar = strategy_lab._market_view(prefix)
                self.assertEqual(str(vec["stance"][k]), scalar["stance"], f"len={len(sl)} k={k} stance mismatch")
                self.assertAlmostEqual(float(vec["score"][k]), float(scalar["score"]), places=2, msg=f"len={len(sl)} k={k} score mismatch")
                self.assertEqual(str(vec["confidence"][k]), scalar["confidence"], f"len={len(sl)} k={k} conf mismatch")
                self.assertAlmostEqual(
                    float(vec["coverage_ratio"][k]), float(scalar["coverage_ratio"]), places=2, msg=f"len={len(sl)} k={k} cov mismatch"
                )

    def test_symmetric_limit_up_ic_for_directional_strategy(self):
        # DEFECT-8: Both strong_buy (long) and strong_sell (avoid) open limit-up locked ->
        # strong_buy is skipped from trade execution (limit_locked=1), while BOTH remain in cross-sectional IC!
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sym_ic.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 3, 3), 5)
            conn = sqlite3.connect(str(db_path))
            # 6 stocks with descending scores +3, +2, +1, 0, -2, -3; 1001 and 1006 open limit-up locked!
            specs = [
                ("1001", True, 110.0, 121.0),   # limit-up open 110, closes 121 (+10% raw)
                ("1002", False, 100.0, 106.0),  # +6% raw
                ("1003", False, 100.0, 103.0),  # +3% raw
                ("1004", False, 100.0, 100.0),  # 0% raw
                ("1005", False, 100.0, 97.0),   # -3% raw
                ("1006", True, 110.0, 110.0),   # limit-up open 110, closes 110 (0% raw)
            ]
            for sid, is_lim, o1, c1 in specs:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Ind')", (sid, sid))
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,100,101,99,100,2000)",
                    (days[0].isoformat(), sid),
                )
                if is_lim:
                    # Locked limit-up on entry day t+1 (O=H=L=110), then exits on t+2 (days[2])
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,110,110,110,110,2000)",
                        (days[1].isoformat(), sid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,2000)",
                        (days[1].isoformat(), sid, o1, max(o1, c1) + 1.0, min(o1, c1) - 1.0, c1),
                    )
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,2000)",
                    (days[2].isoformat(), sid, c1, c1 + 1.0, c1 - 1.0, c1),
                )
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, _, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=days[2], start_date=None, include_adjusted=False
                    )
            finally:
                eng.dispose()

            d0 = days[0].isoformat()
            recs = [
                SignalRecord("generate_signal", "1001", d0, "long", score=3.0, bucket="strong_buy", include_in_primary=True, include_in_ic=True),
                SignalRecord("generate_signal", "1002", d0, "long", score=2.0, bucket="normal_buy", include_in_primary=True, include_in_ic=True),
                SignalRecord("generate_signal", "1003", d0, "long", score=1.0, bucket="observe_buy", include_in_primary=True, include_in_ic=True),
                SignalRecord("generate_signal", "1004", d0, "long", score=0.0, bucket="neutral", include_in_primary=False, include_in_ic=True),
                SignalRecord("generate_signal", "1005", d0, "avoid", score=-2.0, bucket="normal_sell", include_in_primary=True, include_in_ic=True),
                SignalRecord("generate_signal", "1006", d0, "avoid", score=-3.0, bucket="strong_sell", include_in_primary=True, include_in_ic=True),
            ]
            res = _evaluate_signal_records_strategy(
                "generate_signal",
                recs,
                [d0],
                pidx,
                horizons=(1, 2),
                daily_bench_by_h={},
                regime_by_date={},
                pit_caveats=[],
                use_adjusted=False,
                enable_cross_sectional=True,
            )
            # 1001 skipped from executable trade list; 1006 (avoid) NOT skipped
            self.assertEqual(res["skipped_counts"]["limit_locked"], 1)
            self.assertEqual(res["horizons"]["2d"]["sample_count"], 4)  # 1002, 1003, 1005, 1006
            # In 2d cross-sectional IC, top quintile (q_size=1) MUST be 1001 (+10.0% raw), proving 1001 stayed in IC!
            cs_2d = res["cross_sectional"]["by_horizon"]["2d"]
            self.assertEqual(cs_2d["ic_day_count"], 1)
            self.assertEqual(cs_2d["top_quintile_return_pct"], 10.0)
            self.assertEqual(cs_2d["bottom_quintile_return_pct"], 0.0)
            self.assertEqual(cs_2d["top_bottom_spread_pct"], 10.0)

    def test_generate_signal_sparse_institutional_27d_vs_42d_exact_parity(self):
        # DEFECT-10: 5th sell row is 35 calendar days before as_of (inside 42d, outside 27d) =>
        # scalar and bulk generate_signal MUST BOTH classify stock 1011 as "neutral" (NOT normal_sell)!
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sparse_inst.db"
            _create_all_tables(db_path)
            target_d = date(2025, 5, 15)
            k_days = [
                date(2025, 5, 12), date(2025, 5, 13), date(2025, 5, 14),
                date(2025, 5, 15), date(2025, 5, 16), date(2025, 5, 19),
            ]
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('1011', 'Sparse', 'Ind')")
            for d_obj in k_days:
                if d_obj == date(2025, 5, 14):
                    kd_k, kd_d = 60.0, 55.0
                elif d_obj == date(2025, 5, 15):
                    kd_k, kd_d = 48.0, 54.0  # KD death cross on target_d
                else:
                    kd_k, kd_d = 50.0, 50.0
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                    "VALUES (?,'1011',100,101,99,100,2000,?,?)",
                    (d_obj.isoformat(), kd_k, kd_d),
                )
            # 5 sell rows + 1 neutral (0-net) streak breaker: 3 rows are 35-37d before 2025-05-15
            # (outside 27d window for lb=5, inside 42d for lb=10). Breaking the 3-day streak keeps
            # count_bear=1 (KD death only), isolating the 27d vs 42d main_5 parity test.
            conn.execute(
                "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES ('2025-05-13','1011','Foreign_Investor',1000,1000)"
            )
            for inst_d in ("2025-04-08", "2025-04-09", "2025-04-10", "2025-05-14", "2025-05-15"):
                conn.execute(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) "
                    "VALUES (?,'1011','Foreign_Investor',0,300000)",
                    (inst_d,),
                )
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    seven_map = {
                        x["stock_id"]: x
                        for x in screening_seven_factors(db, target_d, min_volume=1000, consecutive_days=3, use_branch=True, strict_recency=True)
                    }
                    scalar_lbl = scalar_generate_signal(
                        db, "1011", target_d, seven_result=seven_map.get("1011"), high_risk_result=None, strict_recency=True
                    )["signal_type"]
            finally:
                eng.dispose()
            self.assertEqual(scalar_lbl, "neutral")

            rep = run_full_strategy_regression(
                db_path,
                as_of=k_days[-1].isoformat(),
                start_date=target_d.isoformat(),
                end_date=target_d.isoformat(),
                strategies=["generate_signal"],
            )
            sub_b = rep["strategies"]["generate_signal"]["sub_buckets"]
            self.assertIn("neutral", sub_b)
            self.assertEqual(sub_b["neutral"]["horizons"]["1d"]["sample_count"], 1)
            self.assertNotIn("normal_sell", sub_b)

    def test_string_strategies_metadata_and_adjusted_warmup_split_and_limit_up_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) DEFECT-11: comma-separated string strategies must serialize as list of IDs, never char list!
            db_str = Path(tmp) / "str_strat.db"
            _build_rich_fixture(db_str, num_days=30)
            rep_s1 = run_full_strategy_regression(db_str, strategies="rising_storm")
            self.assertEqual(rep_s1["evaluation_window"]["requested_strategies"], ["rising_storm"])
            rep_s2 = run_full_strategy_regression(db_str, strategies="rising_storm, high_risk")
            self.assertEqual(rep_s2["evaluation_window"]["requested_strategies"], ["rising_storm", "high_risk"])

            # 2) HARDENING-12b: split on start_date with complete adj_close vs missing warmup adj_close
            db_adj = Path(tmp) / "split_start.db"
            _create_all_tables(db_adj)
            days = _trading_days(date(2025, 1, 2), 40)
            start_idx = 20
            conn = sqlite3.connect(str(db_adj))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2603', 'Ship', 'Ship')")
            conn.execute(
                "CREATE TABLE kline_adjusted_research (stock_id TEXT, date TEXT, adj_close REAL, dividend REAL, split_ratio REAL)"
            )
            for i, d_obj in enumerate(days):
                # 2-for-1 split on start_date (raw 200 -> 100; true adj_close 100 -> 100)
                raw_c = 200.0 if i < start_idx else 100.0
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2603',?,?,?,?,2000)",
                    (d_obj.isoformat(), raw_c, raw_c * 1.01, raw_c * 0.99, raw_c),
                )
                # Populate adj_close ONLY from start_date onward (missing warmup!)
                if i >= start_idx:
                    conn.execute(
                        "INSERT INTO kline_adjusted_research VALUES ('2603', ?, 100.0, 0.0, ?)",
                        (d_obj.isoformat(), 2.0 if i == start_idx else 1.0),
                    )
            conn.commit()
            conn.close()

            # Missing warmup adj_close -> refuses partial-coverage splicing cleanly (never backfills!)
            rep_partial = run_full_strategy_regression(
                db_adj,
                start_date=days[start_idx].isoformat(),
                strategies=["strategy_lab:market_view"],
                include_adjusted=True,
            )
            self.assertEqual(rep_partial["adjusted_comparison"]["adjusted_stocks"], 0)
            self.assertEqual(rep_partial["adjusted_comparison"]["unadjusted_stocks"], 1)
            self.assertEqual(rep_partial["adjusted_comparison"]["status"], "unavailable")

            # Now populate complete warmup adj_close (100.0) -> split-on-start_date is NOT quarantined (date_count=19)!
            conn = sqlite3.connect(str(db_adj))
            for i in range(start_idx):
                conn.execute(
                    "INSERT INTO kline_adjusted_research VALUES ('2603', ?, 100.0, 0.0, 1.0)",
                    (days[i].isoformat(),),
                )
            conn.commit()
            conn.close()
            rep_full_adj = run_full_strategy_regression(
                db_adj,
                start_date=days[start_idx].isoformat(),
                strategies=["strategy_lab:market_view"],
                include_adjusted=True,
            )
            self.assertEqual(rep_full_adj["adjusted_comparison"]["status"], "applied")
            self.assertEqual(rep_full_adj["adjusted_comparison"]["adjusted_stocks"], 1)
            self.assertEqual(rep_full_adj["benchmark"]["horizons"]["1d"]["date_count"], 19)

            # Smooth raw series with missing warmup adj_close on start_date-1 & factor shift -> start_date NOT quarantined!
            db_smooth = Path(tmp) / "smooth_missing_warmup.db"
            _create_all_tables(db_smooth)
            conn = sqlite3.connect(str(db_smooth))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2609', 'YangMing', 'Ship')")
            conn.execute(
                "CREATE TABLE kline_adjusted_research (stock_id TEXT, date TEXT, adj_close REAL, dividend REAL, split_ratio REAL)"
            )
            for i, d_obj in enumerate(days):
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2609',100,101,99,100,2000)",
                    (d_obj.isoformat(),),
                )
                if i < start_idx - 1:
                    conn.execute("INSERT INTO kline_adjusted_research VALUES ('2609', ?, 50.0, 0.0, 1.0)", (d_obj.isoformat(),))
                elif i >= start_idx:
                    conn.execute("INSERT INTO kline_adjusted_research VALUES ('2609', ?, 100.0, 0.0, 1.0)", (d_obj.isoformat(),))
            conn.commit()
            conn.close()
            rep_smooth = run_full_strategy_regression(
                db_smooth,
                start_date=days[start_idx].isoformat(),
                strategies=["strategy_lab:market_view"],
                include_adjusted=True,
            )
            self.assertEqual(rep_smooth["adjusted_comparison"]["adjusted_stocks"], 0)
            self.assertEqual(rep_smooth["benchmark"]["horizons"]["1d"]["date_count"], 19)

            # 3) HARDENING-12d: Strategy Lab long signal skipped due to limit_locked must NOT consume cooldown_days!
            db_cd = Path(tmp) / "sl_cooldown.db"
            _create_all_tables(db_cd)
            cd_days = _trading_days(date(2025, 1, 2), 90)
            conn = sqlite3.connect(str(db_cd))
            conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi')")
            # Steady base days 0..64 at 100.0, vol=1000.
            # Day 65: breakout signal #1 (close=104, high=104, vol=3000 -> breaks 20d high & vol_ratio >= 1.5!)
            # Day 66: limit-up locked open O=H=L=C=114.4 (104*1.10) -> signal #1 skipped as limit_locked!
            # Day 67: breakout signal #2 (close=116, vol=4000, inside breakout cooldown_days!)
            # Day 68: normal open=116, close=118 -> MUST enter cleanly (proving day 65 did NOT consume cooldown)!
            for i, d_obj in enumerate(cd_days):
                if i < 65:
                    o, h, l, c, v = 100.0, 100.5, 99.5, 100.0, 1000
                elif i == 65:
                    o, h, l, c, v = 101.0, 104.5, 100.5, 104.0, 3500
                elif i == 66:
                    o, h, l, c, v = 114.4, 114.4, 114.4, 114.4, 1500
                elif i == 67:
                    o, h, l, c, v = 114.5, 116.5, 114.0, 116.0, 4500
                elif i == 68:
                    o, h, l, c, v = 116.0, 119.0, 115.5, 118.0, 2000
                else:
                    o, h, l, c, v = 118.0, 119.0, 117.0, 118.0, 1500
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,?)",
                    (d_obj.isoformat(), o, h, l, c, v),
                )
            conn.commit()
            conn.close()

            rep_cd = run_full_strategy_regression(
                db_cd,
                start_date=cd_days[64].isoformat(),
                end_date=cd_days[70].isoformat(),
                strategies=["strategy_lab:breakout"],
            )
            brk_cd = rep_cd["strategies"]["strategy_lab:breakout"]
            self.assertGreaterEqual(brk_cd["skipped_counts"]["limit_locked"], 1)
            self.assertGreaterEqual(brk_cd["horizons"]["1d"]["sample_count"], 1)

    def test_market_view_interleaved_noncontiguous_and_reverse_chronological_parity(self):
        # BUG-I2-1: compute_market_view_history must match scalar _market_view bit-for-bit
        # on interleaved ["date", "stock_id"], non-contiguous blocks, and reverse-chronological slices.
        days = _trading_days(date(2025, 1, 2), 45)
        rows = []
        for s_idx, sid in enumerate(("2330", "2317")):
            px = 80.0 + s_idx * 40.0
            for d_idx, d_obj in enumerate(days):
                drift = (0.006 if s_idx == 0 else -0.004) + 0.005 * math.sin((d_idx + s_idx * 3) / 3.0)
                c = round(max(10.0, px * (1.0 + drift)), 2)
                o = round(max(10.0, px * (1.0 + drift * 0.2)), 2)
                rows.append(
                    {
                        "stock_id": sid,
                        "date": d_obj.isoformat(),
                        "open": o,
                        "high": round(max(o, c) * 1.01, 2),
                        "low": round(min(o, c) * 0.99, 2),
                        "close": c,
                        "volume": 1500 + d_idx * 40 + s_idx * 300,
                    }
                )
                px = c

        features, _ = strategy_lab.build_kline_features(pd.DataFrame(rows))
        ref_vec = compute_market_view_history(features)

        # Build canonical key -> expected values map
        expected_by_key: dict[tuple[str, str], tuple[str, float, str, float, float]] = {}
        for i in range(len(features)):
            key = (str(features["stock_id"].iloc[i]), str(features["date"].iloc[i])[:10])
            sv_v = float(ref_vec["signed_volume_score"][i])
            expected_by_key[key] = (
                str(ref_vec["stance"][i]),
                float(ref_vec["score"][i]),
                str(ref_vec["confidence"][i]),
                float(ref_vec["coverage_ratio"][i]),
                sv_v,
            )

        # 1) Interleaved ["date", "stock_id"] ordering
        interleaved = features.sort_values(["date", "stock_id"]).reset_index(drop=True)
        vec_inter = compute_market_view_history(interleaved)
        for i in range(len(interleaved)):
            key = (str(interleaved["stock_id"].iloc[i]), str(interleaved["date"].iloc[i])[:10])
            exp = expected_by_key[key]
            self.assertEqual(str(vec_inter["stance"][i]), exp[0], f"interleaved stance mismatch {key}")
            self.assertAlmostEqual(float(vec_inter["score"][i]), exp[1], places=2, msg=f"interleaved score mismatch {key}")
            self.assertEqual(str(vec_inter["confidence"][i]), exp[2], f"interleaved conf mismatch {key}")
            self.assertAlmostEqual(float(vec_inter["coverage_ratio"][i]), exp[3], places=2)
            got_sv = float(vec_inter["signed_volume_score"][i])
            if math.isnan(exp[4]):
                self.assertTrue(math.isnan(got_sv))
            else:
                self.assertAlmostEqual(got_sv, exp[4], places=2)

        # 2) Non-contiguous blocks: [2330[:20], 2317[:20], 2330[20:], 2317[20:]]
        g_a = features[features["stock_id"] == "2330"]
        g_b = features[features["stock_id"] == "2317"]
        non_contig = pd.concat([g_a.iloc[:20], g_b.iloc[:20], g_a.iloc[20:], g_b.iloc[20:]], ignore_index=True)
        vec_nc = compute_market_view_history(non_contig)
        for i in range(len(non_contig)):
            key = (str(non_contig["stock_id"].iloc[i]), str(non_contig["date"].iloc[i])[:10])
            exp = expected_by_key[key]
            self.assertEqual(str(vec_nc["stance"][i]), exp[0], f"non-contiguous stance mismatch {key}")
            self.assertAlmostEqual(float(vec_nc["score"][i]), exp[1], places=2, msg=f"non-contiguous score mismatch {key}")
            self.assertEqual(str(vec_nc["confidence"][i]), exp[2])
            self.assertAlmostEqual(float(vec_nc["coverage_ratio"][i]), exp[3], places=2)

        # 3) Reverse-chronological single-stock slice -> row 0 (latest date) must match scalar _market_view bit-for-bit!
        rev_sl = g_a.iloc[15:35].iloc[::-1].reset_index(drop=True)
        vec_rev = compute_market_view_history(rev_sl)
        scalar_latest = strategy_lab._market_view(rev_sl.assign(research_latest_bar_lag_days=0))
        self.assertEqual(str(vec_rev["stance"][0]), scalar_latest["stance"])
        self.assertAlmostEqual(float(vec_rev["score"][0]), float(scalar_latest["score"]), places=2)
        self.assertEqual(str(vec_rev["confidence"][0]), scalar_latest["confidence"])
        self.assertAlmostEqual(float(vec_rev["coverage_ratio"][0]), float(scalar_latest["coverage_ratio"]), places=2)
        self.assertTrue(math.isfinite(float(vec_rev["signed_volume_score"][0])))

    def test_summarize_variant_dataframe_filters_nan_return_primary_horizon_fallback(self):
        # BUG-I2-2: NaN-return rows must NOT pollute horizon_days_fallback in _summarize_variant_dataframe!
        df = pd.DataFrame(
            [
                {
                    "signal_date": "2024-02-01",
                    "exit_date": "2024-02-15",
                    "direction": "long",
                    "primary_horizon": 10,
                    "holding_bars": float("nan"),
                    "return_pct": -5.0,
                    "gross_return_pct": -4.2,
                    "mfe_pct": 0.5,
                    "mae_pct": -5.5,
                    "exit_reason": "time_stop",
                    "year": 2024,
                    "regime": "bull_normal_vol",
                    "return_10d_pct": -5.0,
                    "gross_return_10d_pct": -4.2,
                    "exit_date_10d": "2024-02-15",
                },
                {
                    "signal_date": "2024-03-01",
                    "exit_date": None,
                    "direction": "long",
                    "primary_horizon": 20,
                    "holding_bars": float("nan"),
                    "return_pct": float("nan"),
                    "gross_return_pct": float("nan"),
                    "mfe_pct": float("nan"),
                    "mae_pct": float("nan"),
                    "exit_reason": None,
                    "year": 2024,
                    "regime": "bull_normal_vol",
                    "return_10d_pct": float("nan"),
                    "gross_return_10d_pct": float("nan"),
                    "exit_date_10d": None,
                },
            ]
        )
        _, managed = _summarize_variant_dataframe(df, "long", (10,), {}, include_managed=True)
        _, by_year, _, _ = _summarize_regime_and_year(
            net_returns=df["return_pct"].to_numpy(dtype=np.float64),
            gross_returns=df["gross_return_pct"].to_numpy(dtype=np.float64),
            exit_dates=df["exit_date"].to_numpy(dtype=object),
            signal_dates=df["signal_date"].to_numpy(dtype=object),
            trade_directions=df["direction"].to_numpy(dtype=object),
            regimes=df["regime"].to_numpy(dtype=object),
            years=df["year"].to_numpy(dtype=np.float64),
            strategy_direction="long",
            horizon_days=10.0,
            holding_bars=df["holding_bars"].to_numpy(dtype=np.float64),
            horizon_days_col=df["primary_horizon"].to_numpy(dtype=np.float64),
        )
        self.assertEqual(managed["sleeve_max_drawdown_pct"], -0.5)
        self.assertIsInstance(by_year, dict)
        self.assertEqual(list(by_year.keys()), ["2024"])
        self.assertEqual(managed["sleeve_max_drawdown_pct"], by_year["2024"]["sleeve_max_drawdown_pct"])

    def test_stress_pass_exact_breakeven_float_tolerance(self):
        # OBS-1: Exact break-even under +0.20% stress (with IEEE-754 ~1e-17 drift) must yield stress_pass=False!
        # Pure long exact break-even: [0.55 - 0.20, -0.15 - 0.20] == [0.35000000000000003, -0.35]
        m_long_be = compute_horizon_metrics(
            [0.55, -0.15], [1.35, 0.65], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            strategy_direction="long", horizon_days=1.0,
        )
        self.assertEqual(m_long_be["stress_avg_net_return_pct"], 0.0)
        self.assertIs(m_long_be["stress_pass"], False)

        m_long_be_fast = _compute_horizon_metrics_from_codes(
            np.array([0.55, -0.15], dtype=np.float64),
            np.array([1.35, 0.65], dtype=np.float64),
            np.array([1, 2], dtype=np.int32),
            np.array([0, 1], dtype=np.int32),
            np.array([True, True], dtype=bool),
            strategy_direction="long",
            horizon_days=1.0,
        )
        self.assertEqual(m_long_be_fast["stress_avg_net_return_pct"], 0.0)
        self.assertIs(m_long_be_fast["stress_pass"], False)

        # Mixed directional exact break-even: [0.55 - 0.20, -0.35] == [0.35000000000000003, -0.35]
        m_dir_be = compute_horizon_metrics(
            [0.55, -0.35], [1.35, -0.35], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            trade_directions=["long", "avoid"], strategy_direction="directional", horizon_days=1.0,
        )
        self.assertEqual(m_dir_be["stress_avg_net_return_pct"], 0.0)
        self.assertIs(m_dir_be["stress_pass"], False)

        m_dir_be_fast = _compute_horizon_metrics_from_codes(
            np.array([0.55, -0.35], dtype=np.float64),
            np.array([1.35, -0.35], dtype=np.float64),
            np.array([1, 2], dtype=np.int32),
            np.array([0, 1], dtype=np.int32),
            np.array([True, False], dtype=bool),
            strategy_direction="directional",
            horizon_days=1.0,
        )
        self.assertEqual(m_dir_be_fast["stress_avg_net_return_pct"], 0.0)
        self.assertIs(m_dir_be_fast["stress_pass"], False)

        # Genuine small positive edge [0.10, 0.11] (long, avoid) => stressed [-0.10, 0.11] => avg=+0.005, PF=1.10 => True!
        m_dir_pos = compute_horizon_metrics(
            [0.10, 0.11], [0.90, 0.11], ["2025-01-02", "2025-01-03"], ["2025-01-01", "2025-01-02"],
            trade_directions=["long", "avoid"], strategy_direction="directional", horizon_days=1.0,
        )
        self.assertEqual(m_dir_pos["stress_avg_net_return_pct"], 0.005)
        self.assertIs(m_dir_pos["stress_pass"], True)

        m_dir_pos_fast = _compute_horizon_metrics_from_codes(
            np.array([0.10, 0.11], dtype=np.float64),
            np.array([0.90, 0.11], dtype=np.float64),
            np.array([1, 2], dtype=np.int32),
            np.array([0, 1], dtype=np.int32),
            np.array([True, False], dtype=bool),
            strategy_direction="directional",
            horizon_days=1.0,
        )
        self.assertEqual(m_dir_pos_fast["stress_avg_net_return_pct"], 0.005)
        self.assertIs(m_dir_pos_fast["stress_pass"], True)

    def test_defensive_corrupt_and_overflow_dates_plus_cli_unreadable_db_oserror(self):
        # Chal2 LOW #3 & #4: corrupt calendar dates & year-9999 overflow rows must be skipped
        # cleanly, and unreadable --database files must exit 1 with clean Error (no traceback).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            db_path = tmp_p / "corrupt_dates.db"
            _build_rich_fixture(db_path, num_days=45)

            # 1) Mixed valid + corrupt/overflow rows in monthly_revenue, stock_capital_snapshot, etf_holdings
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                    "VALUES ('2025-02-30', '2330', 1000000.0, 2025, 2, 25.0)"
                )
                conn.execute(
                    "INSERT INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                    "VALUES ('9999-12-01', '2330', 1000000.0, 9999, 12, 25.0)"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter) "
                    "VALUES ('9999-12-31', '2330', 5.0, 5.0, 'overflow', 9999, 4)"
                )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares) "
                    "VALUES ('2025-02-30', '2330', 1000000000.0, 1000000000.0)"
                )
                conn.execute(
                    "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) "
                    "VALUES ('2025-02-30', '0050', '2330', '台積電', 50.0, 500000)"
                )
                conn.commit()
            finally:
                conn.close()

            rep = run_full_strategy_regression(
                db_path,
                strategies=["triple_confirmation", "valuation_engine", "etf_recommendations"],
            )
            self.assertTrue(rep["database_unchanged"])
            for sid in ("triple_confirmation", "valuation_engine", "etf_recommendations"):
                self.assertIn(rep["strategies"][sid]["status"], {"ready", "insufficient", "unavailable"})

            # 2) Corrupt-only & year-9999-only quarterly_eps/monthly_revenue/capital/etf_holdings must skip cleanly
            corrupt_only = tmp_p / "corrupt_only.db"
            corrupt_only.write_bytes(db_path.read_bytes())
            conn2 = sqlite3.connect(str(corrupt_only))
            try:
                for tbl in ("monthly_revenue", "quarterly_eps", "stock_capital_snapshot", "etf_holdings"):
                    conn2.execute(f"DELETE FROM {tbl}")
                conn2.execute(
                    "INSERT INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                    "VALUES ('2025-02-30', '2330', 1000000.0, 2025, 2, 25.0)"
                )
                conn2.execute(
                    "INSERT INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter) "
                    "VALUES ('2025-02-30', '2330', 5.0, 5.0, 'bad', 2025, 1)"
                )
                conn2.execute(
                    "INSERT INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter) "
                    "VALUES ('2024-12-31', '2330', 5.0, 5.0, 'overflow_yr', 9999, 4)"
                )
                conn2.execute(
                    "INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares) "
                    "VALUES ('2025-02-30', '2330', 1000000000.0, 1000000000.0)"
                )
                conn2.execute(
                    "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) "
                    "VALUES ('2025-02-30', '0050', '2330', '台積電', 50.0, 500000)"
                )
                conn2.commit()
            finally:
                conn2.close()

            rep_c = run_full_strategy_regression(
                corrupt_only,
                strategies=["triple_confirmation", "valuation_engine", "etf_recommendations"],
            )
            self.assertTrue(rep_c["database_unchanged"])
            self.assertEqual(rep_c["strategies"]["triple_confirmation"]["status"], "unavailable")
            self.assertEqual(rep_c["strategies"]["valuation_engine"]["status"], "unavailable")
            self.assertEqual(rep_c["strategies"]["etf_recommendations"]["status"], "unavailable")

            # CLI OSError handling on unreadable --database (test via PermissionError + real chmod 000 if non-root)
            import io
            from contextlib import redirect_stderr
            import scripts.run_strategy_regression as cli_mod

            err_buf = io.StringIO()
            with mock.patch.object(
                cli_mod, "run_full_strategy_regression", side_effect=PermissionError("Permission denied")
            ):
                with redirect_stderr(err_buf):
                    rc = cli_mod.main(["--database", str(db_path), "--output-dir", str(tmp_p / "out_perm")])
            self.assertEqual(rc, 1)
            self.assertIn("Error:", err_buf.getvalue())
            self.assertNotIn("Traceback", err_buf.getvalue())

            if hasattr(os, "geteuid") and os.geteuid() != 0:
                unreadable = tmp_p / "unreadable.db"
                unreadable.write_bytes(db_path.read_bytes())
                os.chmod(unreadable, 0o000)
                try:
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(CLI_SCRIPT),
                            "--database",
                            str(unreadable),
                            "--output-dir",
                            str(tmp_p / "out_chmod"),
                            "--strategies",
                            "strategy_lab:market_view",
                        ],
                        capture_output=True,
                        text=True,
                        env={**os.environ, "SCHEDULER_ENABLED": "false"},
                        cwd=str(REPO_ROOT),
                    )
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn("Error:", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                finally:
                    os.chmod(unreadable, 0o600)

    def test_aligned_date_budget_striding_disclosure_and_fast_pattern_parity(self):
        # 1) Unit verification of _apply_date_budget across short, multi-year, aligned, and 2,001-stock wide regimes
        days_1650 = _trading_days(date(2020, 1, 2), 1650)
        anchor_pos = {d: i for i, d in enumerate(days_1650)}

        # Short window (60d x 6 stocks = 360 <= 800) => stride=1 (zero striding!)
        sel_short, st_short = _apply_date_budget(
            days_1650[:60], 6, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            anchor_pos=anchor_pos, anchor_len=1650,
        )
        self.assertEqual(st_short, 1)
        self.assertEqual(len(sel_short), 60)

        # Multi-year aligned valuation (1650d) vs entry_signal (1649d) => 100% shared cache overlap!
        sel_val, st_val = _apply_date_budget(
            days_1650, 25, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            anchor_pos=anchor_pos, anchor_len=1650,
        )
        sel_ent, st_ent = _apply_date_budget(
            days_1650[1:], 25, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            anchor_pos=anchor_pos, anchor_len=1650,
        )
        self.assertGreater(st_val, 1)
        self.assertEqual(st_val, st_ent)
        self.assertTrue(set(sel_ent) <= set(sel_val), f"entry_signal dates not aligned subset of valuation dates!")

        # Wide 2,001-stock universe never collapses to 1 date (respects min_strided_dates=5)
        sel_wide, st_wide = _apply_date_budget(
            days_1650, 2001, 12_000, None,
            hard_max_dates=10, stride_trigger_dates=120, work_trigger=800,
            min_strided_dates=5, anchor_pos=anchor_pos, anchor_len=1650,
        )
        self.assertGreater(st_wide, 1)
        self.assertGreaterEqual(len(sel_wide), 5)

        # 2) Bit-for-bit parity between _compute_pattern_rankings_pit_fast and compute_pattern_rankings_pit
        # including > 1050 bar truncation and mid-week / end-of-week boundaries!
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pat_parity.db"
            _create_all_tables(db_path)
            p_days = _trading_days(date(2021, 1, 4), 1080)
            conn = sqlite3.connect(str(db_path))
            sids = ("2330", "2317", "2454")
            for sid in sids:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
            for s_idx, sid in enumerate(sids):
                px = 60.0 + s_idx * 25.0
                for d_idx, d_obj in enumerate(p_days):
                    drift = 0.001 + 0.014 * math.sin((d_idx + s_idx * 7) / 9.0)
                    c = round(max(10.0, px * (1.0 + drift)), 2)
                    o = round(max(10.0, px * (1.0 + drift * 0.25)), 2)
                    h = round(max(o, c) * 1.012, 2)
                    l = round(min(o, c) * 0.988, 2)
                    v = 2500 + ((d_idx + s_idx) % 7) * 600
                    conn.execute(
                        "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d_obj.isoformat(), sid, o, h, l, c, v),
                    )
                    px = c
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, eq_sids, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=p_days[-1], start_date=None, include_adjusted=False
                    )
                    iso_week = {
                        d_iso: f"{date.fromisoformat(d_iso).isocalendar()[0]}-W{date.fromisoformat(d_iso).isocalendar()[1]:02d}"
                        for d_iso in pidx.all_dates_iso
                    }
                    bars_by_sid = {}
                    w_runs = {}
                    for sid in sorted(eq_sids):
                        ser = pidx.get(sid)
                        b_list = [
                            {
                                "date": ser.dates[i],
                                "open": float(ser.opens[i]),
                                "high": float(ser.highs[i]),
                                "low": float(ser.lows[i]),
                                "close": float(ser.closes[i]),
                                "volume": float(ser.volumes[i]),
                            }
                            for i in range(len(ser.dates))
                        ]
                        bars_by_sid[sid] = b_list
                        w_runs[sid] = _precompute_weekly_runs(b_list, iso_week)

                    for check_idx in (260, 1053, 1079):
                        d_iso = pidx.all_dates_iso[check_idx]
                        d_obj = date.fromisoformat(d_iso)
                        w_in = {}
                        active_items = []
                        univ = []
                        for sid in sorted(eq_sids):
                            end_i = pidx.get(sid).date_to_idx[d_iso] + 1
                            s1050 = max(0, end_i - 1050)
                            b_all = bars_by_sid[sid]
                            w_in[sid] = b_all[s1050:end_i]
                            univ.append((sid, sid))
                            ws, we, wb = w_runs[sid]
                            active_items.append(
                                (
                                    sid,
                                    sid,
                                    b_all[max(s1050, end_i - 240) : end_i],
                                    _slice_precomputed_weekly_bars(b_all, ws, we, wb, s1050, end_i),
                                )
                            )
                        ref = compute_pattern_rankings_pit(
                            db, d_obj, top_n=20, min_volume=0, bars_by_stock=w_in, universe=univ
                        )
                        fast = _compute_pattern_rankings_pit_fast(d_obj, active_items, top_n=20, min_volume=0)
                        self.assertEqual(ref, fast, f"Fast weekly pattern ranker drifted from scalar on {d_iso}")
            finally:
                eng.dispose()

            # 3) End-to-end strided disclosure check on >120d window: sampling_stride & total_window_dates disclosed!
            rep_strided = run_full_strategy_regression(db_path, strategies=["pattern_rankings"])
            dw_p = rep_strided["strategies"]["pattern_rankings"]["data_window"]
            self.assertGreater(dw_p.get("sampling_stride", 1), 1)
            self.assertEqual(dw_p.get("total_window_dates"), 1041)
            self.assertTrue(
                any("deterministic_stride_" in c for c in dw_p["pit_caveats"]),
                f"Expected stride caveat in pit_caveats, got {dw_p['pit_caveats']}",
            )

    def test_apply_date_budget_anchor_overlap_and_edge_cases(self):
        """REV2-BUG-1 + LOW-1: invalid max_eval_dates, max_eval_dates=1, zero-skip invariant, and disjoint/low-overlap anchor_pos."""
        days = _trading_days(date(2024, 1, 2), 200)

        # 1) Invalid max_eval_dates raises ValueError cleanly (no ZeroDivisionError!)
        for bad_val in (0, -1, -50, True, False, 1.5, "5"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for max_eval_dates={bad_val!r}"):
                _apply_date_budget(days[:10], 5, 20_000, bad_val)
            with self.assertRaises(ValueError, msg=f"Expected ValueError on empty dates for {bad_val!r}"):
                _apply_date_budget([], 5, 20_000, bad_val)

        # 2) max_eval_dates=1 returns EXACTLY 1 date ([eligible_dates[-1]]), never 2!
        sel_1_of_2, st_1_of_2 = _apply_date_budget(days[:2], 5, 20_000, 1)
        self.assertEqual(sel_1_of_2, [days[1]])
        self.assertEqual(st_1_of_2, 2)

        sel_1_of_50, st_1_of_50 = _apply_date_budget(days[:50], 5, 20_000, 1)
        self.assertEqual(sel_1_of_50, [days[49]])
        self.assertEqual(st_1_of_50, 50)

        sel_1_of_1, st_1_of_1 = _apply_date_budget(days[:1], 5, 20_000, 1)
        self.assertEqual(sel_1_of_1, [days[0]])
        self.assertEqual(st_1_of_1, 1)

        # 3) Zero-skip universal stride invariant: when all dates selected, stride MUST be 1
        sel_2_of_2, st_2_of_2 = _apply_date_budget(days[:2], 5, 20_000, 2)
        self.assertEqual(sel_2_of_2, days[:2])
        self.assertEqual(st_2_of_2, 1)

        for n_e in (1, 2, 3, 4, 5, 10, 25):
            for m_d in (1, 2, 3, 4, 5, 10):
                sel, st = _apply_date_budget(days[:n_e], 5, 20_000, m_d)
                if len(sel) >= n_e:
                    self.assertEqual(st, 1, f"False stride={st} when all {n_e} dates selected (m={m_d})")
                else:
                    self.assertGreater(st, 1)

        # 4) Disjoint anchor_pos (Rev2 Probe 4: anchor=days[:116], eligible=days[116:200]) MUST NOT collapse to 2 dates!
        anchor_disjoint = {d: i for i, d in enumerate(days[:116])}
        elig_disjoint = days[116:200]  # 84 dates >= int(0.7 * 116) = 81, 0 overlap
        sel_disj, st_disj = _apply_date_budget(
            elig_disjoint, 25, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            anchor_pos=anchor_disjoint, anchor_len=116,
        )
        self.assertGreaterEqual(len(sel_disj), 8)
        self.assertEqual(st_disj, math.ceil(84 / 8.0))
        self.assertEqual(sel_disj[-1], elig_disjoint[-1])

        # 5) Low-overlap anchor_pos (70/80 = 87.5% < 90% threshold) rejects anchor alignment
        anchor_low = {d: i for i, d in enumerate(days[:100])}
        elig_low = days[30:100] + days[100:110]  # 80 dates, 70 in anchor (0.7*100 OK, < 0.9*80=72)
        sel_low, st_low = _apply_date_budget(
            elig_low, 25, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            anchor_pos=anchor_low, anchor_len=100,
        )
        self.assertEqual(st_low, math.ceil(80 / 8.0))
        self.assertGreaterEqual(len(sel_low), 8)

        # 6) Adversarial phase-miss safety net: overlap >= 90% yet every anchor_pos % stride == 0 date missing
        anchor_100 = {d: i for i, d in enumerate(days[:100])}
        # stride for anchor_len=100, max_dates=8 is ceil(100/8)=13 -> hit indices 0,13,26,39,52,65,78,91 (8 dates)
        phase_miss_elig = [d for i, d in enumerate(days[:100]) if (i % 13) != 0]  # 92 dates, 100% in anchor!
        sel_pm, st_pm = _apply_date_budget(
            phase_miss_elig, 25, 20_000, None,
            hard_max_dates=8, stride_trigger_dates=120, work_trigger=800,
            min_strided_dates=5, anchor_pos=anchor_100, anchor_len=100,
        )
        self.assertGreaterEqual(len(sel_pm), 5)
        self.assertEqual(st_pm, math.ceil(len(phase_miss_elig) / 8.0))

        # 7) E2E high_risk on 25-stock x 200d DB with disjoint flow_anchor_pos (days 0..115) & TDCC on days 100 & 115
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "disjoint_hr.db"
            _create_all_tables(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                sids = [f"{2300 + i}" for i in range(25)]
                for sid in sids:
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
                for s_idx, sid in enumerate(sids):
                    px = 50.0 + s_idx
                    for d_idx, d_obj in enumerate(days):
                        d_iso = d_obj.isoformat()
                        c = round(px * (1.0 + 0.001 * math.sin(d_idx / 5.0)), 2)
                        conn.execute(
                            "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (d_iso, sid, c, round(c * 1.01, 2), round(c * 0.99, 2), c, 3000),
                        )
                        if d_idx < 116:
                            conn.execute(
                                "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, 'Foreign_Investor', 500000, 100000)",
                                (d_iso, sid),
                            )
                        px = c
                    for snap_idx, small_pct in ((100, 20.0), (115, 25.0)):
                        conn.execute(
                            "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, unit, percent) VALUES (?, ?, '1', 1000, 100000, ?)",
                            (days[snap_idx].isoformat(), sid, small_pct),
                        )
                        conn.execute(
                            "INSERT INTO custodian_shareholders (date, stock_id, holding_shares_level, people, unit, percent) VALUES (?, ?, '15', 20, 500000, ?)",
                            (days[snap_idx].isoformat(), sid, 60.0 - small_pct),
                        )
                conn.commit()
            finally:
                conn.close()

            rep = run_full_strategy_regression(db_path, strategies=["high_risk"])
            self.assertTrue(rep["database_unchanged"])
            dw = rep["strategies"]["high_risk"]["data_window"]
            self.assertEqual(dw["total_window_dates"], 84)
            self.assertGreaterEqual(dw["evaluated_dates"], 8)
            self.assertEqual(dw["sampling_stride"], math.ceil(84 / 8.0))

    def test_cached_read_only_session_type_safety_sql_key_bindparams_and_eviction(self):
        """REV2-BUG-2 / BUG-I3-1 / OBS-I3-2 / LOW-4: dedicated unit tests for _CachedReadOnlySession."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache_test.db"
            _create_all_tables(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi')")
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES ('2317', 'HonHai', 'Elec')")
                conn.commit()
            finally:
                conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as raw:
                    c = _CachedReadOnlySession(raw, max_entries=64, max_rows_per_query=10, max_total_rows=50)

                    # 1) 1 vs 1.0 vs True MUST NOT collide
                    r_int = c.execute(text("SELECT typeof(:x), :x / 2"), {"x": 1}).fetchall()
                    r_flt = c.execute(text("SELECT typeof(:x), :x / 2"), {"x": 1.0}).fetchall()
                    r_bool = c.execute(text("SELECT typeof(:x), :x / 2"), {"x": True}).fetchall()
                    self.assertEqual(r_int, [("integer", 0)])
                    self.assertEqual(r_flt, [("real", 0.5)])
                    self.assertEqual(r_bool, [("integer", 0)])
                    self.assertEqual(len(c._cache), 3)

                    # 2) 0 vs 0.0 vs -0.0 vs False MUST NOT collide
                    c.clear()
                    self.assertEqual(c.execute(text("SELECT typeof(:x)"), {"x": 0}).fetchall(), [("integer",)])
                    self.assertEqual(c.execute(text("SELECT typeof(:x)"), {"x": 0.0}).fetchall(), [("real",)])
                    self.assertEqual(c.execute(text("SELECT typeof(:x)"), {"x": -0.0}).fetchall(), [("real",)])
                    self.assertEqual(c.execute(text("SELECT typeof(:x)"), {"x": False}).fetchall(), [("integer",)])
                    self.assertEqual(len(c._cache), 4)

                    # 3) float('nan') bypasses cache cleanly
                    before_nan = len(c._cache)
                    c.execute(text("SELECT :x"), {"x": float("nan")}).fetchall()
                    self.assertEqual(len(c._cache), before_nan)

                    # 4) date vs str MUST NOT collide
                    c.clear()
                    r_d = c.execute(text("SELECT :d"), {"d": date(2025, 1, 2)}).fetchall()
                    r_s = c.execute(text("SELECT :d"), {"d": "2025-01-02"}).fetchall()
                    self.assertEqual(r_d, [("2025-01-02",)])
                    self.assertEqual(r_s, [("2025-01-02",)])
                    self.assertEqual(len(c._cache), 2)

                    # 5) list vs tuple vs set vs frozenset type tags
                    self.assertNotEqual(c._freeze_val([1, 2]), c._freeze_val((1, 2)))
                    self.assertNotEqual(c._freeze_val([1, 2]), c._freeze_val({1, 2}))
                    self.assertNotEqual(c._freeze_val({1, 2}), c._freeze_val(frozenset({1, 2})))
                    self.assertNotEqual(c._freeze_val([1, 0]), c._freeze_val((True, False)))
                    c.clear()
                    exp_stmt = text("SELECT stock_id FROM stock_basic WHERE stock_id IN :sids ORDER BY stock_id").bindparams(
                        bindparam("sids", expanding=True)
                    )
                    r_list = c.execute(exp_stmt, {"sids": ["2330", "2317"]}).fetchall()
                    r_tup = c.execute(exp_stmt, {"sids": ("2330", "2317")}).fetchall()
                    self.assertEqual(r_list, [("2317",), ("2330",)])
                    self.assertEqual(r_tup, [("2317",), ("2330",)])
                    self.assertEqual(len(c._cache), 2)

                    # 6) Exact SQL key preserves string-literal whitespace & newlines
                    c.clear()
                    self.assertEqual(c.execute(text("SELECT 'a  b'")).fetchall(), [("a  b",)])
                    self.assertEqual(c.execute(text("SELECT 'a\nb'")).fetchall(), [("a\nb",)])
                    self.assertEqual(c.execute(text("SELECT 'a b'")).fetchall(), [("a b",)])
                    self.assertEqual(len(c._cache), 3)

                    # 7) .bindparams(...) literal values MUST NOT collide & callable bypasses cache
                    c.clear()
                    self.assertEqual(c.execute(text("SELECT :x").bindparams(x=1)).fetchall(), [(1,)])
                    self.assertEqual(c.execute(text("SELECT :x").bindparams(x=2)).fetchall(), [(2,)])
                    self.assertEqual(c.execute(text("SELECT typeof(:x)").bindparams(x=1)).fetchall(), [("integer",)])
                    self.assertEqual(c.execute(text("SELECT typeof(:x)").bindparams(x=1.0)).fetchall(), [("real",)])
                    self.assertEqual(len(c._cache), 4)

                    counter = {"n": 0}
                    def _next_val():
                        counter["n"] += 1
                        return counter["n"]
                    stmt_cb = text("SELECT :x").bindparams(bindparam("x", callable_=_next_val))
                    self.assertEqual(c.execute(stmt_cb).fetchall(), [(1,)])
                    self.assertEqual(c.execute(stmt_cb).fetchall(), [(2,)])
                    self.assertEqual(len(c._cache), 4)

                    # 8) Non-SELECT / write statements bypass cache and are rejected on read-only connection
                    for write_sql in (
                        "INSERT INTO stock_basic (stock_id, name) VALUES ('9999', 'Bad')",
                        "UPDATE stock_basic SET name = 'Bad'",
                        "DELETE FROM stock_basic",
                        "PRAGMA user_version = 99",
                    ):
                        with self.assertRaises(DBAPIError):
                            c.execute(text(write_sql))
                    self.assertEqual(len(c._cache), 4)

                    # 9) max_entries=0 never caches even 0-row queries (LOW-4)
                    c_zero = _CachedReadOnlySession(raw, max_entries=0)
                    self.assertEqual(
                        c_zero.execute(text("SELECT stock_id FROM stock_basic WHERE stock_id = 'NONE'")).fetchall(),
                        [],
                    )
                    self.assertEqual(len(c_zero._cache), 0)

                    # 10) LRU entry cap, total row cap, per-query row cap & .clear()
                    c_small = _CachedReadOnlySession(raw, max_entries=2, max_rows_per_query=1, max_total_rows=2)
                    c_small.execute(text("SELECT 1")).fetchall()
                    c_small.execute(text("SELECT 2")).fetchall()
                    # Touch SELECT 1 so SELECT 2 becomes LRU
                    c_small.execute(text("SELECT 1")).fetchall()
                    c_small.execute(text("SELECT 3")).fetchall()
                    self.assertEqual(len(c_small._cache), 2)
                    cached_sqls = {k[0] for k in c_small._cache}
                    self.assertEqual(cached_sqls, {"SELECT 1", "SELECT 3"})
                    # 2-row query exceeds max_rows_per_query=1 -> bypasses cache without evicting
                    rows_two = c_small.execute(text("SELECT stock_id FROM stock_basic ORDER BY stock_id")).fetchall()
                    self.assertEqual(len(rows_two), 2)
                    self.assertEqual(len(c_small._cache), 2)
                    c_small.clear()
                    self.assertEqual(len(c_small._cache), 0)
                    self.assertEqual(c_small._total_rows, 0)
            finally:
                eng.dispose()

    def test_corrupt_and_overflow_dates_end_to_end_all_22_strategies(self):
        """BUG-I3-2 + BUG-I3-3 + OBS-I3-4 + LOW-2: corrupt/overflow dates across all 22 strategies with as_of=None and explicit as_of."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "corrupt_all22.db"
            meta = _build_rich_fixture(db_path, num_days=100)
            true_last_iso = meta["days"][-1].isoformat()

            # Inject Chal2 Probe 5C corrupt/overflow rows across kline, monthly_revenue, quarterly_eps,
            # daily_chip, institutional_daily, and etf_holdings!
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                    "VALUES ('2025-01-01', '2330', 1000000.0, 9999, 12, 25.0)"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter) "
                    "VALUES ('2025-01-15', '2330', 5.0, 5.0, 'overflow', 9999, 4)"
                )
                conn.execute(
                    "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2025-02-30', '2330', 100.0, 105.0, 95.0, 102.0, 2000)"
                )
                conn.execute(
                    "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) "
                    "VALUES ('not-a-date', '2330', 100.0, 105.0, 95.0, 102.0, 2000)"
                )
                conn.execute(
                    "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, buy, sell, price) "
                    "VALUES ('2025-02-30', '2330', '9999', 'Bad', 100, 50, 100.0)"
                )
                conn.execute(
                    "INSERT INTO institutional_daily (date, stock_id, name, buy, sell) "
                    "VALUES ('2025-02-30', '2330', 'Foreign_Investor', 100000, 50000)"
                )
                conn.execute(
                    "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) "
                    "VALUES ('2025-02-30', '0050', '2330', '台積電', 50.0, 500000)"
                )
                conn.commit()
            finally:
                conn.close()

            # 1) as_of=None resolves true latest valid trading date (ignoring 'not-a-date' and '2025-02-30')
            rep_none = run_full_strategy_regression(db_path, as_of=None, max_eval_dates=12)
            self.assertTrue(rep_none["database_unchanged"])
            self.assertEqual(rep_none["as_of"], true_last_iso)
            self.assertEqual(len(rep_none["strategies"]), len(CANONICAL_STRATEGY_IDS))

            # Verify non-vacuous execution of all 6 previously-crashing screeners!
            for sid in (
                "triple_confirmation",
                "valuation_engine",
                "entry_signal",
                "next_day_pressure",
                "swing_main",
                "rising_storm",
            ):
                s_entry = rep_none["strategies"][sid]
                self.assertIn(s_entry["status"], {"ready", "insufficient"}, f"{sid} unexpectedly unavailable: {s_entry}")
                self.assertGreater(s_entry["data_window"]["evaluated_dates"], 0, f"{sid} had 0 evaluated_dates")

            # 2) Explicit as_of=T matches as_of=None bit-for-bit across all 22 strategies
            rep_explicit = run_full_strategy_regression(db_path, as_of=true_last_iso, max_eval_dates=12)
            self.assertTrue(rep_explicit["database_unchanged"])
            self.assertEqual(rep_explicit["as_of"], true_last_iso)
            self.assertEqual(rep_none["strategies"], rep_explicit["strategies"])

    def test_pattern_fractional_volume_parity_and_end_date_lt_as_of_invariance(self):
        """OBS-I3-1/LOW-3 (int volume cast) + Rev2 Obs 2 (end_date < as_of strict invariance in pattern_rankings & etf_recommendations)."""
        with tempfile.TemporaryDirectory() as tmp:
            db_a = Path(tmp) / "base.db"
            meta = _build_rich_fixture(db_a, num_days=70)
            days = meta["days"]
            mid_iso = days[49].isoformat()  # 50 trading days (2330..2303 all have >= 40 bars)
            end_iso = days[69].isoformat()

            # Inject fractional float volume into kline_technical for 2330 to test int truncation parity
            conn_a = sqlite3.connect(str(db_a))
            try:
                conn_a.execute("UPDATE kline_technical SET volume = volume + 0.7 WHERE stock_id = '2330'")
                conn_a.commit()
            finally:
                conn_a.close()

            # Check fast pattern ranker bit-for-bit parity with compute_pattern_rankings_pit even with fractional float volumes
            eng = create_read_only_engine(db_a)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    pidx, _, eq_sids, _ = _load_kline_and_price_index(
                        db, tables, cols, as_of=days[49], start_date=None, include_adjusted=False
                    )
                    iso_week = {
                        d_i: f"{date.fromisoformat(d_i).isocalendar()[0]}-W{date.fromisoformat(d_i).isocalendar()[1]:02d}"
                        for d_i in pidx.all_dates_iso
                    }
                    active_items = []
                    for sid in sorted(eq_sids):
                        ser = pidx.get(sid)
                        b_list = [
                            {
                                "date": ser.dates[i],
                                "open": float(ser.opens[i]),
                                "high": float(ser.highs[i]),
                                "low": float(ser.lows[i]),
                                "close": float(ser.closes[i]),
                                "volume": int(ser.volumes[i]),
                            }
                            for i in range(len(ser.dates))
                        ]
                        ws, we, wb = _precompute_weekly_runs(b_list, iso_week)
                        active_items.append(
                            (sid, sid, b_list[-240:], _slice_precomputed_weekly_bars(b_list, ws, we, wb, 0, len(b_list)))
                        )
                    ref = compute_pattern_rankings_pit(
                        db, days[49], top_n=20, min_volume=0, universe=[(s, s) for s in sorted(eq_sids)]
                    )
                    fast = _compute_pattern_rankings_pit_fast(days[49], active_items, top_n=20, min_volume=0)
                    self.assertEqual(ref, fast)
            finally:
                eng.dispose()

            # Rev2 Obs 2: Add an unpriced ETF ('00878') holding row in BOTH db_a & db_b before mid_iso,
            # then in db_b ONLY add kline bars strictly in (mid_iso, end_iso] for '00878' AND late-qualifying
            # equity '8888' (20 bars before mid_iso + 20 bars after mid_iso -> crosses 40 bars ONLY after mid_iso!).
            # Evaluating with (as_of=end_iso, end_date=mid_iso) must produce IDENTICAL results!
            conn_a2 = sqlite3.connect(str(db_a))
            try:
                conn_a2.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('8888', 'LateIPO', 'Semi', 'twse')")
                conn_a2.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('00878', '國泰永續高股息', '國泰投信', 0, 1)")
                conn_a2.execute(
                    "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES (?, '00878', '2330', '台積電', 40.0, 300000)",
                    (days[10].isoformat(),),
                )
                for idx in range(30, 50):
                    conn_a2.execute(
                        "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, '8888', 50, 52, 49, 51, 2000)",
                        (days[idx].isoformat(),),
                    )
                conn_a2.commit()
            finally:
                conn_a2.close()

            db_b = Path(tmp) / "post_end_added.db"
            db_b.write_bytes(db_a.read_bytes())
            conn_b = sqlite3.connect(str(db_b))
            try:
                # Add bars STRICTLY AFTER mid_iso so 8888 reaches 40 total bars and 00878 becomes priced only in (mid_iso, end_iso]
                for idx in range(50, 70):
                    d_i = days[idx].isoformat()
                    conn_b.execute(
                        "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, '8888', 50, 52, 49, 51, 2000)",
                        (d_i,),
                    )
                    conn_b.execute(
                        "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) VALUES (?, '00878', 20, 21, 19.5, 20.5, 5000)",
                        (d_i,),
                    )
                conn_b.commit()
            finally:
                conn_b.close()

            rep_a = run_full_strategy_regression(
                db_a, as_of=end_iso, end_date=mid_iso, strategies=["pattern_rankings", "etf_recommendations"]
            )
            rep_b = run_full_strategy_regression(
                db_b, as_of=end_iso, end_date=mid_iso, strategies=["pattern_rankings", "etf_recommendations"]
            )
            self.assertEqual(rep_a["strategies"]["pattern_rankings"], rep_b["strategies"]["pattern_rankings"])
            self.assertEqual(
                rep_a["strategies"]["etf_recommendations"]["data_window"],
                rep_b["strategies"]["etf_recommendations"]["data_window"],
            )

    def test_tier5_whitebox_ic_overflow_adjusted_overflow_and_fast_pattern_tiebreak(self):
        import warnings
        from backend.services.strategy_regression import _daily_ic_and_quintiles

        # 1. GAP-C1-03: _daily_ic_and_quintiles handles 1e200 without overflow warnings or corruption
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            p1, s1, _ = _daily_ic_and_quintiles(
                np.array([1e200, 2e200, 3e200, 4e200, 5e200], dtype=np.float64),
                np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64),
                min_cross_section=5,
            )
            p2, s2, _ = _daily_ic_and_quintiles(
                np.array([1e200, 2e200, 3e200, 4e200, 5e200], dtype=np.float64),
                np.array([1e200, 2e200, 3e200, 4e200, 5e200], dtype=np.float64),
                min_cross_section=5,
            )
            p_const, _, _ = _daily_ic_and_quintiles(
                np.array([5.0, 5.0, 5.0, 5.0, 5.0], dtype=np.float64),
                np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64),
                min_cross_section=5,
            )
        self.assertEqual([w for w in caught if issubclass(w.category, RuntimeWarning)], [])
        self.assertAlmostEqual(p1, 1.0, places=9)
        self.assertAlmostEqual(s1, 1.0, places=9)
        self.assertAlmostEqual(p2, 1.0, places=9)
        self.assertAlmostEqual(s2, 1.0, places=9)
        self.assertIsNone(p_const)

        # 2. GAP-C1-01: _load_kline_and_price_index rejects Inf dividend & OHLC overflow/underflow cleanly
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "adj_overflow.db"
            _create_all_tables(db_path)
            days = _trading_days(date(2025, 1, 2), 4)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kline_adjusted_research (
                    stock_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    adj_close REAL,
                    dividend REAL,
                    split_ratio REAL,
                    PRIMARY KEY (stock_id, date)
                )
                """
            )
            for sid in ("2330", "2317", "2454", "2881"):
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry) VALUES (?, ?, 'Semi')", (sid, sid))
            for d_obj in days:
                di = d_obj.isoformat()
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',1e-5,1e-5,1e-5,1e-5,1000)", (di,))
                conn.execute("INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2330',?,1e308,'Infinity',1.0)", (di,))
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2317',1e-100,1e20,1e-100,1e-100,1000)", (di,))
                conn.execute("INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2317',?,1e200,0.0,1.0)", (di,))
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2454',1e30,1e30,1e30,1e30,1000)", (di,))
                conn.execute("INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2454',?,1e-300,0.0,1.0)", (di,))
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2881',100.0,101.0,99.0,100.0,1000)", (di,))
                conn.execute("INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2881',?,95.0,0.0,1.0)", (di,))
            conn.commit()
            conn.close()

            eng = create_read_only_engine(db_path)
            try:
                with Session(eng) as db:
                    tables, cols = _inspect_schema(db)
                    with warnings.catch_warnings(record=True) as caught_adj:
                        warnings.simplefilter("always", RuntimeWarning)
                        pidx, _, _, meta = _load_kline_and_price_index(
                            db, tables, cols, as_of=days[-1], start_date=None, include_adjusted=True
                        )
            finally:
                eng.dispose()
            self.assertEqual([w for w in caught_adj if issubclass(w.category, RuntimeWarning)], [])
            self.assertEqual(meta["dividend_events"], 0)
            self.assertEqual(meta["adjusted_stocks"], 1)
            self.assertEqual(meta["unadjusted_stocks"], 3)
            for bad_sid in ("2330", "2317", "2454"):
                ser = pidx.get(bad_sid)
                self.assertFalse(ser.adjusted_applied)
                self.assertTrue(np.isfinite(ser.eval_highs).all() and (ser.eval_closes > 0.0).all())
            self.assertTrue(pidx.get("2881").adjusted_applied)

        # 3. GAP-C1-05: _compute_pattern_rankings_pit_fast breaks score ties deterministically by stock_id
        from backend.services.strategy_regression import _compute_pattern_rankings_pit_fast

        days_p = _trading_days(date(2025, 1, 2), 65)
        bars_t = []
        for i, d_obj in enumerate(days_p):
            # W-shaped double bottom
            if i < 20:
                c = 120.0 - i * 1.0
            elif i < 30:
                c = 100.0 + (i - 20) * 1.2
            elif i < 42:
                c = 112.0 - (i - 30) * 1.0
            else:
                c = 100.0 + (i - 42) * 1.0
            bars_t.append({"date": d_obj.isoformat(), "open": c - 0.5, "high": c + 1.0, "low": c - 1.0, "close": c, "volume": 2000})
        a_first = [("2330", "A", bars_t, []), ("2317", "B", bars_t, [])]
        b_first = [("2317", "B", bars_t, []), ("2330", "A", bars_t, [])]
        res_a = _compute_pattern_rankings_pit_fast(days_p[-1], a_first, top_n=1, min_volume=0)
        res_b = _compute_pattern_rankings_pit_fast(days_p[-1], b_first, top_n=1, min_volume=0)
        self.assertEqual(res_a, res_b)
        for sec in res_a["sections"]:
            if sec["items"]:
                self.assertEqual(sec["items"][0]["stock_id"], "2317")
        for wr in res_a["weighted_rankings"]:
            if wr["items"]:
                self.assertEqual(wr["items"][0]["stock_id"], "2317")


if __name__ == "__main__":
    unittest.main()
