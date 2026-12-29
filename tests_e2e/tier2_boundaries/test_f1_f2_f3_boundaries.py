"""Tier 2 E2E Boundary Tests: F1 (PIT Hardening), F2 (Regression Engine), F3 (Quantitative Diagnostics).

18 opaque-box boundary-value and negative/error-handling tests (F1=6, F2=6, F3=6)
covering statutory Taiwan filing dates, TDCC Friday vs Monday release lags, 1000x
share-vs-lot unit conversions, zero-volume/NULL-OHLC placeholders, fixed required=3
high-risk threshold, empty/missing/invalid/WAL SQLite edge cases, limit-up/limit-down
locks, 35%/14d discontinuity boundaries, n=29 vs n=30 readiness, PF=None vs PF=0.0,
and exit-day Simpson's Paradox Petersen t-stat & sleeve MDD invariants.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import (
    CANONICAL_STRATEGY_IDS,
    assert_all_finite,
    assert_regression_report_schema,
    assert_sqlite_unchanged,
    import_contract_module,
    load_strict_json,
    petersen_daily_t_stat_oracle,
    require_callable_params,
    require_contract_attr,
    require_repo_file,
    run_python_cli,
    sleeve_max_drawdown_oracle,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import (
    create_empty_schema_db,
    create_market_fixture_db,
    create_pit_boundary_db,
    finalize_sqlite_file,
    initialize_three_layer_schema,
)


def _open_session(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionMaker()


def _create_active_wal_with_extra_rows(src_db: Path, wal_db: Path) -> Path:
    """Clone src_db to wal_db and materialize 5 WAL-only kline rows with stabilized -shm."""
    shutil.copy2(src_db, wal_db)
    stage_db = Path(f"{wal_db}.stage")
    stage_wal = Path(f"{wal_db}.stage-wal")
    stage_shm = Path(f"{wal_db}.stage-shm")
    wal_file = Path(f"{wal_db}-wal")
    shm_file = Path(f"{wal_db}-shm")

    conn1 = sqlite3.connect(str(wal_db))
    conn2: sqlite3.Connection | None = None
    try:
        conn1.execute("PRAGMA journal_mode=WAL")
        conn1.execute("PRAGMA wal_autocheckpoint=0")
        conn2 = sqlite3.connect(str(wal_db), isolation_level=None)
        conn2.execute("BEGIN")
        conn2.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        conn1.execute(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES ('9876', 'WAL測試', '電子零組件業', '2015-01-01', 'twse', '2026-06-30')"
        )
        for d_str in ("2026-06-22", "2026-06-23", "2026-06-24", "2026-06-25", "2026-06-26"):
            conn1.execute(
                "INSERT INTO kline_technical (stock_id, date, open, high, low, close, volume) "
                "VALUES ('9876', ?, 50.0, 51.0, 49.5, 50.5, 1000)",
                (d_str,),
            )
        conn1.commit()
        if not wal_file.is_file() or wal_file.stat().st_size <= 0:
            raise RuntimeError(f"Failed to materialize non-empty WAL for {wal_db}")
        shutil.copy2(wal_db, stage_db)
        shutil.copy2(wal_file, stage_wal)
        if shm_file.is_file():
            shutil.copy2(shm_file, stage_shm)
    finally:
        if conn2 is not None:
            try:
                conn2.execute("ROLLBACK")
            except Exception:
                pass
            conn2.close()
        conn1.close()

    os.replace(stage_db, wal_db)
    os.replace(stage_wal, wal_file)
    if stage_shm.is_file():
        os.replace(stage_shm, shm_file)

    warm = sqlite3.connect(f"{wal_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        warm.execute("PRAGMA query_only=ON")
        warm.execute("SELECT COUNT(*) FROM kline_technical WHERE stock_id = '9876'").fetchall()
    finally:
        warm.close()
    return wal_file


def _compute_trailing_indicators(closes: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compute strictly trailing 20-bar MA and 1-bar MA20 slope (%) in float64."""
    s = pd.Series(closes, dtype=np.float64)
    ma20 = s.rolling(20, min_periods=20).mean()
    slope = (ma20 / ma20.shift(1) - 1.0) * 100.0
    return ma20.to_numpy(dtype=np.float64), slope.to_numpy(dtype=np.float64)


