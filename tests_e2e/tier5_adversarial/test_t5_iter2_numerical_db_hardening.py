"""Tier 5 Iteration 2 Adversarial E2E Tests: Numerical Safety, Adjusted Discontinuity & SQLite Type Affinity.

Covers GAP-C2-A01 through GAP-C2-A08 exclusively via public interfaces and synthetic SQLite databases.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import math
import sqlite3
import tempfile
import unittest
import warnings

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.backtest import backtest_strong_buy
from backend.services.branch_classifier import (
    classify_branch_from_history,
    get_branch_recent_trades,
    key_branch_stocks,
    list_branches_with_volume,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import (
    etf_recommendations,
    etf_top_holdings_ranking,
    stock_flow_ranking,
)
from backend.services.key_branch_analyzer import analyze_stock_key_branches
from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.screening_bulk import (
    bulk_branch_factors,
    bulk_branch_nets,
    bulk_foreign_trust_series,
    bulk_institutional_nets,
    bulk_trust_metrics,
)
from backend.services.screening_engine import (
    generate_signal,
    screening_high_risk,
    screening_rising_storm,
    screening_triple_confirmation,
)
from backend.services.strategy_lab import build_kline_features, evaluate_strategy_records
from backend.services.strategy_optimizer import run_walk_forward_calibration
from backend.services.strategy_regression import (
    compute_cross_sectional_metrics,
    compute_horizon_metrics,
    compute_market_view_history,
    run_full_strategy_regression,
)
from backend.services.valuation_engine import estimate_eps, evaluate_valuation_pit
from backend.services.valuation_inputs import approved_consensus_map
from tests_e2e.helpers.contracts import assert_all_finite
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _assert_strict_json(tc: unittest.TestCase, payload: object, label: str = "payload") -> None:
    assert_all_finite(tc, payload, path=label)
    dumped = json.dumps(payload, allow_nan=False, ensure_ascii=False)
    tc.assertIsInstance(dumped, str)


class TestTier5Iter2NumericalDbHardening(unittest.TestCase):
    def test_t5_gap_c2_a01_adjusted_eval_discontinuity_quarantines_mv_and_lab(self) -> None:
        """GAP-C2-A01: Adjusted-mode discontinuity on signal bar must quarantine market_view and strategy_lab."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a01_adj_disc.db")
            days = _trading_days(date(2024, 1, 2), 115)
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS kline_adjusted_research (
                        stock_id TEXT NOT NULL,
                        date TEXT NOT NULL,
                        adj_close REAL NOT NULL,
                        dividend REAL DEFAULT 0,
                        split_ratio REAL DEFAULT 1,
                        PRIMARY KEY (stock_id, date)
                    )
                    """
                )
                k_rows = []
                adj_rows = []
                px = 100.0
                for idx, d in enumerate(days):
                    di = d.isoformat()
                    # Smooth raw uptrend so raw_discontinuity is False everywhere
                    o = px * 1.001
                    c = px * 1.004
                    h = c * 1.003
                    lo = o * 0.997
                    vol = 5000 if idx < 85 else (15000 if idx == 90 else 4000)
                    k_rows.append((di, "2330", round(o, 4), round(h, 4), round(lo, 4), round(c, 4), vol, round(c * 0.98, 4), 0.3, 60.0, 55.0))
                    # Inject >25% jump on bar 90 in adjusted series ONLY (forcing eval_discontinuity[90]=True)
                    adj_c = c if idx < 90 else c * 1.60
                    adj_rows.append(("2330", di, round(adj_c, 4), 0.0, 1.0))
                    px = c
                conn.executemany(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) VALUES (?,?,?,?,?)",
                    adj_rows,
                )
                conn.commit()

            rep_raw = run_full_strategy_regression(
                db_path,
                strategies=["strategy_lab:market_view", "strategy_lab:breakout"],
                include_adjusted=False,
                min_stock_count=1,
            )
            rep_adj = run_full_strategy_regression(
                db_path,
                strategies=["strategy_lab:market_view", "strategy_lab:breakout"],
                include_adjusted=True,
                min_stock_count=1,
            )
            _assert_strict_json(self, rep_raw, "gap_a01_raw_report")
            _assert_strict_json(self, rep_adj, "gap_a01_adj_report")
            adj_cmp = rep_adj.get("adjusted_comparison") or {}
            self.assertTrue(adj_cmp.get("available"), f"adjusted_comparison unavailable: {adj_cmp}")

            raw_mv = rep_raw["strategies"]["strategy_lab:market_view"]
            adj_mv = rep_adj["strategies"]["strategy_lab:market_view"]
            self.assertGreater(
                adj_mv["skipped_counts"]["discontinuity_quarantine"],
                raw_mv["skipped_counts"]["discontinuity_quarantine"],
                "Adjusted-mode eval_discontinuity must quarantine bar 90 in strategy_lab:market_view",
            )
            raw_bk = rep_raw["strategies"]["strategy_lab:breakout"]
            adj_bk = rep_adj["strategies"]["strategy_lab:breakout"]
            self.assertGreater(
                adj_bk["skipped_counts"]["discontinuity_quarantine"],
                raw_bk["skipped_counts"]["discontinuity_quarantine"],
            )
            self.assertLess(
                adj_bk["data_window"]["signal_count"],
                raw_bk["data_window"]["signal_count"],
            )

    def test_t5_gap_c2_a02_triple_confirmation_survives_poisoned_kline_and_trust(self) -> None:
        """GAP-C2-A02: screening_triple_confirmation must not crash or leak NaN/Inf on text/Inf/NaN DB cells."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a02_triple.db")
            days = _trading_days(date(2025, 1, 2), 110)
            as_of_d = days[-1]
            with closing(sqlite3.connect(str(db_path))) as conn:
                sids = ["2330", "2331", "2332", "2333", "2334"]
                for sid in sids:
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"S{sid}"),
                    )
                    conn.execute(
                        "INSERT INTO monthly_revenue (stock_id, date, revenue_year, revenue_month, revenue, yoy_pct) VALUES (?, ?, 2025, 4, 100000, 25.0)",
                        (sid, days[-15].isoformat()),
                    )
                    conn.execute(
                        "INSERT INTO quarterly_eps (stock_id, date, eps_basic, eps_diluted, year, quarter) VALUES (?, ?, 3.5, 3.4, 2025, 1)",
                        (sid, days[-25].isoformat()),
                    )
                k_rows = []
                i_rows = []
                for sid in sids:
                    px = 100.0
                    for idx, d in enumerate(days):
                        di = d.isoformat()
                        if sid == "2331" and idx == len(days) - 1:
                            # Hostile Infinity & NaN cells on as_of bar
                            k_rows.append((di, sid, 100.0, float("inf"), 99.0, 105.0, float("inf"), float("nan"), float("inf"), 50.0, 50.0))
                            i_rows.append((di, sid, "Investment_Trust", float("inf"), 0.0))
                            continue
                        if sid == "2332" and idx == len(days) - 1:
                            k_rows.append((di, sid, "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", 50.0, 50.0))
                            continue
                        bump = 1.005 if idx >= len(days) - 5 else 1.0005
                        o = px
                        c = px * bump
                        h = c * 1.002
                        lo = o * 0.998
                        vol = 3000 if idx >= len(days) - 5 else 1200
                        k_rows.append((di, sid, round(o, 4), round(h, 4), round(lo, 4), round(c, 4), vol, round(c * 0.98, 4), 0.35, 65.0, 55.0))
                        if idx >= len(days) - 3:
                            i_rows.append((di, sid, "Investment_Trust", 500000, 0))
                        px = c
                conn.executemany(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                    i_rows,
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    res = screening_triple_confirmation(
                        db,
                        as_of=as_of_d,
                        min_volume=500,
                        min_industry_breadth=0.25,
                        group_map={sid: "AI_SERVER" for sid in ["2330", "2331", "2332", "2333", "2334"]},
                    )
            finally:
                eng.dispose()

            _assert_strict_json(self, res, "gap_a02_triple")
            hit_ids = {r["stock_id"] for r in res}
            self.assertIn("2330", hit_ids, "Clean control stock 2330 must still pass triple confirmation")
            self.assertNotIn("2331", hit_ids, "Poisoned stock 2331 must be excluded")
            self.assertNotIn("2332", hit_ids, "Text-corrupted stock 2332 must be excluded")

    def test_t5_gap_c2_a03_branch_classifier_and_key_branch_analyzer_hostile_db(self) -> None:
        """GAP-C2-A03: branch_classifier and key_branch_analyzer must survive text/Inf/NaN DB corruption."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a03_branch.db")
            days = _trading_days(date(2025, 3, 3), 30)
            as_of_d = days[-1]
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"S{sid}"),
                    )
                k_rows = []
                chip_rows = []
                inst_rows = []
                for idx, d in enumerate(days):
                    di = d.isoformat()
                    px = 100.0 + idx * 0.5
                    # Clean stock 2330 with one extra poisoned broker row
                    k_rows.append((di, "2330", px, px * 1.03, px * 0.99, px * 1.025, 5000 if idx < len(days) - 1 else 15000, px * 0.98, 0.3, 60.0, 50.0))
                    chip_rows.append((di, "2330", "B001", "GoodBroker", px, 200, 10))
                    if idx == len(days) - 1:
                        chip_rows.append((di, "2330", "B_INF", "InfBroker", px, float("inf"), 0))
                        chip_rows.append((di, "2330", "B_TXT", "TxtBroker", px, "N/A", "NaN"))
                    inst_rows.append((di, "2330", "Foreign_Investor", 3000000, 0))
                    if idx == len(days) - 1:
                        inst_rows.append((di, "2330", "Investment_Trust", float("inf"), 0))

                    # Stock 2317 with poisoned kline on last day
                    if idx == len(days) - 1:
                        k_rows.append((di, "2317", float("inf"), float("inf"), 90.0, float("inf"), float("inf"), 95.0, 0.1, 50.0, 50.0))
                    else:
                        k_rows.append((di, "2317", px, px * 1.01, px * 0.99, px, 2000, px * 0.99, 0.1, 50.0, 50.0))
                conn.executemany(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,?,?,?,?,?,?)",
                    chip_rows,
                )
                conn.executemany(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                    inst_rows,
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,?,?,?,?,?)",
                    (days[-8].isoformat(), "2330", "17", "N/A", 100.0, 10000),
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,?,?,?,?,?)",
                    (days[-1].isoformat(), "2330", "17", float("inf"), 100.0, 10000),
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    with warnings.catch_warnings(record=True) as w_rec:
                        warnings.simplefilter("always", RuntimeWarning)
                        n_good = classify_branch_from_history(db, "B001", as_of=as_of_d, persist=False, use_nature_cache=False)
                        n_inf = classify_branch_from_history(db, "B_INF", as_of=as_of_d, persist=False, use_nature_cache=False)
                        n_txt = classify_branch_from_history(db, "B_TXT", as_of=as_of_d, persist=False, use_nature_cache=False)
                        recent = get_branch_recent_trades(db, "B_INF", as_of_d)
                        listed = list_branches_with_volume(db, as_of_d, min_volume=1)
                        ndp = next_day_pressure_stocks(db, as_of_d, min_net_buy=1, min_rise_pct=1.0, min_volume_ratio=1.1)
                        swg = swing_main_stocks(db, as_of_d, lookback=10, min_net=100)
                        kbs = key_branch_stocks(db, as_of_d, min_total_net=10, use_nature_cache=False)
                        kba = analyze_stock_key_branches(db, "2330", as_of=as_of_d, use_nature_cache=False)
                        kba_poison = analyze_stock_key_branches(db, "2317", as_of=as_of_d, use_nature_cache=False)
            finally:
                eng.dispose()

            self.assertEqual(len(w_rec), 0, f"Unexpected RuntimeWarnings: {[str(w.message) for w in w_rec]}")
            self.assertIsNotNone(n_good)
            self.assertIsNone(n_inf)
            self.assertIsNone(n_txt)
            for label, obj in [
                ("recent", recent),
                ("listed", listed),
                ("ndp", ndp),
                ("swg", swg),
                ("kbs", kbs),
                ("kba", kba),
                ("kba_poison", kba_poison),
            ]:
                _assert_strict_json(self, obj, label)

    def test_t5_gap_c2_a04_screening_bulk_and_generate_signal_hostile_db(self) -> None:
        """GAP-C2-A04: bulk loaders, screeners, and generate_signal must never leak Inf/NaN or crash."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a04_bulk.db")
            days = _trading_days(date(2025, 4, 1), 15)
            as_of_d = days[-1]
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"S{sid}"),
                    )
                for idx, d in enumerate(days):
                    di = d.isoformat()
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (di, "2330", 100.0, 105.0, 99.0, 104.0, 2000, 98.0, 0.2, 65.0 if idx == len(days) - 1 else 45.0, 50.0),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                        (di, "2330", "Foreign_Investor", float("inf") if idx == len(days) - 1 else 500000, 0),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                        (di, "2330", "Investment_Trust", 1e308 if idx == len(days) - 1 else 300000, 0),
                    )
                    # Extreme 1e308 vs 1e-300 in daily_chip -> top10_balance_ratio would overflow without guard
                    conn.execute(
                        "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,?,?,?,?,?,?)",
                        (di, "2330", "B1", "BigBuy", 104.0, 1e308 if idx == len(days) - 1 else 300.0, 0.0),
                    )
                    conn.execute(
                        "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,?,?,?,?,?,?)",
                        (di, "2330", "B2", "TinySell", 104.0, 0.0, 1e-300 if idx == len(days) - 1 else 10.0),
                    )
                    # Stock 2317 has text 'N/A' close on as_of
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (di, "2317", 50.0, 51.0, 49.0, "N/A" if idx == len(days) - 1 else 50.0, 1500, 50.0, 0.0, float("inf"), 50.0),
                    )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    inst_nets = bulk_institutional_nets(db, as_of_d, (1, 5, 10))
                    br_nets = bulk_branch_nets(db, as_of_d, (1, 5, 10))
                    br_fac = bulk_branch_factors(db, as_of_d)
                    tr_met = bulk_trust_metrics(db, as_of_d)
                    fdf, tdf = bulk_foreign_trust_series(db, as_of_d)
                    rs = screening_rising_storm(db, as_of_d, min_volume=500)
                    hr = screening_high_risk(db, as_of_d, min_volume=500)
                    sig_2330 = generate_signal(db, "2330", as_of_d)
                    sig_2317 = generate_signal(db, "2317", as_of_d)
            finally:
                eng.dispose()

            for label, obj in [
                ("inst_nets", inst_nets),
                ("br_nets", br_nets),
                ("br_fac", br_fac),
                ("tr_met", tr_met),
                ("rs", rs),
                ("hr", hr),
                ("sig_2330", sig_2330),
                ("sig_2317", sig_2317),
            ]:
                _assert_strict_json(self, obj, label)
            self.assertIsNone(br_fac["2330"]["top10_balance_ratio"])
            self.assertEqual(sig_2317["signal_type"], "neutral")
            self.assertIsNone(sig_2317["close"])
            if not fdf.empty:
                self.assertTrue(np.all(np.isfinite(fdf["net"].to_numpy(dtype=np.float64))))
            if not tdf.empty:
                self.assertTrue(np.all(np.isfinite(tdf["net"].to_numpy(dtype=np.float64))))

    def test_t5_gap_c2_a05_entry_signal_excludes_placeholder_and_poisoned_cells(self) -> None:
        """GAP-C2-A05: build_entry_signals must exclude close-only OHLC=NULL/0 placeholders and text/Inf rows."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a05_entry.db")
            days = _trading_days(date(2025, 5, 1), 25)
            valid_last = days[-2]
            placeholder_day = days[-1]
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2331"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"S{sid}"),
                    )
                for d in days[:-1]:
                    di = d.isoformat()
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (di, "2330", 100.0, 102.0, 99.0, 101.0, 2000, 100.0, 0.2, 55.0, 50.0),
                    )
                # Close-only placeholder bar on newer date (open=NULL, high=0, low=0)
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (placeholder_day.isoformat(), "2330", None, 0.0, 0.0, 150.0, 5000, 100.0, 0.2, 55.0, 50.0),
                )
                # Poisoned stock 2331: valid history + poisoned ma20/slope on valid_last + text/Inf bar on placeholder_day
                for d in days[:-2]:
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2331", 50.0, 52.0, 49.0, 51.0, 1500, 50.0, 0.1, 50.0, 50.0),
                    )
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (valid_last.isoformat(), "2331", 50.0, 52.0, 49.0, 51.0, 1500, float("inf"), float("nan"), 50.0, 50.0),
                )
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (placeholder_day.isoformat(), "2331", "N/A", "N/A", "N/A", "N/A", "Infinity", "NaN", "Infinity", 50.0, 50.0),
                )
                conn.execute(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                    (valid_last.isoformat(), "2331", "Foreign_Investor", float("inf"), 0),
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    payload = build_entry_signals(db, as_of=placeholder_day, use_nature_cache=False)
            finally:
                eng.dispose()

            _assert_strict_json(self, payload, "gap_a05_entry")
            by_sid = {it["stock_id"]: it for it in payload["items"]}
            self.assertIn("2330", by_sid)
            self.assertEqual(
                by_sid["2330"]["as_of"],
                valid_last.isoformat(),
                "Close-only placeholder bar must not become effective as_of in build_entry_signals",
            )
            self.assertEqual(by_sid["2330"]["close"], 101.0)
            self.assertIn("2331", by_sid)
            # Poisoned ma20=inf on valid_last must be discarded (falling back to finite close rolling mean 51.0)
            self.assertTrue(math.isfinite(by_sid["2331"]["ma20"]))
            self.assertEqual(by_sid["2331"]["ma20"], 51.0)
            self.assertEqual(by_sid["2331"]["as_of"], valid_last.isoformat())

    def test_t5_gap_c2_a06_backtesters_and_strategy_lab_reject_corrupt_and_sub_5e9_prices(self) -> None:
        """GAP-C2-A06: pattern_backtester, backtest, and strategy_lab must not crash or leak NaN on corrupt/sub-5e-9 bars."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a06_bt.db")
            days = _trading_days(date(2025, 6, 2), 25)
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pattern_rank_history (
                        as_of TEXT, timeframe TEXT, direction TEXT, pattern_id TEXT,
                        rank_no INTEGER, stock_id TEXT, name TEXT, score REAL,
                        confidence REAL, close_price REAL
                    )
                    """
                )
                for idx, d in enumerate(days):
                    di = d.isoformat()
                    if idx == 12:
                        # Sub-5e-9 open that rounds to 0.0 at 8 decimals
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (di, "2330", 1e-10, 1e-10, 1e-10, 1e-10, 2000, 100.0, 0.2, 60.0, 50.0),
                        )
                    elif idx == 17:
                        # Text 'NaN' exit close
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (di, "2330", 100.0, 102.0, 99.0, "NaN", 2000, 100.0, 0.2, 60.0, 50.0),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (di, "2330", 100.0, 102.0, 99.0, 101.0, 2000, 99.0, 0.2, 65.0 if idx == 11 else 45.0, 50.0),
                        )
                    conn.execute(
                        "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                        (di, "2330", "Foreign_Investor", 500000, 0),
                    )
                conn.execute(
                    """
                    INSERT INTO pattern_rank_history
                    (as_of, timeframe, direction, pattern_id, rank_no, stock_id, name, score, confidence, close_price, computed_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (days[11].isoformat(), "D", "bullish", "cup", 1, "2330", "TSMC", 0.9, 0.9, 101.0, "2025-06-30T00:00:00"),
                )
                conn.execute(
                    """
                    INSERT INTO pattern_rank_history
                    (as_of, timeframe, direction, pattern_id, rank_no, stock_id, name, score, confidence, close_price, computed_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (days[12].isoformat(), "D", "bullish", "cup", 1, "2330", "TSMC", 0.9, 0.9, 1e-10, "2025-06-30T00:00:00"),
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    pb_res = run_pattern_rank_backtest(db, hold_days=5, apply_costs=True, persist=False)
                    bt_legacy = backtest_strong_buy(
                        db, days[10], days[13], hold_days=5, execution_mode="legacy_close"
                    )
                    bt_next = backtest_strong_buy(
                        db, days[10], days[13], hold_days=5, execution_mode="next_open"
                    )
            finally:
                eng.dispose()

            _assert_strict_json(self, pb_res, "gap_a06_pb")
            _assert_strict_json(self, bt_legacy, "gap_a06_bt_legacy")
            _assert_strict_json(self, bt_next, "gap_a06_bt_next")

        # Direct strategy_lab.evaluate_strategy_records check with sub-5e-9 entry_open
        sl_days = _trading_days(date(2024, 1, 2), 140)
        rows = []
        px = 100.0
        for idx, d in enumerate(sl_days):
            if idx == 101:
                # Signal on 100 -> entry on 101 with sub-5e-9 open
                rows.append({"stock_id": "2330", "date": d.isoformat(), "open": 1e-10, "high": 105.0, "low": 1e-10, "close": 104.0, "volume": 5000.0})
            else:
                o = px
                c = px * (1.03 if idx == 100 else 1.002)
                rows.append({"stock_id": "2330", "date": d.isoformat(), "open": o, "high": c * 1.005, "low": o * 0.995, "close": c, "volume": 12000.0 if idx == 100 else 2000.0})
                px = c
        raw_df = pd.DataFrame(rows)
        features, _ = build_kline_features(raw_df)
        trades_df, skipped = evaluate_strategy_records(features)
        self.assertIsInstance(skipped, dict)
        self.assertGreaterEqual(skipped["invalid_entry"], 1)
        if not trades_df.empty:
            self.assertTrue(np.all(np.isfinite(trades_df["return_pct"].to_numpy(dtype=np.float64))))

    def test_t5_gap_c2_a07_valuation_and_etf_hardening_and_tie_determinism(self) -> None:
        """GAP-C2-A07: valuation_engine/valuation_inputs/etf_holdings_loader reject text/Inf/placeholders & preserve tie order."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a07_val_etf.db")
            days = _trading_days(date(2025, 1, 2), 30)
            valid_last = days[-2]
            placeholder_day = days[-1]
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS forward_eps_estimate (
                        estimate_id TEXT PRIMARY KEY, stock_id TEXT, target_year INTEGER,
                        eps REAL, institution TEXT, source_url TEXT, source_title TEXT,
                        published_at TEXT, notes TEXT, review_status TEXT
                    )
                    """
                )
                for sid in ("2330", "2317", "2454"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"S{sid}"),
                    )
                    for d in days[:-1]:
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                            (d.isoformat(), sid, 100.0, 105.0, 99.0, 100.0, 2000),
                        )
                # Close-only placeholder bar on newer date for 2330
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    (placeholder_day.isoformat(), "2330", 0.0, None, None, 999.0, 5000),
                )
                # Text 'N/A' close for 2454 on newer date
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    (placeholder_day.isoformat(), "2454", 100.0, 105.0, 99.0, "N/A", 5000),
                )
                # Hostile forward_eps_estimate rows ('N/A' and 'Infinity')
                conn.execute(
                    """
                    INSERT INTO forward_eps_estimate
                    (estimate_id, stock_id, target_year, eps, institution, source_url, source_title, published_at, discovered_at, review_status, notes, updated_at)
                    VALUES ('e1','2330',2026,'N/A','InstA','u','t',?,?, 'approved','n',?)
                    """,
                    (valid_last.isoformat(), valid_last.isoformat(), valid_last.isoformat()),
                )
                conn.execute(
                    """
                    INSERT INTO forward_eps_estimate
                    (estimate_id, stock_id, target_year, eps, institution, source_url, source_title, published_at, discovered_at, review_status, notes, updated_at)
                    VALUES ('e2','2330',2026,'Infinity','InstB','u','t',?,?, 'approved','n',?)
                    """,
                    (valid_last.isoformat(), valid_last.isoformat(), valid_last.isoformat()),
                )
                conn.execute(
                    """
                    INSERT INTO forward_eps_estimate
                    (estimate_id, stock_id, target_year, eps, institution, source_url, source_title, published_at, discovered_at, review_status, notes, updated_at)
                    VALUES ('e3','2330',2026,12.5,'InstC','u','t',?,?, 'approved','n',?)
                    """,
                    (valid_last.isoformat(), valid_last.isoformat(), valid_last.isoformat()),
                )
                # Huge quarterly EPS for overflow check
                conn.execute(
                    "INSERT INTO quarterly_eps (stock_id, date, eps_basic, year, quarter) VALUES ('2317', '2024-09-30', 1e308, 2024, 3)"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps (stock_id, date, eps_basic, year, quarter) VALUES ('2317', '2024-12-31', 1e308, 2024, 4)"
                )
                # ETF tables: 1e308 weights + tied holdings for determinism
                conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active) VALUES ('00980A', 'ActiveA', 'IssuerA', 1)")
                conn.execute(
                    "INSERT INTO etf_holdings (etf_id, date, stock_id, stock_name, shares, weight_pct) VALUES ('00980A', ?, '2317', 'S2317', 1000, 1e308)",
                    (days[-3].isoformat(),),
                )
                conn.execute(
                    "INSERT INTO etf_holdings (etf_id, date, stock_id, stock_name, shares, weight_pct) VALUES ('00980A', ?, '2330', 'S2330', 1000, 1e308)",
                    (days[-3].isoformat(),),
                )
                # Reverse insertion order on latest date with exact tied flow & weights
                conn.execute(
                    "INSERT INTO etf_holdings (etf_id, date, stock_id, stock_name, shares, weight_pct) VALUES ('00980A', ?, '2330', 'S2330', 2000, 1e308)",
                    (valid_last.isoformat(),),
                )
                conn.execute(
                    "INSERT INTO etf_holdings (etf_id, date, stock_id, stock_name, shares, weight_pct) VALUES ('00980A', ?, '2317', 'S2317', 2000, 1e308)",
                    (valid_last.isoformat(),),
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    cons = approved_consensus_map(db, placeholder_day)
                    est_2317 = estimate_eps(db, "2317", placeholder_day, pit_strict=True)
                    val_pit = evaluate_valuation_pit(db, placeholder_day)
                    recs = etf_recommendations(
                        db,
                        as_of=valid_last,
                        strategy_decisions={
                            "2330": {"market_view": {"stance": "bullish", "score": 40.0, "quality_status": "usable"}},
                            "2317": {"market_view": {"stance": "bullish", "score": 40.0, "quality_status": "usable"}},
                        },
                    )
                    flows = stock_flow_ranking(db, days=1, only_active=True, as_of=valid_last)
                    top_h = etf_top_holdings_ranking(db, only_active=True, as_of=valid_last)
            finally:
                eng.dispose()

            for label, obj in [
                ("cons", cons),
                ("est_2317", est_2317),
                ("val_pit", val_pit),
                ("recs", recs),
                ("flows", flows),
                ("top_h", top_h),
            ]:
                _assert_strict_json(self, obj, label)
            # Placeholder bar on 2330 (close=999, open=0) must be excluded -> close remains 100.0
            self.assertEqual(val_pit["2330"]["current_close"], 100.0)
            self.assertEqual(cons["2330"]["source_count"], 1)
            self.assertEqual(cons["2330"]["median_eps"], 12.5)
            # Deterministic ascending stock_id tie-breakers
            self.assertEqual([b["stock_id"] for b in flows["buys"]], ["2317", "2330"])
            self.assertEqual([it["stock_id"] for it in top_h["items"]], ["2317", "2330"])

    def test_t5_gap_c2_a08_as_of_typeof_guard_and_scale_invariant_zero_warning_stats(self) -> None:
        """GAP-C2-A08: auto as_of/stock_count ignore text/Inf rows; extreme-scale metrics emit zero RuntimeWarnings."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="gap_a08_asof.db")
            days = _trading_days(date(2025, 1, 2), 40)
            real_as_of = days[-1].isoformat()
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')"
                )
                conn.execute(
                    "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('9999', 'Poison', 'Semi', 'twse')"
                )
                for d in days:
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", 100.0, 102.0, 99.0, 101.0, 2000),
                    )
                # Hostile future rows with TEXT 'N/A' and REAL +Inf
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    ("2099-01-01", "9999", "N/A", "N/A", "N/A", "N/A", "N/A"),
                )
                conn.execute(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    ("2099-01-02", "9999", float("inf"), float("inf"), float("inf"), float("inf"), float("inf")),
                )
                conn.commit()

            rep = run_full_strategy_regression(
                db_path,
                strategies=["strategy_lab:market_view"],
                min_stock_count=1,
            )
            self.assertEqual(rep["as_of"], real_as_of)
            # Only 2330 is valid; requesting min_stock_count=2 must reject 9999
            with self.assertRaises(RuntimeError):
                run_full_strategy_regression(
                    db_path,
                    strategies=["strategy_lab:market_view"],
                    min_stock_count=2,
                )

            opt_rep = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
            )
            self.assertEqual(opt_rep["as_of"], real_as_of)

        # Extreme-scale metrics + cross-sectional IC + market_view must emit ZERO RuntimeWarnings
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            hm = compute_horizon_metrics(
                [1e200, 2e200, 3e200, 4e200],
                [1e200, 2e200, 3e200, 4e200],
                ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"],
                ["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-06"],
                strategy_direction="long",
                horizon_days=1.0,
            )
            cs_df = pd.DataFrame(
                {
                    "signal_date": ["2025-01-02"] * 5,
                    "score": [-1.5e308, 1e308, 1e308, 1e308, 1e308],
                    "raw_return_1d_pct": [1.0, 2.0, 3.0, 4.0, 5.0],
                }
            )
            cs = compute_cross_sectional_metrics(cs_df, horizons=[1])
            mv_df = pd.DataFrame(
                {
                    "stock_id": ["2330"] * 6,
                    "date": pd.to_datetime(_trading_days(date(2025, 1, 2), 6)),
                    "open": [1e301] * 6,
                    "close": [1e301] * 6,
                    "volume": [1000.0] * 6,
                    "ma20": [1e301] * 6,
                    "ma60": [1e301] * 6,
                    "ma20_slope_pct": [0.1] * 6,
                    "ret20_pct": [1.0] * 6,
                    "day_return_pct": [0.1] * 6,
                }
            )
            mv_out = compute_market_view_history(mv_df)

        self.assertEqual(len(w_rec), 0, f"Unexpected RuntimeWarnings: {[str(w.message) for w in w_rec]}")
        _assert_strict_json(self, hm, "gap_a08_hm")
        _assert_strict_json(self, cs, "gap_a08_cs")
        self.assertIsNotNone(hm["daily_t_stat"])
        self.assertAlmostEqual(hm["daily_t_stat"], math.sqrt(15.0), places=2)
        self.assertIsNotNone(hm["annualized_sharpe"])
        self.assertGreater(hm["annualized_sharpe"], 25.0)
        self.assertIsNotNone(cs["pearson_ic"])
        self.assertTrue(np.all(np.isfinite(mv_out["score"])))


if __name__ == "__main__":
    unittest.main()
