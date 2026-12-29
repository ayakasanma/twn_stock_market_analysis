"""Tier 5 Adversarial E2E Tests: Regression Engine, Adjusted-Mode Parity, IC Scaling & Strategy Lab PIT.

Covers GAP-C1-01, GAP-C1-02, GAP-C1-03, GAP-C1-08, GAP-C1-10 exclusively via public interfaces.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import sqlite3
import tempfile
import unittest
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import etf_recommendations
from backend.services.screening_engine import screening_triple_confirmation
from backend.services.strategy_lab import build_kline_features, build_strategy_lab_payload
from backend.services.strategy_optimizer import run_walk_forward_calibration
from backend.services.strategy_regression import (
    compute_cross_sectional_metrics,
    run_full_strategy_regression,
)
from backend.services.valuation_engine import evaluate_valuation_pit
from tests_e2e.helpers.contracts import (
    assert_all_finite,
    assert_sqlite_unchanged,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class TestTier5RegressionAndPitAdversarial(unittest.TestCase):
    def test_t5_c1_01_adjusted_research_inf_dividend_and_ohlc_overflow_underflow_fallback(self) -> None:
        """GAP-C1-01: Non-finite dividend and adj factor/OHLC overflow or underflow must fall back cleanly to raw."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c1_01_adj_overflow.db")
            days = _trading_days(date(2025, 1, 2), 45)
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2317", "2454", "2881"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"Stock{sid}"),
                    )
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    # 2330: dividend='Infinity' and adj_close/raw_close overflows to +inf
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',1e-5,1e-5,1e-5,1e-5,2000)",
                        (di,),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2330',?,1e308,'Infinity',1.0)",
                        (di,),
                    )
                    # 2317: finite factor=1e300, high * factor overflows to +inf
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2317',1e-100,1e20,1e-100,1e-100,2000)",
                        (di,),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2317',?,1e200,0.0,1.0)",
                        (di,),
                    )
                    # 2454: factor underflows to 0.0
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2454',1e30,1e30,1e30,1e30,2000)",
                        (di,),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2454',?,1e-300,0.0,1.0)",
                        (di,),
                    )
                    # 2881: healthy stock with complete valid adjusted prices
                    px = round(100.0 + idx * 0.25, 2)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2881',?,?,?,?,2000)",
                        (di, px, px + 0.5, px - 0.5, px),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2881',?,?,0.0,1.0)",
                        (di, round(px * 0.95, 4)),
                    )
                conn.commit()

            before = snapshot_sqlite_hashes(db_path)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                reg = run_full_strategy_regression(
                    db_path,
                    strategies=["strategy_lab:market_view"],
                    horizons=(1, 5),
                    include_adjusted=True,
                )
                cal = run_walk_forward_calibration(
                    db_path,
                    families=["breakout"],
                    include_screeners=False,
                    include_candidates=False,
                    include_market_view=False,
                    include_adjusted=True,
                )

            assert_sqlite_unchanged(self, before, db_path, context="GAP-C1-01 read-only check")
            self.assertEqual([w for w in caught if issubclass(w.category, RuntimeWarning)], [])
            self.assertTrue(reg["database_unchanged"])
            self.assertTrue(cal["database_unchanged"])
            adj_meta = reg["adjusted_comparison"]
            self.assertEqual(adj_meta["dividend_events"], 0)
            self.assertEqual(adj_meta["adjusted_stocks"], 1)
            self.assertEqual(adj_meta["unadjusted_stocks"], 3)
            assert_all_finite(self, reg, path="reg")
            assert_all_finite(self, cal, path="cal")
            json.dumps(reg, allow_nan=False)
            json.dumps(cal, allow_nan=False)

    def test_t5_c1_02_adjusted_mode_split_and_capital_reduction_limit_lock_parity(self) -> None:
        """GAP-C1-02: Adjusted mode must evaluate limit locks on adjusted OHLC so splits never false-lock while real ex-split locks still trigger."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c1_02_split_locks.db")
            days = _trading_days(date(2025, 1, 2), 45)
            sig_idx = 25
            entry_idx = sig_idx + 1
            exit5_idx = sig_idx + 5
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2603", "2317"):
                    conn.execute(
                        "INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                        (sid, f"Stock{sid}"),
                    )
                for i, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    # Trigger rising_storm on sig_idx: high volume + institutional net buying + positive momentum
                    vol = 6000 if i == sig_idx else 2000
                    # 2330: clean 2-for-1 split on exit5_idx (raw 200->100 flat, adj constant 100, 0% return)
                    if i < exit5_idx:
                        o, h, l, c = 200.0, 202.0, 198.0, 200.0
                        adj_c, sp = 100.0, 1.0
                    else:
                        o, h, l, c = 100.0, 100.0, 100.0, 100.0
                        adj_c, sp = 100.0, (2.0 if i == exit5_idx else 1.0)
                    if i == sig_idx:
                        o, h, l, c = 196.0, 202.0, 195.0, 200.0
                        adj_c = 100.0
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) "
                        "VALUES (?,'2330',?,?,?,?,?,190.0,0.6,65.0,55.0)",
                        (di, o, h, l, c, vol),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2330',?,?,0.0,?)",
                        (di, adj_c, sp),
                    )

                    # 2603: clean 1-for-2 Taiwan capital reduction on entry_idx (raw 100->200 flat, adj constant 100, 0% return)
                    if i < entry_idx:
                        o, h, l, c = 100.0, 101.0, 99.0, 100.0
                        adj_c, sp = 100.0, 1.0
                    else:
                        o, h, l, c = 200.0, 200.0, 200.0, 200.0
                        adj_c, sp = 100.0, (0.5 if i == entry_idx else 1.0)
                    if i == sig_idx:
                        o, h, l, c = 98.0, 101.0, 97.5, 100.0
                        adj_c = 100.0
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) "
                        "VALUES (?,'2603',?,?,?,?,?,95.0,0.6,65.0,55.0)",
                        (di, o, h, l, c, vol),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2603',?,?,0.0,?)",
                        (di, adj_c, sp),
                    )

                    # 2317: 1-for-2 capital reduction PLUS genuine +10% limit-up locked open on entry_idx (adj 100->110 flat)
                    if i < entry_idx:
                        o, h, l, c = 100.0, 101.0, 99.0, 100.0
                        adj_c, sp = 100.0, 1.0
                    else:
                        o, h, l, c = 220.0, 220.0, 220.0, 220.0
                        adj_c, sp = 110.0, (0.5 if i == entry_idx else 1.0)
                    if i == sig_idx:
                        o, h, l, c = 98.0, 101.0, 97.5, 100.0
                        adj_c = 100.0
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) "
                        "VALUES (?,'2317',?,?,?,?,?,95.0,0.6,65.0,55.0)",
                        (di, o, h, l, c, vol),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2317',?,?,0.0,?)",
                        (di, adj_c, sp),
                    )

                    if i >= sig_idx - 10:
                        for sid in ("2330", "2603", "2317"):
                            conn.execute(
                                "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Foreign_Investor',3000000,0)",
                                (di, sid),
                            )
                            conn.execute(
                                "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',2000000,0)",
                                (di, sid),
                            )
                conn.commit()

            sig_iso = days[sig_idx].isoformat()
            rep = run_full_strategy_regression(
                db_path,
                as_of=days[-1].isoformat(),
                start_date=sig_iso,
                end_date=sig_iso,
                strategies=["rising_storm", "strategy_lab:market_view"],
                horizons=(1, 5),
                include_adjusted=True,
            )
            rs = rep["strategies"]["rising_storm"]
            # 2330 + 2603 execute cleanly (2 trades), 2317 is skipped for genuine +10% ex-split limit-up lock!
            self.assertEqual(rs["skipped_counts"]["limit_locked"], 1)
            self.assertEqual(rs["skipped_counts"]["exit_limit_down_locked"], 0)
            self.assertEqual(rs["horizons"]["5d"]["sample_count"], 2)
            self.assertAlmostEqual(rs["horizons"]["5d"]["avg_gross_return_pct"], 0.0, places=2)
            # Benchmark on sig_iso should also include both 2330 and 2603 without false-skipping 2603
            self.assertGreaterEqual(rep["benchmark"]["horizons"]["5d"]["avg_universe_size"], 2.0)

    def test_t5_c1_03_cross_sectional_pearson_ic_extreme_scale_no_overflow(self) -> None:
        """GAP-C1-03: Finite extreme-scale scores (1e200) must yield exact Pearson IC=+1.0 without overflow."""
        panel_mixed = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5 + ["2025-01-03"] * 5,
                "score": [1.0, 2.0, 3.0, 4.0, 5.0, 1e200, 2e200, 3e200, 4e200, 5e200],
                "raw_return_5d_pct": [1.0, 2.0, 3.0, 4.0, 5.0, 1.0, 2.0, 3.0, 4.0, 5.0],
            }
        )
        panel_both = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5,
                "score": [1e200, 2e200, 3e200, 4e200, 5e200],
                "raw_return_5d_pct": [1e200, 2e200, 3e200, 4e200, 5e200],
            }
        )
        panel_const = pd.DataFrame(
            {
                "signal_date": ["2025-01-02"] * 5,
                "score": [7.0] * 5,
                "raw_return_5d_pct": [1.0, 2.0, 3.0, 4.0, 5.0],
            }
        )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            res_mixed = compute_cross_sectional_metrics(panel_mixed, horizons=(5,), min_cross_section=5)
            res_both = compute_cross_sectional_metrics(panel_both, horizons=(5,), min_cross_section=5)
            res_const = compute_cross_sectional_metrics(panel_const, horizons=(5,), min_cross_section=5)

        self.assertEqual([w for w in caught if issubclass(w.category, RuntimeWarning)], [])
        self.assertAlmostEqual(res_mixed["by_horizon"]["5d"]["pearson_ic"], 1.0, places=4)
        self.assertAlmostEqual(res_mixed["by_horizon"]["5d"]["spearman_rank_ic"], 1.0, places=4)
        self.assertAlmostEqual(res_both["by_horizon"]["5d"]["pearson_ic"], 1.0, places=4)
        self.assertAlmostEqual(res_both["by_horizon"]["5d"]["spearman_rank_ic"], 1.0, places=4)
        self.assertIsNone(res_const["by_horizon"]["5d"]["pearson_ic"])
        json.dumps(res_mixed, allow_nan=False)
        json.dumps(res_both, allow_nan=False)

    def test_t5_c1_08_strategy_lab_float64_discontinuity_and_degenerate_ipo_quarantine(self) -> None:
        """GAP-C1-08: Float64 discontinuity precision at +-35.000001% and degenerate IPO / quarantined theme suppression."""
        # Part A: exact +-35.0% vs +-35.000001% discontinuity threshold in build_kline_features
        dates = pd.bdate_range("2025-01-02", periods=6)
        df_disc = pd.DataFrame(
            [
                {"stock_id": "2330", "date": dates[0], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
                {"stock_id": "2330", "date": dates[1], "open": 135.0, "high": 136.0, "low": 134.0, "close": 135.0, "volume": 1000},
                {"stock_id": "2330", "date": dates[2], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
                {"stock_id": "2330", "date": dates[3], "open": 135.000001, "high": 136.0, "low": 134.0, "close": 135.000001, "volume": 1000},
                {"stock_id": "2330", "date": dates[4], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
                {"stock_id": "2330", "date": dates[5], "open": 64.999999, "high": 65.5, "low": 64.5, "close": 64.999999, "volume": 1000},
            ]
        )
        feats, _ = build_kline_features(df_disc)
        disc_flags = feats["research_discontinuity"].tolist()
        self.assertFalse(disc_flags[1])
        self.assertTrue(disc_flags[3])
        self.assertTrue(disc_flags[5])

        # Part B: Degenerate IPO (<252 bars, single-stock) and quarantined theme suppression via build_strategy_lab_payload
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Single-stock IPO (<252 bars, non-curated stock_id '9999')
            db_ipo = create_empty_schema_db(tmp, filename="ipo_single.db")
            ipo_days = _trading_days(date(2025, 1, 2), 80)
            with closing(sqlite3.connect(str(db_ipo))) as conn:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('9999', 'IPOStock', 'Tech', 'twse')")
                for idx, d_obj in enumerate(ipo_days):
                    c = round(50.0 + idx * 0.1, 2)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'9999',?,?,?,?,1200)",
                        (d_obj.isoformat(), c, c + 0.5, c - 0.5, c),
                    )
                conn.commit()
            eng_ipo = create_engine(f"sqlite:///{db_ipo}")
            try:
                with Session(eng_ipo) as db:
                    ipo_payload = build_strategy_lab_payload(db)
            finally:
                eng_ipo.dispose()
            self.assertEqual(len(ipo_payload["stock_decisions"]), 1)
            ipo_mv = ipo_payload["stock_decisions"][0]["market_view"]
            self.assertEqual(ipo_mv["coverage_ratio"], 0.0)
            self.assertEqual(ipo_mv["confidence"], "low")
            self.assertEqual(ipo_mv["drivers"], [])
            self.assertIn(ipo_mv["stance"], {"bullish", "bearish"})

            # 2) Quarantined stock with confirmed company_profile_cache theme -> theme suppressed (weight=0, score=0, bearish)
            db_q = create_empty_schema_db(tmp, filename="quarantined_theme.db")
            q_days = _trading_days(date(2024, 1, 2), 270)
            with closing(sqlite3.connect(str(db_q))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                conn.execute(
                    "INSERT INTO company_profile_cache (stock_id, profile_json, themes_json, source_status, updated_at) "
                    "VALUES ('2330', '{}', '[{\"name\":\"AI\",\"status\":\"confirmed_product_exposure\",\"confidence\":1.0}]', 'curated', '2025-02-01')"
                )
                for idx, d_obj in enumerate(q_days):
                    di = d_obj.isoformat()
                    # Gentle uptrend with periodic breakout spikes so build_strategy_lab_payload has trades
                    is_brk = idx in (90, 140, 190)
                    base2 = 100.0 + idx * 0.08 + (6.0 if idx >= 90 else 0.0) + (6.0 if idx >= 140 else 0.0) + (6.0 if idx >= 190 else 0.0)
                    c2317 = round(base2, 2)
                    v2317 = 5000 if is_brk else 1500
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2317',?,?,?,?,?)",
                        (di, round(c2317 - 0.5, 2), round(c2317 + 0.8, 2), round(c2317 - 0.8, 2), c2317, v2317),
                    )
                    c2330 = round(base2 * (1.60 if idx == len(q_days) - 1 else 1.0), 2)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,?)",
                        (di, round(c2330 - 0.5, 2), round(c2330 + 0.8, 2), round(c2330 - 0.8, 2), c2330, v2317),
                    )
                conn.commit()
            eng_q = create_engine(f"sqlite:///{db_q}")
            try:
                with Session(eng_q) as db:
                    q_payload = build_strategy_lab_payload(db)
            finally:
                eng_q.dispose()
            dec_2330 = next(item for item in q_payload["stock_decisions"] if item["stock_id"] == "2330")
            self.assertEqual(dec_2330["decision"], "wait_for_signal")
            self.assertIs(dec_2330["is_active_signal"], False)
            mv_2330 = dec_2330["market_view"]
            self.assertEqual(mv_2330["quality_status"], "quarantined")
            self.assertEqual(mv_2330["score"], 0.0)
            self.assertEqual(mv_2330["stance"], "bearish")
            self.assertEqual(mv_2330["coverage_ratio"], 0.0)
            theme_drv = next(d for d in mv_2330["drivers"] if d["id"] == "theme_opportunity")
            self.assertEqual(theme_drv["weight"], 0.0)

    def test_t5_c1_10_undated_theme_cache_caveat_parity_and_four_consumer_group_map_isolation(self) -> None:
        """GAP-C1-10: All 4 theme consumers emit undated_stock_theme_cache parity and respect injected group_map isolation."""
        with tempfile.TemporaryDirectory() as tmp:
            db_with = create_empty_schema_db(tmp, filename="with_theme.db")
            days = _trading_days(date(2025, 1, 2), 115)
            with closing(sqlite3.connect(str(db_with))) as conn:
                sids = ("2330", "2317", "2454", "2382")
                for sid in sids:
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, f"S{sid}"))
                    conn.execute(
                        "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags) VALUES (?, ?, 'Semi', 'POISON_GROUP', '[\"POISON\"]')",
                        (sid, f"S{sid}"),
                    )
                    for q_dt, q_yr, q_num in (
                        ("2024-03-31", 2024, 1),
                        ("2024-06-30", 2024, 2),
                        ("2024-09-30", 2024, 3),
                        ("2024-12-31", 2024, 4),
                    ):
                        conn.execute(
                            "INSERT INTO quarterly_eps (date,stock_id,eps_basic,eps_diluted,source,year,quarter) VALUES (?,?,2.5,2.5,'t',?,?)",
                            (q_dt, sid, q_yr, q_num),
                        )
                    for pe_yr in (2023, 2024):
                        for pe_mo in range(1, 13):
                            conn.execute(
                                "INSERT INTO monthly_pe (ym,stock_id,close_avg,ttm_eps,pe) VALUES (?,?,100.0,10.0,?)",
                                (f"{pe_yr}-{pe_mo:02d}", sid, 10.0 + pe_mo * 0.5),
                            )
                    conn.execute(
                        "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) VALUES ('2025-02-01',?,500000.0,2025,2,25.0)",
                        (sid,),
                    )
                conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('0050', 'TW50', 'Yuanta', 0, 1)")
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    for sid in sids:
                        c = round(100.0 + idx * 0.3, 2)
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) "
                            "VALUES (?,?,?,?,?,?,2500,?,0.5,60.0,55.0)",
                            (di, sid, c - 0.5, c + 1.0, c - 1.0, c, round(c * 0.96, 2)),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',400000,0)",
                            (di, sid),
                        )
                    ce = round(150.0 + idx * 0.2, 2)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'0050',?,?,?,?,3000)",
                        (di, ce, ce + 0.5, ce - 0.5, ce),
                    )
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0050','2330','S2330',100.0,100000)",
                    (days[85].isoformat(),),
                )
                conn.commit()

            db_empty_theme = Path(tmp) / "no_theme.db"
            db_empty_theme.write_bytes(db_with.read_bytes())
            with closing(sqlite3.connect(str(db_empty_theme))) as conn:
                conn.execute("DELETE FROM stock_theme_cache")
                conn.commit()

            consumers = ["triple_confirmation", "valuation_engine", "entry_signal", "etf_recommendations"]
            rep_with = run_full_strategy_regression(
                db_with,
                as_of=days[-1].isoformat(),
                start_date=days[85].isoformat(),
                end_date=days[90].isoformat(),
                strategies=consumers,
                horizons=(1, 5),
            )
            rep_without = run_full_strategy_regression(
                db_empty_theme,
                as_of=days[-1].isoformat(),
                start_date=days[85].isoformat(),
                end_date=days[90].isoformat(),
                strategies=consumers,
                horizons=(1, 5),
            )
            for sid in consumers:
                self.assertIn(
                    "undated_stock_theme_cache",
                    rep_with["strategies"][sid]["data_window"]["pit_caveats"],
                    f"{sid} missing undated_stock_theme_cache when stock_theme_cache is populated",
                )
                self.assertNotIn(
                    "undated_stock_theme_cache",
                    rep_without["strategies"][sid]["data_window"]["pit_caveats"],
                    f"{sid} unexpectedly emitted undated_stock_theme_cache when stock_theme_cache is empty",
                )

            # Verify injected group_map isolates ALL FOUR consumers from POISON_GROUP
            clean_group_map = {"2330": "CLEAN_AI", "2317": "CLEAN_AI", "2454": "CLEAN_AI", "2382": "CLEAN_AI"}
            eng_with = create_engine(f"sqlite:///{db_with}")
            eng_empty = create_engine(f"sqlite:///{db_empty_theme}")
            try:
                with Session(eng_with) as db_w, Session(eng_empty) as db_e:
                    target_d = days[90]
                    tc = screening_triple_confirmation(db_w, as_of=target_d, pit_strict=True, group_map=clean_group_map)
                    for row in tc:
                        self.assertNotEqual(row.get("precise_group"), "POISON_GROUP")
                    val_w = evaluate_valuation_pit(db_w, target_d, group_map=clean_group_map)
                    val_e = evaluate_valuation_pit(db_e, target_d, group_map=clean_group_map)
                    self.assertEqual(val_w["2330"]["theme_source"], "injected_group_map")
                    self.assertEqual(val_w, val_e)
                    ent = build_entry_signals(
                        db_w, as_of=target_d, valuation_map=val_w, use_nature_cache=False, group_map=clean_group_map
                    )
                    for it in ent.get("items") or []:
                        self.assertNotEqual(it.get("precise_group"), "POISON_GROUP")
                    etf_out = etf_recommendations(db_w, as_of=target_d, group_map=clean_group_map)
                    self.assertEqual(etf_out["items"][0]["theme"], "CLEAN_AI")
            finally:
                eng_with.dispose()
                eng_empty.dispose()


if __name__ == "__main__":
    unittest.main()