def _build_statutory_filing_db(
    tmp_dir: str | Path,
    *,
    rev_rows: list[tuple[str, str, int, int, float, float]],
    eps_rows: list[tuple[str, str, int, int, float]],
    filename: str = "statutory_filing.db",
) -> tuple[Path, dict[str, str]]:
    """Build a 6-stock AI伺服器 DB where technicals, breadth, and trust pass on all 12 boundary weekdays.

    Only monthly_revenue / quarterly_eps statutory filing rules toggle stock membership.
    Verified weekday boundary pairs:
      - Monthly rev (regular):  2026-04-09 (Thu) vs 2026-04-10 (Fri)
      - Monthly rev (Dec->Jan): 2025-01-09 (Thu) vs 2025-01-10 (Fri)
      - Quarterly EPS Q4:       2026-03-30 (Mon) vs 2026-03-31 (Tue)
      - Quarterly EPS Q1:       2026-05-14 (Thu) vs 2026-05-15 (Fri)
      - Quarterly EPS Q2:       2026-08-13 (Thu) vs 2026-08-14 (Fri)
      - Quarterly EPS Q3:       2025-11-13 (Thu) vs 2025-11-14 (Fri)
    """
    db_path = Path(tmp_dir) / filename
    initialize_three_layer_schema(db_path, include_adjusted=False)

    sids = ("8358", "2330", "2382", "3231", "6669", "2317")
    group_map = {sid: "AI伺服器" for sid in sids}
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2024-05-01", "2026-08-20")]
    boundary_dates = {
        "2025-01-09",
        "2025-01-10",
        "2025-11-13",
        "2025-11-14",
        "2026-03-30",
        "2026-03-31",
        "2026-04-09",
        "2026-04-10",
        "2026-05-14",
        "2026-05-15",
        "2026-08-13",
        "2026-08-14",
    }

    n = len(bdates)
    closes = 50.0 + 0.5 * np.arange(n, dtype=np.float64)
    ma20_arr, slope_arr = _compute_trailing_indicators(closes)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, '2015-01-01', 'twse', '2026-08-20')",
            [(sid, f"測試{sid}", "電子零組件業") for sid in sids],
        )
        conn.executemany(
            "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES (?, ?, '電子零組件業', 'AI伺服器', '[\"AI伺服器\"]', '2026-08-20 00:00:00')",
            [(sid, f"測試{sid}") for sid in sids],
        )

        kline_batch: list[tuple[Any, ...]] = []
        inst_batch: list[tuple[Any, ...]] = []
        for sid in sids:
            for idx, d_str in enumerate(bdates):
                c = float(closes[idx])
                vol = 3400 if d_str in boundary_dates else 2000
                ma20 = float(ma20_arr[idx]) if np.isfinite(ma20_arr[idx]) else None
                slope = float(slope_arr[idx]) if np.isfinite(slope_arr[idx]) else None
                kline_batch.append(
                    (
                        sid,
                        d_str,
                        round(c - 0.05, 4),
                        round(c + 0.10, 4),
                        round(c - 0.10, 4),
                        round(c, 4),
                        vol,
                        ma20,
                        slope,
                        55.0,
                        50.0,
                    )
                )
                inst_batch.append((sid, d_str, "Investment_Trust", 400_000, 100_000))

        conn.executemany(
            "INSERT INTO kline_technical "
            "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct, kd_k, kd_d) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            kline_batch,
        )
        conn.executemany(
            "INSERT INTO institutional_daily (stock_id, date, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
            inst_batch,
        )
        conn.executemany(
            "INSERT INTO monthly_revenue (stock_id, date, revenue_year, revenue_month, revenue, yoy_pct) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rev_rows,
        )
        conn.executemany(
            "INSERT INTO quarterly_eps (stock_id, date, year, quarter, eps_basic) "
            "VALUES (?, ?, ?, ?, ?)",
            eps_rows,
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path, group_map


def _build_controlled_breakout_db(
    tmp_dir: str | Path,
    *,
    n_stocks: int,
    n_years: int,
    outcome_mode: str,
    filename: str = "controlled_breakout.db",
) -> Path:
    """Build a deterministic DB emitting 1 clean breakout_base signal per stock per year.

    outcome_mode:
      - 'win': guaranteed steady rally (+1.6%/bar for 5d, +0.3%/bar for 6..25d -> >+5% net)
      - 'lose': guaranteed steady selloff (-2.2%/bar for 5d, -0.3%/bar for 6..25d -> <-5% net, never limit-down)
      - 'limit_down_5d': normal entry t+1, then exact -10% limit-down lock on t+5
      - 'normal_5d_drop': identical control to 'limit_down_5d' except normal -4% intraday bar on t+5
    """
    db_path = Path(tmp_dir) / filename
    initialize_three_layer_schema(db_path, include_adjusted=False)

    start_year = 2024
    end_year = start_year + n_years - 1
    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range(f"{start_year}-01-02", f"{end_year}-12-31")]
    n_bars = len(bdates)

    # Identify 1 clean signal index per year (with >= 70 prior bars and >= 30 future bars in that year)
    sig_indices: list[int] = []
    for yr in range(start_year, end_year + 1):
        yr_indices = [i for i, d in enumerate(bdates) if d.startswith(f"{yr}-")]
        sig_idx = yr_indices[75] if len(yr_indices) > 110 else yr_indices[len(yr_indices) // 2]
        sig_indices.append(sig_idx)

    sids = [f"{3001 + i:04d}" for i in range(n_stocks)]
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, '2015-01-01', 'twse', '2025-12-31')",
            [(sid, f"控制{sid}", "電子零組件業") for sid in sids],
        )
        kline_batch: list[tuple[Any, ...]] = []
        for s_idx, sid in enumerate(sids):
            opens = np.empty(n_bars, dtype=np.float64)
            highs = np.empty(n_bars, dtype=np.float64)
            lows = np.empty(n_bars, dtype=np.float64)
            closes = np.empty(n_bars, dtype=np.float64)
            vols = np.full(n_bars, 1000, dtype=np.int64)

            price = 100.0 + (s_idx % 5) * 2.0
            i = 0
            sig_set = set(sig_indices)
            while i < n_bars:
                if i in sig_set:
                    # Breakout bar: strictly above trailing 60-bar high, positive MA20 slope, vol_ratio >= 2.0
                    prev_max = float(np.max(highs[max(0, i - 60) : i])) if i > 0 else price
                    c_sig = max(price * 1.02, prev_max * 1.02)
                    opens[i] = c_sig * 0.992
                    highs[i] = c_sig * 1.005
                    lows[i] = c_sig * 0.990
                    closes[i] = c_sig
                    vols[i] = 2400
                    price = c_sig

                    # Post-signal path for next 25 bars (volume=1000 prevents secondary breakouts)
                    for step in range(1, 26):
                        j = i + step
                        if j >= n_bars:
                            break
                        if outcome_mode == "win":
                            daily_mult = 1.016 if step <= 5 else 1.003
                            o_j = price * 1.001
                            c_j = price * daily_mult
                            opens[j] = o_j
                            highs[j] = max(o_j, c_j) * 1.005
                            lows[j] = min(o_j, c_j) * 0.995
                            closes[j] = c_j
                            price = c_j
                        elif outcome_mode == "lose":
                            daily_mult = 0.978 if step <= 5 else 0.997
                            o_j = price * 0.999
                            c_j = price * daily_mult
                            opens[j] = o_j
                            highs[j] = max(o_j, c_j) * 1.005
                            lows[j] = min(o_j, c_j) * 0.995
                            closes[j] = c_j
                            price = c_j
                        elif outcome_mode == "limit_down_5d":
                            if step == 5:
                                lock_px = round(price * 0.90, 2)
                                opens[j] = lock_px
                                highs[j] = lock_px
                                lows[j] = lock_px
                                closes[j] = lock_px
                                price = lock_px
                            else:
                                o_j = price * 1.001
                                c_j = price * 1.005
                                opens[j] = o_j
                                highs[j] = max(o_j, c_j) * 1.006
                                lows[j] = min(o_j, c_j) * 0.994
                                closes[j] = c_j
                                price = c_j
                        elif outcome_mode == "normal_5d_drop":
                            if step == 5:
                                o_j = price * 0.985
                                c_j = price * 0.960
                                opens[j] = o_j
                                highs[j] = o_j * 1.01
                                lows[j] = c_j * 0.99
                                closes[j] = c_j
                                price = c_j
                            else:
                                o_j = price * 1.001
                                c_j = price * 1.005
                                opens[j] = o_j
                                highs[j] = max(o_j, c_j) * 1.006
                                lows[j] = min(o_j, c_j) * 0.994
                                closes[j] = c_j
                                price = c_j
                        vols[j] = 1000
                    i += 26
                    continue

                # Gentle smooth rise so MA20 slope is strictly positive before each signal
                price = price * 1.0025
                opens[i] = price * 0.998
                highs[i] = price * 1.003
                lows[i] = price * 0.996
                closes[i] = price
                vols[i] = 1000
                i += 1

            ma20_arr, slope_arr = _compute_trailing_indicators(closes)
            for idx, d_str in enumerate(bdates):
                kline_batch.append(
                    (
                        sid,
                        d_str,
                        round(float(opens[idx]), 4),
                        round(float(highs[idx]), 4),
                        round(float(lows[idx]), 4),
                        round(float(closes[idx]), 4),
                        int(vols[idx]),
                        float(ma20_arr[idx]) if np.isfinite(ma20_arr[idx]) else None,
                        float(slope_arr[idx]) if np.isfinite(slope_arr[idx]) else None,
                    )
                )

        conn.executemany(
            "INSERT INTO kline_technical "
            "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            kline_batch,
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


def _build_simpson_crash_db(tmp_dir: str | Path, *, filename: str = "simpson_crash.db") -> Path:
    """Build a 30-stock 2-year DB exhibiting exit-day Simpson's Paradox in BOTH 2024 and 2025.

    In each calendar year:
      - 20 staggered single-stock breakout trades exit on 20 distinct dates at ~+3.0% net.
      - 30 synchronized breakout trades (all 30 stocks on the same day) exit on 1 crash date at ~-9.9% net.
      - Trade-level mean ~ -4.7% (< 0), while naive equal-weight daily mean ~ +2.4% (> 0).
      - Petersen (2009) cluster-robust daily_t_stat MUST remain strictly negative (< 0).
    """
    db_path = Path(tmp_dir) / filename
    initialize_three_layer_schema(db_path, include_adjusted=False)

    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2024-01-02", "2025-12-31")]
    n_bars = len(bdates)
    yr2024 = [i for i, d in enumerate(bdates) if d.startswith("2024-")]
    yr2025 = [i for i, d in enumerate(bdates) if d.startswith("2025-")]

    # Per-year base index (>= 70 bars into year) and crash index (well past all 20 staggered trades + cooldown)
    year_plans = [
        (yr2024[72], yr2024[165]),
        (yr2025[72], yr2025[165]),
    ]
    sids = [f"{4001 + i:04d}" for i in range(30)]

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, '2015-01-01', 'twse', '2025-12-31')",
            [(sid, f"辛普森{sid}", "電子零組件業") for sid in sids],
        )
        kline_batch: list[tuple[Any, ...]] = []
        for s_idx, sid in enumerate(sids):
            opens = np.empty(n_bars, dtype=np.float64)
            highs = np.empty(n_bars, dtype=np.float64)
            lows = np.empty(n_bars, dtype=np.float64)
            closes = np.empty(n_bars, dtype=np.float64)
            vols = np.full(n_bars, 1000, dtype=np.int64)

            win_sigs = {base + s_idx * 2 for base, _ in year_plans} if s_idx < 20 else set()
            crash_sigs = {crash for _, crash in year_plans}

            price = 100.0 + (s_idx % 7) * 1.5
            i = 0
            while i < n_bars:
                if i in win_sigs:
                    prev_max = float(np.max(highs[max(0, i - 60) : i]))
                    c_sig = max(price * 1.015, prev_max * 1.015)
                    opens[i] = c_sig * 0.995
                    highs[i] = c_sig * 1.003
                    lows[i] = c_sig * 0.993
                    closes[i] = c_sig
                    vols[i] = 2400
                    price = c_sig
                    for step in range(1, 7):
                        j = i + step
                        if j >= n_bars:
                            break
                        o_j = price * 1.0005
                        # +0.76%/bar over 5 bars -> ~+3.85% gross -> ~+3.05% net
                        c_j = price * (1.0076 if step <= 5 else 1.001)
                        opens[j] = o_j
                        highs[j] = max(o_j, c_j) * 1.004
                        lows[j] = min(o_j, c_j) * 0.996
                        closes[j] = c_j
                        vols[j] = 1000
                        price = c_j
                    i += 7
                    continue

                if i in crash_sigs:
                    prev_max = float(np.max(highs[max(0, i - 60) : i]))
                    c_sig = max(price * 1.015, prev_max * 1.015)
                    opens[i] = c_sig * 0.995
                    highs[i] = c_sig * 1.003
                    lows[i] = c_sig * 0.993
                    closes[i] = c_sig
                    vols[i] = 2400
                    price = c_sig
                    for step in range(1, 22):
                        j = i + step
                        if j >= n_bars:
                            break
                        o_j = price * 0.9995
                        # -1.9%/bar over 5 bars -> ~-9.15% gross -> ~-9.9% net (no limit-down lock, < 35%)
                        c_j = price * (0.981 if step <= 5 else 0.998)
                        opens[j] = o_j
                        highs[j] = max(o_j, c_j) * 1.004
                        lows[j] = min(o_j, c_j) * 0.996
                        closes[j] = c_j
                        vols[j] = 1000
                        price = c_j
                    i += 22
                    continue

                price = price * 1.0022
                opens[i] = price * 0.998
                highs[i] = price * 1.003
                lows[i] = price * 0.996
                closes[i] = price
                vols[i] = 1000
                i += 1

            ma20_arr, slope_arr = _compute_trailing_indicators(closes)
            for idx, d_str in enumerate(bdates):
                kline_batch.append(
                    (
                        sid,
                        d_str,
                        round(float(opens[idx]), 4),
                        round(float(highs[idx]), 4),
                        round(float(lows[idx]), 4),
                        round(float(closes[idx]), 4),
                        int(vols[idx]),
                        float(ma20_arr[idx]) if np.isfinite(ma20_arr[idx]) else None,
                        float(slope_arr[idx]) if np.isfinite(slope_arr[idx]) else None,
                    )
                )

        conn.executemany(
            "INSERT INTO kline_technical "
            "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            kline_batch,
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


class TestF1PitBoundaries(unittest.TestCase):
    """Tier 2 F1: Statutory filing dates, Friday TDCC lag, 1000x unit rules, zero-vol & required=3."""

    def test_f1_b01_monthly_revenue_9th_vs_10th_statutory_boundary(self) -> None:
        mod = import_contract_module(self, "backend.services.screening_engine")
        fn = require_contract_attr(self, mod, "screening_triple_confirmation")
        require_callable_params(self, fn, ("pit_strict", "group_map"))

        sids = ("8358", "2330", "2382", "3231", "6669", "2317")
        eps_rows: list[tuple[str, str, int, int, float]] = []
        for sid in sids:
            for yr in (2024, 2025):
                for q, q_end in ((1, "03-31"), (2, "06-30"), (3, "09-30"), (4, "12-31")):
                    eps_rows.append((sid, f"{yr}-{q_end}", yr, q, 3.0))
            eps_rows.append((sid, "2026-03-31", 2026, 1, 3.0))

        rev_rows: list[tuple[str, str, int, int, float, float]] = []
        # Control peers: positive filed revenue throughout
        for sid in ("2382", "3231", "6669", "2317"):
            for yr, mo in ((2024, 11), (2024, 12), (2026, 2), (2026, 3)):
                rev_rows.append((sid, f"{yr}-{mo:02d}-01", yr, mo, 500_000.0, 18.0))
        # 8358: regular month boundary 2026-03 revenue -> available 2026-04-10 (excluded Apr 9, included Apr 10)
        rev_rows.extend(
            [
                ("8358", "2024-11-01", 2024, 11, 400_000.0, 10.0),
                ("8358", "2026-02-01", 2026, 2, 400_000.0, -5.0),
                ("8358", "2026-03-01", 2026, 3, 520_000.0, 28.0),
            ]
        )
        # 2330: Dec -> Jan year rollover boundary 2024-12 revenue -> available 2025-01-10 (excluded Jan 9, included Jan 10)
        rev_rows.extend(
            [
                ("2330", "2024-11-01", 2024, 11, 900_000.0, -3.0),
                ("2330", "2024-12-01", 2024, 12, 1_200_000.0, 32.0),
                ("2330", "2026-02-01", 2026, 2, 1_100_000.0, 15.0),
            ]
        )

        with tempfile.TemporaryDirectory() as td:
            db_path, group_map = _build_statutory_filing_db(td, rev_rows=rev_rows, eps_rows=eps_rows)
            eng, db = _open_session(db_path)
            try:
                with self.subTest("2026-03_rev_Apr9_vs_Apr10"):
                    res_apr9 = fn(db, as_of=date(2026, 4, 9), pit_strict=True, group_map=group_map)
                    res_apr10 = fn(db, as_of=date(2026, 4, 10), pit_strict=True, group_map=group_map)
                    res_legacy = fn(db, as_of=date(2026, 4, 9), pit_strict=False, group_map=group_map)

                    ids_apr9 = {r["stock_id"] for r in res_apr9}
                    map_apr10 = {r["stock_id"]: r for r in res_apr10}
                    ids_legacy = {r["stock_id"] for r in res_legacy}

                    self.assertNotIn("8358", ids_apr9, "2026-03 revenue must NOT be visible on 2026-04-09 (pit_strict=True)")
                    self.assertIn("8358", map_apr10, "2026-03 revenue MUST become visible on 2026-04-10 (pit_strict=True)")
                    self.assertAlmostEqual(float(map_apr10["8358"]["fundamental_revenue_yoy"]), 28.0, places=2)
                    self.assertIn("8358", ids_legacy, "Legacy pit_strict=False should preserve unlagged behavior on Apr 9")

                with self.subTest("2024-12_rev_Jan9_vs_Jan10"):
                    res_jan9 = fn(db, as_of=date(2025, 1, 9), pit_strict=True, group_map=group_map)
                    res_jan10 = fn(db, as_of=date(2025, 1, 10), pit_strict=True, group_map=group_map)

                    ids_jan9 = {r["stock_id"] for r in res_jan9}
                    map_jan10 = {r["stock_id"]: r for r in res_jan10}

                    self.assertNotIn("2330", ids_jan9, "2024-12 revenue must NOT be visible on 2025-01-09 (year rollover)")
                    self.assertIn("2330", map_jan10, "2024-12 revenue MUST become visible on 2025-01-10 (year rollover)")
                    self.assertAlmostEqual(float(map_jan10["2330"]["fundamental_revenue_yoy"]), 32.0, places=2)
            finally:
                db.close()
                eng.dispose()

    def test_f1_b02_quarterly_eps_all_four_statutory_filing_boundaries(self) -> None:
        mod = import_contract_module(self, "backend.services.screening_engine")
        fn = require_contract_attr(self, mod, "screening_triple_confirmation")
        require_callable_params(self, fn, ("pit_strict", "group_map"))

        sids = ("8358", "2330", "2382", "3231", "6669", "2317")
        rev_rows: list[tuple[str, str, int, int, float, float]] = []
        for sid in sids:
            for yr in (2024, 2025, 2026):
                for mo in range(1, 13):
                    if yr == 2026 and mo > 8:
                        continue
                    rev_rows.append((sid, f"{yr}-{mo:02d}-01", yr, mo, 500_000.0, 20.0))

        # 4 quarter-boundary target stocks + 2 always-positive control peers
        eps_rows: list[tuple[str, str, int, int, float]] = [
            # Q4 (2025Q4 avail 2026-03-31): 8358 negative in 2025Q3, positive +3.4 in 2025Q4
            ("8358", "2025-09-30", 2025, 3, -0.4),
            ("8358", "2025-12-31", 2025, 4, 3.4),
            # Q1 (2026Q1 avail 2026-05-15): 2330 negative in 2025Q4, positive +3.1 in 2026Q1
            ("2330", "2025-12-31", 2025, 4, -0.3),
            ("2330", "2026-03-31", 2026, 1, 3.1),
            # Q2 (2026Q2 avail 2026-08-14): 2382 negative in 2026Q1, positive +3.2 in 2026Q2
            ("2382", "2026-03-31", 2026, 1, -0.2),
            ("2382", "2026-06-30", 2026, 2, 3.2),
            # Q3 (2025Q3 avail 2025-11-14): 3231 negative in 2025Q2, positive +3.3 in 2025Q3
            ("3231", "2025-06-30", 2025, 2, -0.1),
            ("3231", "2025-09-30", 2025, 3, 3.3),
        ]
        for peer in ("6669", "2317"):
            for yr, q, q_end in (
                (2025, 2, "06-30"),
                (2025, 3, "09-30"),
                (2025, 4, "12-31"),
                (2026, 1, "03-31"),
                (2026, 2, "06-30"),
            ):
                eps_rows.append((peer, f"{yr}-{q_end}", yr, q, 2.5))

        quarter_cases = (
            ("Q4", "8358", date(2026, 3, 30), date(2026, 3, 31), 3.4),
            ("Q1", "2330", date(2026, 5, 14), date(2026, 5, 15), 3.1),
            ("Q2", "2382", date(2026, 8, 13), date(2026, 8, 14), 3.2),
            ("Q3", "3231", date(2025, 11, 13), date(2025, 11, 14), 3.3),
        )

        with tempfile.TemporaryDirectory() as td:
            db_path, group_map = _build_statutory_filing_db(
                td, rev_rows=rev_rows, eps_rows=eps_rows, filename="eps_quarters.db"
            )
            eng, db = _open_session(db_path)
            try:
                for q_label, target_sid, day_before, day_of, expected_eps in quarter_cases:
                    with self.subTest(quarter=q_label, stock_id=target_sid):
                        res_before = fn(db, as_of=day_before, pit_strict=True, group_map=group_map)
                        res_on = fn(db, as_of=day_of, pit_strict=True, group_map=group_map)
                        ids_before = {r["stock_id"] for r in res_before}
                        map_on = {r["stock_id"]: r for r in res_on}

                        self.assertNotIn(
                            target_sid,
                            ids_before,
                            f"{q_label} EPS leaked one day early on {day_before} for {target_sid}",
                        )
                        self.assertIn(
                            target_sid,
                            map_on,
                            f"{q_label} EPS failed to activate on statutory date {day_of} for {target_sid}",
                        )
                        self.assertAlmostEqual(
                            float(map_on[target_sid]["fundamental_eps_basic"]),
                            expected_eps,
                            places=2,
                        )
            finally:
                db.close()
                eng.dispose()

    def test_f1_b03_friday_tdcc_release_boundary_friday_vs_monday(self) -> None:
        mod = import_contract_module(self, "backend.services.screening_bulk")
        bulk_struct = require_contract_attr(self, mod, "bulk_custodian_structure")
        bulk_chg = require_contract_attr(self, mod, "bulk_custodian_change")
        require_callable_params(self, bulk_struct, ("strict_pit",))
        require_callable_params(self, bulk_chg, ("strict_pit",))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            fri_dt = date.fromisoformat(pit["friday_date"])   # 2026-05-15 (Fri)
            mon_dt = date.fromisoformat(pit["monday_date"])   # 2026-05-18 (Mon)

            eng, db = _open_session(pit["db_path"])
            try:
                # Friday close (strict_pit=True): same-day Friday snapshot excluded -> sees 2026-05-08
                s_fri = bulk_struct(db, fri_dt, strict_pit=True)
                c_fri = bulk_chg(db, fri_dt, strict_pit=True)
                self.assertEqual(str(s_fri["8358"]["as_of"])[:10], pit["prior_friday"])
                self.assertEqual(int(s_fri["8358"]["small_people"]), 15200)
                self.assertEqual(int(s_fri["8358"]["small_people_change"]), -800)
                self.assertEqual(int(c_fri["8358"]["people"]), 21000)
                self.assertLess(int(c_fri["8358"]["delta"]), 0)

                # Monday (strict_pit=True): Friday snapshot is now strictly < Monday -> visible
                s_mon = bulk_struct(db, mon_dt, strict_pit=True)
                c_mon = bulk_chg(db, mon_dt, strict_pit=True)
                self.assertEqual(str(s_mon["8358"]["as_of"])[:10], pit["friday_date"])
                self.assertEqual(int(s_mon["8358"]["small_people"]), 25000)
                self.assertEqual(int(s_mon["8358"]["small_people_change"]), 9800)
                self.assertEqual(int(c_mon["8358"]["people"]), 35000)
                self.assertGreater(int(c_mon["8358"]["delta"]), 0)

                # Friday close (strict_pit=False legacy compatibility): sees same-day Friday snapshot
                s_legacy = bulk_struct(db, fri_dt, strict_pit=False)
                self.assertEqual(str(s_legacy["8358"]["as_of"])[:10], pit["friday_date"])
                self.assertEqual(int(s_legacy["8358"]["small_people"]), 25000)
            finally:
                db.close()
                eng.dispose()

    def test_f1_b04_volume_1000x_share_vs_lot_unit_boundary(self) -> None:
        bulk_mod = import_contract_module(self, "backend.services.screening_bulk")
        se_mod = import_contract_module(self, "backend.services.screening_engine")
        bulk_inst = require_contract_attr(self, bulk_mod, "bulk_institutional_nets")
        bulk_branch = require_contract_attr(self, bulk_mod, "bulk_branch_nets")
        bulk_kline = require_contract_attr(self, bulk_mod, "bulk_kline_on_date")
        rising_fn = require_contract_attr(self, se_mod, "screening_rising_storm")
        require_callable_params(self, bulk_inst, ("strict_recency",))
        require_callable_params(self, bulk_branch, ("strict_recency",))
        require_callable_params(self, rising_fn, ("strict_recency",))

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "unit_boundary.db"
            initialize_three_layer_schema(db_path, include_adjusted=False)
            as_of_str = "2026-05-14"
            as_of_dt = date(2026, 5, 14)
            bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2026-04-20", as_of_str)]

            conn = sqlite3.connect(str(db_path))
            try:
                conn.executemany(
                    "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES (?, ?, ?, '2015-01-01', 'twse', '2026-05-14')",
                    [
                        ("8358", "金居", "電子零組件業"),
                        ("2330", "台積電", "半導體業"),
                    ],
                )
                for sid, asof_vol in (("8358", 1500), ("2330", 1499)):
                    for idx, d_str in enumerate(bdates):
                        vol = asof_vol if d_str == as_of_str else 1600
                        c = 100.0 + idx * 0.4
                        conn.execute(
                            "INSERT INTO kline_technical (stock_id, date, open, high, low, close, volume) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (sid, d_str, c - 0.2, c + 0.5, c - 0.5, c, vol),
                        )
                        # institutional_daily is in SHARES: 1,500,000 shares == 1,500.0 lots
                        conn.execute(
                            "INSERT INTO institutional_daily (stock_id, date, name, buy, sell) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (sid, d_str, "Foreign_Investor", 1_500_000, 0),
                        )
                        # daily_chip is in BOARD LOTS: 1,500 lots (NEVER divide by 1000)
                        conn.execute(
                            "INSERT INTO daily_chip (stock_id, date, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (sid, d_str, "9200", "凱基台北", c, 1500, 0),
                        )
                    # Falling TDCC small & total accounts -> clears >=2 independent confirmations
                    for tdcc_d, small_p, tot_p in (("2026-05-01", 16000, 22000), ("2026-05-08", 15000, 20500)):
                        conn.execute(
                            "INSERT INTO custodian_shareholders (stock_id, date, holding_shares_level, people, unit, percent) "
                            "VALUES (?, ?, '1', ?, ?, ?)",
                            (sid, tdcc_d, small_p, small_p * 1000, 10.0),
                        )
                        conn.execute(
                            "INSERT INTO custodian_shareholders (stock_id, date, holding_shares_level, people, unit, percent) "
                            "VALUES (?, ?, '17', ?, ?, ?)",
                            (sid, tdcc_d, tot_p, tot_p * 1000, 100.0),
                        )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            eng, db = _open_session(db_path)
            try:
                inst_1d = bulk_inst(db, as_of_dt, (1,), strict_recency=True)
                branch_1d = bulk_branch(db, as_of_dt, (1,), strict_recency=True)
                kdf = bulk_kline(db, as_of_dt)

                self.assertAlmostEqual(float(inst_1d["8358"][1]), 1500.0, delta=1e-6)
                self.assertAlmostEqual(float(branch_1d["8358"][1]), 1500.0, delta=1e-6)
                k8358 = kdf[kdf["stock_id"] == "8358"]
                self.assertEqual(len(k8358), 1)
                self.assertEqual(int(k8358.iloc[0]["volume"]), 1500)

                rs_inst = rising_fn(db, as_of_dt, min_volume=1500, use_branch_for_main=False, strict_recency=True)
                rs_inst_map = {r["stock_id"]: r for r in rs_inst}
                self.assertIn("8358", rs_inst_map, "Exact min_volume=1500 boundary must pass rising_storm (inst proxy)")
                self.assertNotIn("2330", rs_inst_map, "volume=1499 < min_volume=1500 must be excluded")
                self.assertAlmostEqual(float(rs_inst_map["8358"]["main_1"]), 1500.0, delta=1e-6)
                self.assertEqual(int(rs_inst_map["8358"]["volume"]), 1500)
                self.assertEqual(rs_inst_map["8358"]["main_source"], "institutional_proxy")

                rs_branch = rising_fn(db, as_of_dt, min_volume=1500, use_branch_for_main=True, strict_recency=True)
                rs_branch_map = {r["stock_id"]: r for r in rs_branch}
                self.assertIn("8358", rs_branch_map, "Exact min_volume=1500 boundary must pass rising_storm (broker branch)")
                self.assertNotIn("2330", rs_branch_map, "volume=1499 < min_volume=1500 must be excluded")
                self.assertAlmostEqual(float(rs_branch_map["8358"]["main_1"]), 1500.0, delta=1e-6)
                self.assertEqual(rs_branch_map["8358"]["main_source"], "broker_branch")
            finally:
                db.close()
                eng.dispose()

    def test_f1_b05_zero_volume_and_null_ohlc_placeholders_excluded(self) -> None:
        bulk_mod = import_contract_module(self, "backend.services.screening_bulk")
        se_mod = import_contract_module(self, "backend.services.screening_engine")
        pr_mod = import_contract_module(self, "backend.services.pattern_ranker")
        val_mod = import_contract_module(self, "backend.services.valuation_engine")
        bt_mod = import_contract_module(self, "backend.services.backtest")

        bulk_kline = require_contract_attr(self, bulk_mod, "bulk_kline_on_date")
        rising_fn = require_contract_attr(self, se_mod, "screening_rising_storm")
        triple_fn = require_contract_attr(self, se_mod, "screening_triple_confirmation")
        compute_pit = require_contract_attr(self, pr_mod, "compute_pattern_rankings_pit")
        eval_val_pit = require_contract_attr(self, val_mod, "evaluate_valuation_pit")
        bt_fn = require_contract_attr(self, bt_mod, "backtest_strong_buy")
        require_callable_params(self, triple_fn, ("pit_strict", "group_map"))
        require_callable_params(self, bt_fn, ("execution_mode", "apply_costs"))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_str = pit["as_of"]
            as_of_dt = date.fromisoformat(as_of_str)
            bt_sig_dt = date.fromisoformat(pit["bt_sig_date"])
            bt_entry_str = pit["bt_entry_date"]
            bt_exit_p1_dt = date.fromisoformat(pit["bt_exit_date_plus1"])

            conn = sqlite3.connect(str(db_path))
            try:
                # Set 1904's as_of-2 bar to a distinct valid close=95.0, vol=2000 so valuation must resolve 95.0
                dates_1904 = [
                    r[0]
                    for r in conn.execute(
                        "SELECT date FROM kline_technical WHERE stock_id = '1904' AND date <= ? ORDER BY date DESC LIMIT 3",
                        (as_of_str,),
                    ).fetchall()
                ]
                self.assertEqual(len(dates_1904), 3)
                d_asof_m2 = dates_1904[2]
                conn.execute(
                    "UPDATE kline_technical SET open=94.5, high=95.5, low=94.0, close=95.0, volume=2000 "
                    "WHERE stock_id='1904' AND date=?",
                    (d_asof_m2,),
                )

                # Clone 8358 into 1906, then inject zero-volume placeholders on bt_entry_date and as_of
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('1906', '停牌測試', '電子零組件業', '2015-01-01', 'twse', '2026-05-14')"
                )
                conn.execute(
                    "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
                    "SELECT '1906', '停牌測試', industry, precise_group, hot_tags, updated_at FROM stock_theme_cache WHERE stock_id='8358'"
                )
                conn.execute(
                    "INSERT INTO kline_technical "
                    "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct, "
                    " boll_upper, boll_mid, boll_lower, kd_k, kd_d) "
                    "SELECT '1906', date, open, high, low, close, volume, ma20, ma20_slope_pct, "
                    "       boll_upper, boll_mid, boll_lower, kd_k, kd_d "
                    "FROM kline_technical WHERE stock_id='8358'"
                )
                conn.execute(
                    "INSERT INTO institutional_daily (stock_id, date, name, buy, sell) "
                    "SELECT '1906', date, name, buy, sell FROM institutional_daily WHERE stock_id='8358'"
                )
                conn.execute(
                    "INSERT INTO daily_chip (stock_id, date, securities_trader_id, securities_trader, price, buy, sell) "
                    "SELECT '1906', date, securities_trader_id, securities_trader, price, buy, sell FROM daily_chip WHERE stock_id='8358'"
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (stock_id, date, holding_shares_level, people, unit, percent) "
                    "SELECT '1906', date, holding_shares_level, people, unit, percent "
                    "FROM custodian_shareholders WHERE stock_id='8358'"
                )
                conn.execute(
                    "UPDATE kline_technical SET volume = 0 WHERE stock_id = '1906' AND date = ?",
                    (bt_entry_str,),
                )
                conn.execute(
                    "UPDATE kline_technical SET close = 77.0, volume = 0 WHERE stock_id = '1906' AND date = ?",
                    (as_of_str,),
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            group_map = dict(pit["group_map"])
            group_map["1906"] = "AI伺服器"
            before = snapshot_sqlite_hashes(db_path)

            eng, db = _open_session(db_path)
            try:
                kdf = bulk_kline(db, as_of_dt)
                kline_ids = set(kdf["stock_id"].astype(str))
                self.assertNotIn("1904", kline_ids)
                self.assertNotIn("1906", kline_ids)

                rs_ids = {r["stock_id"] for r in rising_fn(db, as_of_dt, min_volume=1)}
                self.assertNotIn("1904", rs_ids)
                self.assertNotIn("1906", rs_ids)

                tc_ids = {
                    r["stock_id"]
                    for r in triple_fn(db, as_of=as_of_dt, min_volume=1, pit_strict=True, group_map=group_map)
                }
                self.assertNotIn("1904", tc_ids)
                self.assertNotIn("1906", tc_ids)

                pat = compute_pit(db, as_of_dt, top_n=100, min_volume=0)
                pat_ids: set[str] = set()

                def _collect_sids(obj: Any) -> None:
                    if isinstance(obj, dict):
                        if obj.get("stock_id") is not None:
                            pat_ids.add(str(obj["stock_id"]))
                        for v in obj.values():
                            _collect_sids(v)
                    elif isinstance(obj, list):
                        for elem in obj:
                            _collect_sids(elem)

                _collect_sids(pat.get("sections"))
                _collect_sids(pat.get("weighted_rankings"))
                self.assertNotIn("1904", pat_ids)
                self.assertNotIn("1906", pat_ids)

                val_map = eval_val_pit(db, as_of_dt)
                if "1904" in val_map:
                    c_1904 = val_map["1904"].get("current_close")
                    if c_1904 is not None:
                        self.assertAlmostEqual(float(c_1904), 95.0, places=2)

                bt_trades = bt_fn(
                    db,
                    bt_sig_dt,
                    bt_exit_p1_dt,
                    hold_days=5,
                    min_volume=1,
                    execution_mode="next_open",
                    apply_costs=True,
                )
                self.assertIsInstance(bt_trades, list)
                bt_sids = {str(t["stock_id"]) for t in bt_trades}
                self.assertIn("8358", bt_sids, "Valid control stock 8358 should execute in next_open backtest")
                self.assertNotIn("1906", bt_sids, "Zero-volume entry day stock 1906 must be skipped")
            finally:
                db.close()
                eng.dispose()

            assert_sqlite_unchanged(self, before, db_path, context="zero-volume placeholder read-only checks")

    def test_f1_b06_high_risk_missing_retail_factor_keeps_fixed_required_3(self) -> None:
        se_mod = import_contract_module(self, "backend.services.screening_engine")
        hr_fn = require_contract_attr(self, se_mod, "screening_high_risk")
        require_callable_params(self, hr_fn, ("strict_recency", "strict_pit"))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_dt = date.fromisoformat(pit["as_of"])
            prior_fri = pit["prior_friday"]

            # Case B: clone 2615 into 2616 with ZERO custodian_shareholders rows (2 of 2 available pass)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('2616', '無集保測試', '航運業', '2015-01-01', 'twse', '2026-05-14')"
                )
                conn.execute(
                    "INSERT INTO kline_technical "
                    "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct) "
                    "SELECT '2616', date, open, high, low, close, volume, ma20, ma20_slope_pct "
                    "FROM kline_technical WHERE stock_id='2615'"
                )
                conn.execute(
                    "INSERT INTO institutional_daily (stock_id, date, name, buy, sell) "
                    "SELECT '2616', date, name, buy, sell FROM institutional_daily WHERE stock_id='2615'"
                )
                conn.execute(
                    "INSERT INTO daily_chip (stock_id, date, securities_trader_id, securities_trader, price, buy, sell) "
                    "SELECT '2616', date, securities_trader_id, securities_trader, price, buy, sell FROM daily_chip WHERE stock_id='2615'"
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            eng, db = _open_session(db_path)
            try:
                res_before = hr_fn(db, as_of_dt, min_volume=1000, strict_recency=True, strict_pit=True)
                ids_before = {r["stock_id"] for r in res_before}
                self.assertNotIn("2615", ids_before, "2/3 available factors must NOT pass required=3")
                self.assertNotIn("2616", ids_before, "2/2 available factors (missing TDCC) must NOT lower required=3")
            finally:
                db.close()
                eng.dispose()

            # Case C: flip 2615's total custodian accounts upward -> 3 of 3 available pass while retail stays None
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "UPDATE custodian_shareholders SET people = 21500 "
                    "WHERE stock_id = '2615' AND date = ? AND holding_shares_level = '17'",
                    (prior_fri,),
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            eng2, db2 = _open_session(db_path)
            try:
                res_after = hr_fn(db2, as_of_dt, min_volume=1000, strict_recency=True, strict_pit=True)
                after_map = {r["stock_id"]: r for r in res_after}
                self.assertIn("2615", after_map, "3/3 passing factors (retail None) MUST trigger high_risk")
                self.assertNotIn("2616", after_map, "2/2 passing factors must STILL be excluded")
                row = after_map["2615"]
                self.assertEqual(row["required"], 3)
                self.assertEqual(row["score"], 3)
                self.assertEqual(row["available_factor_count"], 3)
                self.assertIsNone(row["cond_retail_buy"])
                self.assertIs(row["cond_rise"], True)
                self.assertIs(row["cond_main_sell"], True)
                self.assertIs(row["cond_cust_up"], True)
            finally:
                db2.close()
                eng2.dispose()


class TestF2RegressionBoundaries(unittest.TestCase):
    """Tier 2 F2: Empty/missing DB, invalid dates, unknown strategy, min-stock gate & active WAL."""

    def test_f2_b01_empty_database_handled_gracefully(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            empty_db = create_empty_schema_db(td)
            before = snapshot_sqlite_hashes(empty_db)

            report = run_fn(empty_db, min_stock_count=0)
            assert_regression_report_schema(self, report, expected_strategies=CANONICAL_STRATEGY_IDS)
            self.assertEqual(int(report["coverage"]["kline_technical"]["rows"]), 0)
            for sid, entry in report["strategies"].items():
                self.assertIn(
                    entry["status"],
                    {"unavailable", "insufficient"},
                    f"Empty DB strategy {sid} must not report 'ready'",
                )

            out0 = Path(td) / "out_min0"
            proc0 = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(empty_db), "--output-dir", str(out0), "--min-stock-count", "0"],
            )
            self.assertEqual(proc0.returncode, 0, f"CLI empty DB min-stock-count=0 failed:\n{proc0.stderr}")
            cli_rep = load_strict_json(out0 / "regression_report.json")
            assert_regression_report_schema(self, cli_rep, expected_strategies=CANONICAL_STRATEGY_IDS)
            self.assertGreater(len((out0 / "regression_report.md").read_text(encoding="utf-8").strip()), 50)

            out1 = Path(td) / "out_min1"
            proc1 = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(empty_db), "--output-dir", str(out1), "--min-stock-count", "1"],
            )
            self.assertNotEqual(proc1.returncode, 0, "Empty DB with --min-stock-count 1 must exit nonzero")
            self.assertNotIn("Traceback (most recent call last)", proc1.stderr)
            self.assertFalse((out1 / "regression_report.json").exists())

            with self.assertRaises((ValueError, RuntimeError)):
                run_fn(empty_db, min_stock_count=1)

            assert_sqlite_unchanged(self, before, empty_db, context="empty_db regression boundaries")

    def test_f2_b02_missing_database_path_fails_closed(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            missing_db = Path(td) / "nonexistent_market_db.sqlite"
            self.assertFalse(missing_db.exists())

            with self.assertRaises(FileNotFoundError):
                run_fn(missing_db)
            self.assertFalse(missing_db.exists(), "Python API must NOT auto-create missing SQLite file")

            out_dir = Path(td) / "out_missing"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(missing_db), "--output-dir", str(out_dir)],
            )
            self.assertNotEqual(proc.returncode, 0, "CLI must exit nonzero for missing DB path")
            self.assertFalse(missing_db.exists(), "CLI must NOT auto-create missing SQLite file")
            self.assertFalse((out_dir / "regression_report.json").exists())

    def test_f2_b03_invalid_date_order_rejected(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)

            with self.assertRaises(ValueError):
                run_fn(fx.db_path, start_date="2025-12-31", end_date="2024-01-01")
            with self.assertRaises(ValueError):
                run_fn(fx.db_path, start_date="2025-13-45")

            out_dir = Path(td) / "out_bad_date"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--start-date",
                    "2025-12-31",
                    "--end-date",
                    "2024-01-01",
                ],
            )
            self.assertNotEqual(proc.returncode, 0, "CLI must reject end_date < start_date")
            self.assertFalse((out_dir / "regression_report.json").exists())
            assert_sqlite_unchanged(self, before, fx.db_path, context="invalid_date_order")

    def test_f2_b04_unknown_strategy_id_rejected(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)

            with self.assertRaises(ValueError):
                run_fn(fx.db_path, strategies=["bogus_strategy_xyz"])
            with self.assertRaises(ValueError):
                run_fn(fx.db_path, strategies=["rising_storm", "bogus_strategy_xyz"])

            out_dir = Path(td) / "out_bad_strat"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--strategies",
                    "bogus_strategy_xyz",
                ],
            )
            self.assertNotEqual(proc.returncode, 0, "CLI must reject unknown strategy ID")
            combined = (proc.stdout + "\n" + proc.stderr).lower()
            self.assertTrue(
                "bogus_strategy_xyz" in combined or "unknown" in combined,
                f"Expected diagnostic mentioning unknown strategy ID; got:\n{combined}",
            )
            self.assertFalse((out_dir / "regression_report.json").exists())
            assert_sqlite_unchanged(self, before, fx.db_path, context="unknown_strategy_id")

    def test_f2_b05_min_stock_count_gate_failure_leaves_db_unchanged(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)

            with self.assertRaises((ValueError, RuntimeError)):
                run_fn(
                    fx.db_path,
                    min_stock_count=1800,
                    strategies=["strategy_lab:annual_high_proximity"],
                )

            out_fail = Path(td) / "out_fail"
            proc_fail = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_fail),
                    "--min-stock-count",
                    "1800",
                    "--strategies",
                    "strategy_lab:annual_high_proximity",
                ],
            )
            self.assertNotEqual(proc_fail.returncode, 0, "CLI must fail when stock count < min_stock_count")
            self.assertFalse((out_fail / "regression_report.json").exists())

            # Positive control: min_stock_count=10 passes on 25-stock fixture
            ok_rep = run_fn(
                fx.db_path,
                min_stock_count=10,
                strategies=["strategy_lab:annual_high_proximity"],
            )
            assert_regression_report_schema(
                self, ok_rep, expected_strategies=("strategy_lab:annual_high_proximity",)
            )
            assert_sqlite_unchanged(self, before, fx.db_path, context="min_stock_count gate")

    def test_f2_b06_active_wal_vs_checkpointed_db_both_immutable(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            # DB A: Clean checkpointed DB (no -wal / -shm sidecars -> uses immutable=1 path)
            fx_ckpt = create_market_fixture_db(td, leave_active_wal=False, filename="ckpt.db")
            before_ckpt = snapshot_sqlite_hashes(fx_ckpt.db_path)
            self.assertIsNone(before_ckpt["wal"])
            self.assertIsNone(before_ckpt["shm"])

            # DB B: Active WAL DB containing 5 WAL-only kline rows for stock 9876
            wal_db = Path(td) / "active_wal.db"
            wal_file = _create_active_wal_with_extra_rows(fx_ckpt.db_path, wal_db)
            self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
            before_wal = snapshot_sqlite_hashes(wal_db)
            self.assertIsNotNone(before_wal["wal"])

            scoped = ["strategy_lab:annual_high_proximity"]
            rep_ckpt = run_fn(fx_ckpt.db_path, strategies=scoped)
            assert_sqlite_unchanged(self, before_ckpt, fx_ckpt.db_path, context="checkpointed DB API")
            self.assertIs(rep_ckpt["database_unchanged"], True)

            out_ckpt = Path(td) / "out_ckpt"
            proc_ckpt = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(fx_ckpt.db_path), "--output-dir", str(out_ckpt), "--strategies", scoped[0]],
            )
            self.assertEqual(proc_ckpt.returncode, 0, f"Checkpointed CLI failed:\n{proc_ckpt.stderr}")
            assert_sqlite_unchanged(self, before_ckpt, fx_ckpt.db_path, context="checkpointed DB CLI")

            rep_wal = run_fn(wal_db, strategies=scoped)
            assert_sqlite_unchanged(self, before_wal, wal_db, context="active-WAL DB API")
            self.assertIs(rep_wal["database_unchanged"], True)
            self.assertEqual(
                int(rep_wal["coverage"]["kline_technical"]["rows"]),
                int(rep_ckpt["coverage"]["kline_technical"]["rows"]) + 5,
                "Active-WAL reader must observe WAL-resident rows via ?mode=ro rather than ignoring -wal with immutable=1",
            )

            out_wal = Path(td) / "out_wal"
            proc_wal = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(wal_db), "--output-dir", str(out_wal), "--strategies", scoped[0]],
            )
            self.assertEqual(proc_wal.returncode, 0, f"Active-WAL CLI failed:\n{proc_wal.stderr}")
            assert_sqlite_unchanged(self, before_wal, wal_db, context="active-WAL DB CLI")


class TestF3QuantitativeBoundaries(unittest.TestCase):
    """Tier 2 F3: Limit locks, 35%/14d discontinuities, n=29 vs 30, PF=None/0.0, Simpson's Paradox."""

    def test_f3_b01_limit_up_entry_lock_skipped_without_consuming_cooldown(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        build_feats = require_contract_attr(self, sl_mod, "build_kline_features")
        get_masks = require_contract_attr(self, sl_mod, "strategy_masks")
        eval_recs = require_contract_attr(self, sl_mod, "evaluate_strategy_records")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2025-01-02", periods=140)]
        rows: list[dict[str, Any]] = []
        price = 80.0
        for i, d_str in enumerate(bdates):
            if i == 80:
                # Signal 1: breakout_base; t+1 (bar 81) will be limit-up locked
                c = 100.0
                rows.append({"stock_id": "1901", "date": d_str, "open": 99.0, "high": 100.5, "low": 98.8, "close": c, "volume": 2400})
                price = c
            elif i == 81:
                # Exact Taiwan +10% limit-up lock: open == high == low == close >= 100.0 * 1.095
                rows.append({"stock_id": "1901", "date": d_str, "open": 110.0, "high": 110.0, "low": 110.0, "close": 110.0, "volume": 1000})
                price = 110.0
            elif i == 83:
                # Signal 2 (only 3 bars after bar 80, strictly <= cooldown_days=10): normal t+1 open -> MUST enter
                c = 113.0
                rows.append({"stock_id": "1901", "date": d_str, "open": 111.5, "high": 113.2, "low": 111.0, "close": c, "volume": 2600})
                price = c
            elif i == 84:
                rows.append({"stock_id": "1901", "date": d_str, "open": 113.5, "high": 115.0, "low": 113.0, "close": 114.5, "volume": 1000})
                price = 114.5
            elif i == 86:
                # Signal 3 (only 3 bars after entered bar 83, <= cooldown_days=10): MUST be suppressed by cooldown
                c = 117.0
                rows.append({"stock_id": "1901", "date": d_str, "open": 115.5, "high": 117.2, "low": 115.0, "close": c, "volume": 2800})
                price = c
            else:
                price = price * 1.002 if i < 80 else price * 1.004
                rows.append(
                    {
                        "stock_id": "1901",
                        "date": d_str,
                        "open": round(price * 0.998, 4),
                        "high": round(price * 1.003, 4),
                        "low": round(price * 0.996, 4),
                        "close": round(price, 4),
                        "volume": 1000,
                    }
                )

        raw_df = pd.DataFrame(rows)
        features, _ = build_feats(raw_df)
        masks = get_masks(features)
        self.assertTrue(bool(masks["breakout_base"].iloc[80]), "Bar 80 must trigger breakout_base")
        self.assertTrue(bool(masks["breakout_base"].iloc[83]), "Bar 83 must trigger breakout_base")
        self.assertTrue(bool(masks["breakout_base"].iloc[86]), "Bar 86 must trigger breakout_base")

        trades, skipped = eval_recs(features, masks=masks)
        self.assertGreaterEqual(int(skipped.get("limit_locked", 0)), 1)
        bb_dates = {
            str(d)[:10]
            for d in trades.loc[trades["strategy_id"] == "breakout_base", "signal_date"].tolist()
        }
        self.assertNotIn(bdates[80], bb_dates, "Limit-up locked entry on bar 81 must skip bar 80 signal")
        self.assertIn(bdates[83], bb_dates, "Skipped limit-up signal must NOT consume 10-bar cooldown")
        self.assertNotIn(bdates[86], bb_dates, "Actually entered bar 83 signal MUST consume 10-bar cooldown")

        # Also verify skipped_counts.limit_locked in strategy_regression end-to-end
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "limit_up.db"
            initialize_three_layer_schema(db_path, include_adjusted=False)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('1901', '漲停鎖死', '電子業', '2015-01-01', 'twse', '2025-12-31')"
                )
                conn.executemany(
                    "INSERT INTO kline_technical (stock_id, date, open, high, low, close, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(r["stock_id"], r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"]) for r in rows],
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            rep = run_reg(db_path, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep, expected_strategies=("strategy_lab:breakout",))
            self.assertGreaterEqual(
                int(rep["strategies"]["strategy_lab:breakout"]["skipped_counts"]["limit_locked"]),
                1,
            )

    def test_f3_b02_limit_down_exit_lock_tracked_in_skipped_counts(self) -> None:
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            db_lock = _build_controlled_breakout_db(
                td, n_stocks=2, n_years=1, outcome_mode="limit_down_5d", filename="ld_lock.db"
            )
            db_ctrl = _build_controlled_breakout_db(
                td, n_stocks=2, n_years=1, outcome_mode="normal_5d_drop", filename="ld_ctrl.db"
            )

            rep_lock = run_reg(db_lock, strategies=["strategy_lab:breakout"])
            rep_ctrl = run_reg(db_ctrl, strategies=["strategy_lab:breakout"])

            assert_regression_report_schema(self, rep_lock, expected_strategies=("strategy_lab:breakout",))
            assert_regression_report_schema(self, rep_ctrl, expected_strategies=("strategy_lab:breakout",))
            assert_all_finite(self, rep_lock)

            self.assertGreaterEqual(
                int(rep_lock["strategies"]["strategy_lab:breakout"]["skipped_counts"]["exit_limit_down_locked"]),
                1,
                "Limit-down locked exit bar on t+5 must increment skipped_counts.exit_limit_down_locked",
            )
            self.assertEqual(
                int(rep_ctrl["strategies"]["strategy_lab:breakout"]["skipped_counts"]["exit_limit_down_locked"]),
                0,
                "Normal non-locked -4% drop must report exit_limit_down_locked == 0",
            )

    def test_f3_b03_discontinuity_35pct_and_14d_gap_quarantine_boundaries(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        build_feats = require_contract_attr(self, sl_mod, "build_kline_features")
        get_masks = require_contract_attr(self, sl_mod, "strategy_masks")
        eval_recs = require_contract_attr(self, sl_mod, "evaluate_strategy_records")
        max_ret = require_contract_attr(self, sl_mod, "RESEARCH_MAX_ABS_RAW_RETURN_PCT")
        max_gap = require_contract_attr(self, sl_mod, "RESEARCH_MAX_CONSECUTIVE_GAP_DAYS")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        self.assertEqual(float(max_ret), 35.0)
        self.assertEqual(int(max_gap), 14)

        bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2024-09-02", periods=140)]

        def _make_series(sid: str, dates_list: list[str], *, event_idx: int | None = None, event_mult: float | None = None, second_event: tuple[int, float] | None = None, signal_at: int | None = None) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            px = 100.0
            for i, d_str in enumerate(dates_list):
                if event_idx is not None and i == event_idx and event_mult is not None:
                    px = round(px * event_mult, 4)
                    out.append({"stock_id": sid, "date": d_str, "open": px, "high": px * 1.005, "low": px * 0.995, "close": px, "volume": 1000})
                elif second_event is not None and i == second_event[0]:
                    px = round(px * second_event[1], 4)
                    out.append({"stock_id": sid, "date": d_str, "open": px, "high": px * 1.005, "low": px * 0.995, "close": px, "volume": 1000})
                elif signal_at is not None and i == signal_at:
                    prev_hi = max(r["high"] for r in out[max(0, i - 60) : i])
                    px = round(max(px * 1.02, prev_hi * 1.02), 4)
                    out.append({"stock_id": sid, "date": d_str, "open": px * 0.995, "high": px * 1.003, "low": px * 0.992, "close": px, "volume": 2400})
                else:
                    if event_idx is not None and i == event_idx - 1:
                        px = 100.0  # pin exact pre-event price so +35.0% -> 135.0 exactly
                    else:
                        px = round(px * 1.002, 4)
                    out.append({"stock_id": sid, "date": d_str, "open": px * 0.998, "high": px * 1.003, "low": px * 0.996, "close": px, "volume": 1000})
            return out

        # 1911: exact +35.0% raw jump (100 -> 135.0 <= 35.0) -> continuous
        r_1911 = _make_series("1911", bdates, event_idx=90, event_mult=1.35)
        # 1912: +35.5% jump at bar 90 AND -36.0% drop at bar 115, plus breakout signal at bar 85 (5 bars before jump)
        r_1912 = _make_series("1912", bdates, event_idx=90, event_mult=1.355, second_event=(115, 0.64), signal_at=85)

        # 1913: exact 14 calendar-day gap (2025-01-10 Fri -> 2025-01-24 Fri) -> continuous
        dates_1913 = [d for d in bdates if not ("2025-01-10" < d < "2025-01-24")]
        gap_14_idx = dates_1913.index("2025-01-24")
        r_1913 = _make_series("1913", dates_1913)

        # 1914: exact 15 calendar-day gap (2025-01-09 Thu -> 2025-01-24 Fri) -> discontinuity!
        dates_1914 = [d for d in bdates if not ("2025-01-09" < d < "2025-01-24")]
        gap_15_idx = dates_1914.index("2025-01-24")
        r_1914 = _make_series("1914", dates_1914, signal_at=gap_15_idx - 5)

        raw_df = pd.DataFrame(r_1911 + r_1912 + r_1913 + r_1914)
        feats, _ = build_feats(raw_df)

        f11 = feats[feats["stock_id"] == "1911"].reset_index(drop=True)
        self.assertFalse(bool(f11.loc[90, "research_discontinuity"]), "Exact +35.0% jump must NOT trigger discontinuity")
        self.assertEqual(int(f11.loc[90, "research_segment_id"]), 0)

        f12 = feats[feats["stock_id"] == "1912"].reset_index(drop=True)
        self.assertTrue(bool(f12.loc[90, "research_discontinuity"]), "+35.5% jump MUST trigger discontinuity")
        self.assertEqual(int(f12.loc[90, "research_segment_id"]), 1)
        self.assertTrue(bool(f12.loc[115, "research_discontinuity"]), "-36.0% drop MUST trigger discontinuity")
        self.assertEqual(int(f12.loc[115, "research_segment_id"]), 2)

        f13 = feats[feats["stock_id"] == "1913"].reset_index(drop=True)
        self.assertEqual(float(f13.loc[gap_14_idx, "research_gap_calendar_days"]), 14.0)
        self.assertFalse(bool(f13.loc[gap_14_idx, "research_discontinuity"]), "Exact 14d calendar gap must NOT trigger discontinuity")
        self.assertEqual(int(f13.loc[gap_14_idx, "research_segment_id"]), 0)

        f14 = feats[feats["stock_id"] == "1914"].reset_index(drop=True)
        self.assertEqual(float(f14.loc[gap_15_idx, "research_gap_calendar_days"]), 15.0)
        self.assertTrue(bool(f14.loc[gap_15_idx, "research_discontinuity"]), "15d calendar gap MUST trigger discontinuity")
        self.assertEqual(int(f14.loc[gap_15_idx, "research_segment_id"]), 1)

        _, skipped = eval_recs(feats, masks=get_masks(feats))
        self.assertGreaterEqual(int(skipped.get("research_quality_quarantine", 0)), 1)

        # End-to-end verification in strategy_regression on DB containing 1912 & 1914
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "discontinuity.db"
            initialize_three_layer_schema(db_path, include_adjusted=False)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executemany(
                    "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES (?, ?, ?, '2015-01-01', 'twse', '2025-12-31')",
                    [("1912", "跳空測試", "電子業"), ("1914", "斷層測試", "電子業")],
                )
                conn.executemany(
                    "INSERT INTO kline_technical (stock_id, date, open, high, low, close, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(r["stock_id"], r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"]) for r in (r_1912 + r_1914)],
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path, leave_active_wal=False)

            rep = run_reg(db_path, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep, expected_strategies=("strategy_lab:breakout",))
            self.assertGreaterEqual(
                int(rep["strategies"]["strategy_lab:breakout"]["skipped_counts"]["discontinuity_quarantine"]),
                1,
            )

    def test_f3_b04_sample_size_29_vs_30_readiness_boundary(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        summarize = require_contract_attr(self, sl_mod, "summarize_trades")
        wf_family = require_contract_attr(self, sl_mod, "walk_forward_family")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        def _make_trade_df(n: int, *, year: int, strategy_id: str = "breakout_base") -> pd.DataFrame:
            start = date(year, 1, 5)
            rows = []
            for i in range(n):
                sig_d = start + timedelta(days=i * 3)
                ex_d = sig_d + timedelta(days=5)
                rows.append(
                    {
                        "strategy_id": strategy_id,
                        "family": "breakout",
                        "stock_id": f"{5001 + (i % 10):04d}",
                        "signal_date": pd.Timestamp(sig_d),
                        "entry_date": pd.Timestamp(sig_d + timedelta(days=1)),
                        "exit_date": pd.Timestamp(ex_d),
                        "return_pct": 1.5,
                        "holding_bars": 5,
                        "mfe_pct": 2.5,
                        "mae_pct": -0.5,
                        "exit_reason": "time_stop",
                        "regime": "bull|normal_vol",
                        "year": year,
                    }
                )
            return pd.DataFrame(rows)

        # Part A: Exact 29 vs 30 on summarize_trades and walk_forward_family
        sum_29 = summarize(_make_trade_df(29, year=2024))
        sum_30 = summarize(_make_trade_df(30, year=2024))
        self.assertEqual(int(sum_29["sample_count"]), 29)
        self.assertEqual(sum_29["status"], "insufficient")
        self.assertEqual(int(sum_30["sample_count"]), 30)
        self.assertEqual(sum_30["status"], "ready")

        wf_train29 = wf_family(
            pd.concat([_make_trade_df(29, year=2024), _make_trade_df(30, year=2025)], ignore_index=True),
            "breakout",
        )
        self.assertEqual(wf_train29["status"], "insufficient")
        fold_2025_t29 = next((f for f in wf_train29["selections"] if f["test_year"] == 2025), None)
        self.assertIsNotNone(fold_2025_t29)
        self.assertIsNone(fold_2025_t29["selected_strategy_id"])

        wf_test29 = wf_family(
            pd.concat([_make_trade_df(30, year=2024), _make_trade_df(29, year=2025)], ignore_index=True),
            "breakout",
        )
        self.assertEqual(wf_test29["status"], "insufficient")

        wf_30_30 = wf_family(
            pd.concat([_make_trade_df(30, year=2024), _make_trade_df(30, year=2025)], ignore_index=True),
            "breakout",
        )
        self.assertEqual(wf_30_30["status"], "ready")

        # Part B: Opaque-box regression DB with <=29 signals vs multi-year fixture (>=30 signals)
        with tempfile.TemporaryDirectory() as td:
            db_29 = _build_controlled_breakout_db(td, n_stocks=29, n_years=1, outcome_mode="win", filename="n29.db")
            rep_29 = run_reg(db_29, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep_29, expected_strategies=("strategy_lab:breakout",))
            s29 = rep_29["strategies"]["strategy_lab:breakout"]
            self.assertEqual(s29["status"], "insufficient")
            self.assertLessEqual(int(s29["horizons"]["5d"]["sample_count"]), 29)

            fx_30 = create_market_fixture_db(td)
            rep_30 = run_reg(fx_30.db_path, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep_30, expected_strategies=("strategy_lab:breakout",))
            s30 = rep_30["strategies"]["strategy_lab:breakout"]
            self.assertEqual(s30["status"], "ready")
            self.assertGreaterEqual(int(s30["horizons"]["5d"]["sample_count"]), 30)

    def test_f3_b05_all_winning_pf_null_vs_all_losing_pf_zero(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        summarize = require_contract_attr(self, sl_mod, "summarize_trades")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        def _uniform_df(ret: float) -> pd.DataFrame:
            start = date(2024, 1, 5)
            return pd.DataFrame(
                [
                    {
                        "strategy_id": "breakout_base",
                        "family": "breakout",
                        "stock_id": f"{6001 + (i % 10):04d}",
                        "signal_date": pd.Timestamp(start + timedelta(days=i * 3)),
                        "entry_date": pd.Timestamp(start + timedelta(days=i * 3 + 1)),
                        "exit_date": pd.Timestamp(start + timedelta(days=i * 3 + 6)),
                        "return_pct": ret,
                        "holding_bars": 5,
                        "mfe_pct": max(ret, 0.0),
                        "mae_pct": min(ret, 0.0),
                        "exit_reason": "time_stop",
                        "regime": "bull|normal_vol",
                        "year": 2024,
                    }
                    for i in range(30)
                ]
            )

        # Part A: Exact strategy_lab.summarize_trades
        win_sum = summarize(_uniform_df(3.5))
        self.assertAlmostEqual(float(win_sum["win_rate_pct"]), 100.0, places=4)
        self.assertIsNone(win_sum["profit_factor"], "All-winning trades must report profit_factor=None (JSON null)")
        self.assertIsNone(win_sum["payoff_ratio"])
        json.dumps(win_sum, allow_nan=False)

        lose_sum = summarize(_uniform_df(-3.5))
        self.assertAlmostEqual(float(lose_sum["win_rate_pct"]), 0.0, places=4)
        self.assertIsNotNone(lose_sum["profit_factor"], "All-losing trades must report profit_factor=0.0, NOT None")
        self.assertEqual(float(lose_sum["profit_factor"]), 0.0)
        self.assertIsNone(lose_sum["payoff_ratio"])
        json.dumps(lose_sum, allow_nan=False)

        # Part B: Opaque-box strategy_regression DBs (all-win vs all-lose, n >= 30)
        with tempfile.TemporaryDirectory() as td:
            db_win = _build_controlled_breakout_db(td, n_stocks=32, n_years=2, outcome_mode="win", filename="all_win.db")
            db_lose = _build_controlled_breakout_db(td, n_stocks=32, n_years=2, outcome_mode="lose", filename="all_lose.db")

            rep_win = run_reg(db_win, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep_win, expected_strategies=("strategy_lab:breakout",))
            h5_win = rep_win["strategies"]["strategy_lab:breakout"]["horizons"]["5d"]
            self.assertGreaterEqual(int(h5_win["sample_count"]), 30)
            self.assertAlmostEqual(float(h5_win["win_rate_pct"]), 100.0, places=4)
            self.assertIsNone(h5_win["profit_factor"])
            json.dumps(rep_win, allow_nan=False)

            rep_lose = run_reg(db_lose, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep_lose, expected_strategies=("strategy_lab:breakout",))
            h5_lose = rep_lose["strategies"]["strategy_lab:breakout"]["horizons"]["5d"]
            self.assertGreaterEqual(int(h5_lose["sample_count"]), 30)
            self.assertAlmostEqual(float(h5_lose["win_rate_pct"]), 0.0, places=4)
            self.assertIsNotNone(h5_lose["profit_factor"])
            self.assertEqual(float(h5_lose["profit_factor"]), 0.0)
            json.dumps(rep_lose, allow_nan=False)

    def test_f3_b06_exit_day_simpsons_paradox_petersen_tstat_and_sleeve_mdd(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")
        summarize = require_contract_attr(self, sl_mod, "summarize_trades")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        # Part A: Exact mathematical Simpson's Paradox checked against closed-form oracles
        calm_dates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2025-01-02", periods=20)]
        crash_date = "2025-03-10"
        returns: list[float] = []
        exit_dates: list[str] = []
        rows: list[dict[str, Any]] = []
        for i in range(30):
            ex = calm_dates[i % 20]
            ex_dt = date.fromisoformat(ex)
            returns.append(1.0)
            exit_dates.append(ex)
            rows.append(
                {
                    "strategy_id": "breakout_base",
                    "family": "breakout",
                    "stock_id": f"{7001 + i:04d}",
                    "signal_date": pd.Timestamp(ex_dt - timedelta(days=14)),
                    "entry_date": pd.Timestamp(ex_dt - timedelta(days=13)),
                    "exit_date": pd.Timestamp(ex_dt),
                    "return_pct": 1.0,
                    "holding_bars": 10,
                    "mfe_pct": 2.0,
                    "mae_pct": -0.5,
                    "exit_reason": "time_stop",
                    "regime": "bull|normal_vol",
                    "year": 2025,
                }
            )
        crash_dt = date.fromisoformat(crash_date)
        for i in range(30):
            returns.append(-5.0)
            exit_dates.append(crash_date)
            rows.append(
                {
                    "strategy_id": "breakout_base",
                    "family": "breakout",
                    "stock_id": f"{7101 + i:04d}",
                    "signal_date": pd.Timestamp(crash_dt - timedelta(days=14)),
                    "entry_date": pd.Timestamp(crash_dt - timedelta(days=13)),
                    "exit_date": pd.Timestamp(crash_dt),
                    "return_pct": -5.0,
                    "holding_bars": 10,
                    "mfe_pct": 0.5,
                    "mae_pct": -5.5,
                    "exit_reason": "stop_loss",
                    "regime": "bear|high_vol",
                    "year": 2025,
                }
            )

        res = summarize(pd.DataFrame(rows))
        expected_t = petersen_daily_t_stat_oracle(returns, exit_dates)
        expected_mdd = sleeve_max_drawdown_oracle(returns, exit_dates, 10.0)
        self.assertIsNotNone(expected_t)
        self.assertIsNotNone(expected_mdd)
        self.assertAlmostEqual(float(res["avg_return_pct"]), -2.0, places=4)
        self.assertEqual(int(res["exit_day_count"]), 21)
        self.assertLess(float(res["daily_t_stat"]), 0.0, "Petersen t-stat must NOT flip sign under Simpson's Paradox")
        self.assertAlmostEqual(float(res["daily_t_stat"]), float(expected_t), delta=1e-3)
        self.assertAlmostEqual(float(res["sleeve_max_drawdown_pct"]), float(expected_mdd), delta=1e-3)
        self.assertTrue(-100.0 <= float(res["sleeve_max_drawdown_pct"]) < 0.0)

        # Part B: Opaque-box strategy_regression DB with 20 calm +3% exits vs 30 synchronized -9.9% crash exits
        with tempfile.TemporaryDirectory() as td:
            db_path = _build_simpson_crash_db(td)
            rep = run_reg(db_path, strategies=["strategy_lab:breakout"])
            assert_regression_report_schema(self, rep, expected_strategies=("strategy_lab:breakout",))
            h5 = rep["strategies"]["strategy_lab:breakout"]["horizons"]["5d"]
            self.assertLess(float(h5["avg_net_return_pct"]), 0.0)
            self.assertGreaterEqual(int(h5["exit_day_count"]), 2)
            self.assertIsNotNone(h5["daily_t_stat"])
            self.assertLess(
                float(h5["daily_t_stat"]),
                0.0,
                f"Simpson's Paradox regression DB must produce negative Petersen daily_t_stat; got {h5['daily_t_stat']}",
            )
            self.assertIsNotNone(h5["sleeve_max_drawdown_pct"])
            self.assertTrue(-100.0 <= float(h5["sleeve_max_drawdown_pct"]) < 0.0)


if __name__ == "__main__":
    unittest.main()
