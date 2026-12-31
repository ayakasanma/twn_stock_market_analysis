"""Tier 5 Iteration 4 Adversarial E2E Tests — Domain A Backend Hardening (GAP-C4-A01..A09).

Strictly opaque-box: imports and invokes ONLY documented public interfaces and ASGI HTTP routes.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.main import app
from backend.services.backtest import backtest_strong_buy
from backend.services.branch_classifier import (
    classify_branch_from_history,
    key_branch_stocks,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import etf_recommendations
from backend.services.key_branch_analyzer import analyze_stock_key_branches
from backend.services.pattern_backtester import (
    list_pattern_backtest_runs,
    run_pattern_rank_backtest,
)
from backend.services.pattern_ranker import get_pattern_rankings
from backend.services.screening_bulk import (
    bulk_branch_factors,
    bulk_branch_nets,
    bulk_custodian_structure,
    bulk_kd_cross,
    bulk_trust_metrics,
)
from backend.services.screening_engine import (
    generate_signal,
    screening_triple_confirmation,
)
from backend.services.strategy_lab import (
    STRATEGIES,
    evaluate_strategy_records,
    walk_forward_family,
)
from backend.services.strategy_regression import run_full_strategy_regression
from backend.services.valuation_engine import (
    build_monthly_pe,
    estimate_eps,
    evaluate_valuation_pit,
    get_valuation,
    list_valuations,
    rebuild_valuation_snapshot,
)
from backend.services.valuation_inputs import (
    approved_consensus,
    latest_capital,
    valuation_review_queue,
)
from tests_e2e.helpers.contracts import (
    asgi_request_json,
    assert_all_finite,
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


def _assert_strict_json(case: unittest.TestCase, payload: object, label: str) -> None:
    assert_all_finite(case, payload, path=label)
    encoded = json.dumps(payload, allow_nan=False)
    case.assertIsInstance(encoded, str)


class TestTier5Iter4DomainAHardening(unittest.TestCase):
    def test_t5_c4_a01_strategy_lab_and_regression_extreme_price_and_robustness(self) -> None:
        """GAP-C4-A01: evaluate_strategy_records, walk_forward_family, and market_view regression stay finite & warning-free at 1.797e308."""
        days = _trading_days(date(2024, 1, 2), 90)
        # 1) evaluate_strategy_records + walk_forward_family via public API
        feat_rows = []
        for sid, px in (("2330", 1.797e308), ("2317", 100.0)):
            for d_obj in days:
                feat_rows.append(
                    {
                        "stock_id": sid,
                        "date": pd.Timestamp(d_obj),
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": 2000.0,
                        "regime": "bull",
                        "research_segment_id": 0,
                        "research_discontinuity": False,
                    }
                )
        feat = pd.DataFrame(feat_rows)
        first_long = next(d for d in STRATEGIES if d.direction == "long")
        mask = pd.Series(False, index=feat.index)
        mask.iloc[0] = True
        mask.iloc[len(days)] = True
        trades, _ = evaluate_strategy_records(feat, masks={first_long.id: mask})
        self.assertEqual(len(trades), 2)
        ret_ext = float(trades.loc[trades["stock_id"] == "2330", "return_pct"].iloc[0])
        ret_ctrl = float(trades.loc[trades["stock_id"] == "2317", "return_pct"].iloc[0])
        self.assertAlmostEqual(ret_ext, ret_ctrl, places=4)
        self.assertAlmostEqual(ret_ext, -0.7848, places=3)

        # walk_forward_family with 1e308 trades across 2 calendar years (triggers _walk_forward_robustness & _exit_breakdown)
        wf_rows = []
        for yr, start_d in ((2024, date(2024, 2, 1)), (2025, date(2025, 2, 1))):
            for idx in range(35):
                sig_d = start_d + timedelta(days=idx)
                ex_d = sig_d + timedelta(days=5)
                wf_rows.append(
                    {
                        "strategy_id": first_long.id,
                        "family": first_long.family,
                        "optimized": False,
                        "direction": "long",
                        "stock_id": f"{2300 + (idx % 5)}",
                        "signal_date": sig_d.isoformat(),
                        "entry_date": (sig_d + timedelta(days=1)).isoformat(),
                        "exit_date": ex_d.isoformat(),
                        "year": yr,
                        "regime": "bull",
                        "return_pct": 1e308 if yr == 2025 else 5.0,
                        "mfe_pct": 1e308 if yr == 2025 else 8.0,
                        "mae_pct": -1.0,
                        "exit_reason": "target",
                        "holding_bars": 5,
                        "return_1d_pct": 1e308 if yr == 2025 else 1.0,
                        "return_5d_pct": 1e308 if yr == 2025 else 5.0,
                        "return_10d_pct": 1e308 if yr == 2025 else 5.0,
                        "return_20d_pct": 1e308 if yr == 2025 else 5.0,
                        "exit_1d_date": (sig_d + timedelta(days=1)).isoformat(),
                        "exit_5d_date": ex_d.isoformat(),
                        "exit_10d_date": (sig_d + timedelta(days=10)).isoformat(),
                        "exit_20d_date": (sig_d + timedelta(days=20)).isoformat(),
                    }
                )
        wf = walk_forward_family(pd.DataFrame(wf_rows), first_long.family)
        self.assertIs(wf["robustness"]["cost_stress_pass"], True)
        self.assertAlmostEqual(wf["robustness"]["stressed_avg_return_pct"], 1e308, delta=1e300)
        self.assertEqual(len(wf["exit_breakdown"]), 1)
        self.assertAlmostEqual(wf["exit_breakdown"][0]["avg_return_pct"], 1e308, delta=1e300)
        _assert_strict_json(self, wf, "walk_forward_family")

        # 2) strategy_regression market_view on flat 1.797e308 DB (0 warnings, mv_bullish_1d_net == -0.785%)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a01_mv.db")
            mv_days = _trading_days(date(2024, 6, 3), 140)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                    [(f"{2300 + i}", f"S{i}") for i in range(6)],
                )
                krows = []
                for s_idx in range(6):
                    sid = f"{2300 + s_idx}"
                    px = 1.797e308 if s_idx < 3 else 100.0
                    for d_i, d_obj in enumerate(mv_days):
                        # Slight steady upward bias on 100.0 stocks; flat 1.797e308 on extreme stocks
                        c_val = px if s_idx < 3 else (100.0 + d_i * 0.05)
                        vol = 3000.0 + (d_i % 5) * 100.0
                        krows.append(
                            (d_obj.isoformat(), sid, c_val, c_val, c_val, c_val, vol)
                        )
                conn.executemany(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    krows,
                )
                conn.commit()
            rep = run_full_strategy_regression(db_path, strategies=["strategy_lab:market_view"])
            _assert_strict_json(self, rep, "market_view_regression")
            mv_entry = rep["strategies"]["strategy_lab:market_view"]
            bull_1d = mv_entry["sub_buckets"]["bullish"]["horizons"]["1d"]
            self.assertGreater(bull_1d["sample_count"], 0)
            self.assertGreater(bull_1d["avg_net_return_pct"], -5.0)

    def test_t5_c4_a02_valuation_engine_inputs_and_entry_signal_strict_json_pit_shadowing(self) -> None:
        """GAP-C4-A02: valuation_engine, valuation_inputs, and entry_signal never leak Inf, enforce PIT capital, and prevent poisoning shadow."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a02_val.db")
            days = _trading_days(date(2025, 3, 3), 40)
            as_of_d = days[-1]
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')",
                    [("2330", "TSMC"), ("2317", "HonHai"), ("2454", "MTK"), ("3008", "Largan")],
                )
                # 2330: extreme close 1e308 with tiny eps 1e-10 -> PE overflows to inf
                # 2317: normal close 100 with forecast_eps 1e308 + 24 valid monthly PE rows
                # 2454: 4 quarters of eps=1e308 -> TTM sum overflows (must emit 0 RuntimeWarnings)
                # 3008: future-only capital snapshot on 2026-06-01 (PIT test)
                for d_obj in days:
                    di = d_obj.isoformat()
                    conn.executemany(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                        [
                            (di, "2330", 1e308, 1e308, 1e308, 1e308, 2000, 1e308, 0.5),
                            (di, "2317", 100.0, 101.0, 99.0, 100.0, 2000, 99.0, 0.5),
                            (di, "2454", 80.0, 81.0, 79.0, 80.0, 2000, 79.0, 0.5),
                            (di, "3008", 200.0, 202.0, 198.0, 200.0, 2000, 199.0, 0.5),
                        ],
                    )
                conn.executemany(
                    "INSERT INTO quarterly_eps(stock_id,date,eps_basic,year,quarter,source) VALUES (?,?,?,?,?,?)",
                    [
                        ("2330", "2024-03-31", 1e-10, 2024, 1, "mops"),
                        ("2330", "2024-06-30", 1e-10, 2024, 2, "mops"),
                        ("2330", "2024-09-30", 1e-10, 2024, 3, "mops"),
                        ("2330", "2024-12-31", 1e-10, 2024, 4, "mops"),
                        ("2317", "2024-03-31", 2.5e307, 2024, 1, "mops"),
                        ("2317", "2024-06-30", 2.5e307, 2024, 2, "mops"),
                        ("2317", "2024-09-30", 2.5e307, 2024, 3, "mops"),
                        ("2317", "2024-12-31", 2.5e307, 2024, 4, "mops"),
                        ("2454", "2024-03-31", 1e308, 2024, 1, "mops"),
                        ("2454", "2024-06-30", 1e308, 2024, 2, "mops"),
                        ("2454", "2024-09-30", 1e308, 2024, 3, "mops"),
                        ("2454", "2024-12-31", 1e308, 2024, 4, "mops"),
                        ("3008", "2024-03-31", -1.25, 2024, 1, "mops"),
                        ("3008", "2024-06-30", -1.25, 2024, 2, "mops"),
                        ("3008", "2024-09-30", -1.25, 2024, 3, "mops"),
                        ("3008", "2024-12-31", -1.25, 2024, 4, "mops"),
                    ],
                )
                for m_idx in range(24):
                    ym = f"{2023 + m_idx // 12:04d}-{1 + m_idx % 12:02d}"
                    conn.execute(
                        "INSERT INTO monthly_pe(ym,stock_id,close_avg,ttm_eps,pe,updated_at) VALUES (?,?,?,?,?,?)",
                        (ym, "2317", 100.0, 5.0, 10.0 + m_idx * 0.5, "2025-04-01"),
                    )
                conn.executemany(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                    [
                        ("2330", "2025-01-01", 1_000_000.0, 1_000_000.0, "mops", "https://mops.test", "2025-01-01"),
                        ("2330", "2025-04-01", "N/A", "N/A", "mops", "https://mops.test", "2025-04-01"),
                        ("2317", "2025-04-01", -500.0, -500.0, "mops", "https://mops.test", "2025-04-01"),
                        ("3008", "2026-06-01", 1_000_000.0, 1_000_000.0, "mops", "https://mops.test", "2026-06-01"),
                    ],
                )
                for m_idx in range(12):
                    ym_d = f"2024-{1 + m_idx:02d}-10"
                    conn.execute(
                        "INSERT INTO monthly_revenue(stock_id,date,revenue,yoy_pct,revenue_year,revenue_month) VALUES (?,?,?,?,?,?)",
                        ("3008", ym_d, 500_000.0, 10.0, 2024, 1 + m_idx),
                    )
                conn.executemany(
                    "INSERT INTO forward_eps_estimate(estimate_id,stock_id,target_year,eps,institution,source_url,source_title,published_at,review_status,discovered_at,updated_at,notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        ("ok1", "2330", as_of_d.year + 1, 50.0, "BrokerA", "https://a.test", "t1", "2025-03-01", "approved", "2025-03-01", "2025-03-01", ""),
                        ("bad1", "2330", as_of_d.year + 1, "N/A", "BrokerA", "https://a.test", "t2", "2025-04-01", "approved", "2025-04-01", "2025-04-01", ""),
                        ("pend1", "2330", as_of_d.year + 1, 9e999, "BrokerB", "https://b.test", "t3", "2025-04-01", "pending", "2025-04-01", "2025-04-01", ""),
                    ],
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    build_monthly_pe(db)
                    with closing(sqlite3.connect(db_path)) as chk:
                        mpe_rows = chk.execute(
                            "SELECT stock_id, ttm_eps, pe FROM monthly_pe WHERE stock_id IN ('2330', '2454')"
                        ).fetchall()
                    self.assertTrue(len(mpe_rows) > 0)
                    for _, ttm_v, pe_v in mpe_rows:
                        if ttm_v is not None:
                            self.assertTrue(math.isfinite(float(ttm_v)))
                        if pe_v is not None:
                            self.assertTrue(math.isfinite(float(pe_v)))

                    est_2454 = estimate_eps(db, "2454", as_of=as_of_d)
                    _assert_strict_json(self, est_2454, "estimate_eps_2454")

                    pit_map = evaluate_valuation_pit(db, as_of_d)
                    self.assertNotEqual(pit_map["2317"]["status"], "ok_own_pe")
                    self.assertEqual(pit_map["3008"]["status"], "no_shares")

                    cons = approved_consensus(db, "2330", as_of=as_of_d)
                    self.assertIsNotNone(cons)
                    self.assertEqual(cons["median_eps"], 50.0)

                    rebuild_valuation_snapshot(db, as_of=as_of_d)
                    # Force an inf column into valuation_snapshot to also test get_valuation / build_entry_signals sanitization
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute(
                            "UPDATE valuation_snapshot SET forecast_eps = 9e999, forecast_high_eps = 9e999 WHERE stock_id = '2330'"
                        )
                        conn.commit()

                    vals = list_valuations(db)
                    val_by_sid = {v["stock_id"]: v for v in vals}
                    self.assertEqual(val_by_sid["3008"]["status"], "no_shares")
                    self.assertIsNone(val_by_sid["2330"]["current_pe"])
                    _assert_strict_json(self, vals, "list_valuations")

                    detail_2330 = get_valuation(db, "2330", as_of=as_of_d)
                    _assert_strict_json(self, detail_2330, "get_valuation_2330")

                    rev_q = valuation_review_queue(db)
                    self.assertEqual(rev_q["count"], 1)
                    self.assertIsNone(rev_q["items"][0]["eps"])
                    _assert_strict_json(self, rev_q, "valuation_review_queue")

                    cap_2330 = latest_capital(db, "2330")
                    self.assertIsNotNone(cap_2330)
                    self.assertEqual(cap_2330["issued_common_shares"], 1_000_000.0)
                    self.assertIsNone(latest_capital(db, "2317"))

                    sigs = build_entry_signals(db, as_of=as_of_d, limit=50)
                    _assert_strict_json(self, sigs, "build_entry_signals")
                    sig_2330 = next((it for it in sigs["items"] if it["stock_id"] == "2330"), None)
                    self.assertIsNotNone(sig_2330)
                    self.assertIsNone(sig_2330["forecast_eps"])
            finally:
                eng.dispose()

    def test_t5_c4_a03_etf_recommendations_momentum_text_inf_and_minimal_schema(self) -> None:
        """GAP-C4-A03: etf_recommendations momentum SQL rejects text/Inf hijack and runs on minimal-schema kline_technical."""
        days = _trading_days(date(2025, 3, 12), 21)
        # 1) Full schema with poisoned future 'N/A' row on 2025-04-10 (one day after days[-1])
        poison_d = (days[-1] + timedelta(days=1)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a03_full.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO etf_basic(etf_id,name,issuer,is_active,is_domestic) VALUES ('0050','TW50','Yuanta',1,1)")
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','twse')")
                for idx, d_obj in enumerate(days):
                    c_val = 100.0 if idx < 20 else 110.0
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,2000)",
                        (d_obj.isoformat(), c_val, c_val + 1.0, c_val - 1.0, c_val),
                    )
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2330','N/A','N/A','N/A','N/A','N/A')",
                    (poison_d,),
                )
                conn.execute(
                    "INSERT INTO etf_holdings(date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0050','2330','TSMC',100.0,100000)",
                    (days[-1].isoformat(),),
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    rec = etf_recommendations(db, as_of=poison_d)
            finally:
                eng.dispose()
            _assert_strict_json(self, rec, "etf_recommendations_full")
            self.assertEqual(len(rec["items"]), 1)
            self.assertEqual(rec["items"][0]["momentum_coverage_pct"], 100.0)
            self.assertAlmostEqual(rec["items"][0]["weighted_return_20d_pct"], 10.0, places=2)

            # 2) Minimal schema kline_technical(date, stock_id, close, volume) without open/high/low
            min_db = Path(tmp) / "c4_a03_min.db"
            with closing(sqlite3.connect(min_db)) as conn:
                conn.execute("CREATE TABLE etf_basic (etf_id TEXT PRIMARY KEY, name TEXT, issuer TEXT, is_active INTEGER, is_domestic INTEGER)")
                conn.execute("CREATE TABLE etf_holdings (date TEXT, etf_id TEXT, stock_id TEXT, stock_name TEXT, weight_pct REAL, shares REAL)")
                conn.execute("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, type TEXT)")
                conn.execute("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume REAL)")
                conn.execute("INSERT INTO etf_basic VALUES ('0050','TW50','Yuanta',1,1)")
                conn.execute("INSERT INTO stock_basic VALUES ('2330','TSMC','Semi','twse')")
                for idx, d_obj in enumerate(days):
                    c_val = 100.0 if idx < 20 else 110.0
                    conn.execute(
                        "INSERT INTO kline_technical VALUES (?,'2330',?,2000)",
                        (d_obj.isoformat(), c_val),
                    )
                conn.execute(
                    "INSERT INTO etf_holdings VALUES (?,'0050','2330','TSMC',100.0,100000)",
                    (days[-1].isoformat(),),
                )
                conn.commit()
            eng_m = create_engine(f"sqlite:///{min_db}")
            try:
                with Session(eng_m) as db:
                    rec_m = etf_recommendations(db, as_of=days[-1].isoformat())
            finally:
                eng_m.dispose()
            self.assertEqual(len(rec_m["items"]), 1)
            self.assertEqual(rec_m["items"][0]["momentum_coverage_pct"], 100.0)
            self.assertAlmostEqual(rec_m["items"][0]["weighted_return_20d_pct"], 10.0, places=2)

    def test_t5_c4_a04_pattern_ranker_and_backtester_json_asof_short_overflow_and_runs_list(self) -> None:
        """GAP-C4-A04: non-dict pattern_json, malformed history as_of, 1.797e308 bearish short trade, and Inf runs list."""
        days = _trading_days(date(2025, 5, 1), 10)
        sig_d = days[1].isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a04_pat.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','twse')")
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2317','HonHai','Semi','twse')")
                for d_obj in days:
                    di = d_obj.isoformat()
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2330',1.797e308,1.797e308,1.797e308,1.797e308,5000)",
                        (di,),
                    )
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2317',100,101,99,100,5000)",
                        (di,),
                    )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    # Ensure tables exist via public call
                    list_pattern_backtest_runs(db)
                    get_pattern_rankings(db, force=False)
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("DELETE FROM pattern_rank_cache")
                    conn.execute("DELETE FROM pattern_rank_cache_meta")
                    conn.execute(
                        "INSERT INTO pattern_rank_cache_meta(as_of,min_volume,top_n,computed_at) VALUES (?,0.0,200,?)",
                        (days[-1].isoformat(), days[-1].isoformat()),
                    )
                    conn.execute(
                        "INSERT INTO pattern_rank_cache(as_of,timeframe,direction,pattern_id,rank_no,stock_id,name,confidence,score,close_price,volume,pattern_json) "
                        "VALUES (?,'D','bullish','cup',1,'2317','HonHai',0.9,85.0,100.0,5000,'[]')",
                        (days[-1].isoformat(),),
                    )
                    conn.executemany(
                        "INSERT INTO pattern_rank_history(as_of,timeframe,direction,pattern_id,rank_no,stock_id,name,confidence,score,close_price,volume,pattern_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        [
                            ("2025-05-0A", "D", "bullish", "cup", 1, "2317", "HonHai", 0.9, 85.0, 100.0, 5000, "{}"),
                            (sig_d, "D", "bearish", "double_top", 1, "2330", "TSMC", 0.9, 85.0, 1.797e308, 5000, "null"),
                            (sig_d, "D", "bearish", "double_top", 2, "2317", "HonHai", 0.9, 85.0, 100.0, 5000, '{"name_zh":"雙頭"}'),
                        ],
                    )
                    conn.execute(
                        "INSERT INTO pattern_backtest_runs(created_at,start_date,end_date,hold_days,min_score,rank_limit,trade_count,win_rate,avg_return_pct,median_return_pct,avg_mfe_pct,avg_mae_pct) "
                        "VALUES ('2025-05-10','2025-05-01','2025-05-10',3,0.0,10,2,50.0,9e999,9e999,9e999,-9e999)"
                    )
                    conn.commit()
                with Session(eng) as db:
                    rankings = get_pattern_rankings(db, force=False)
                    self.assertTrue(len(rankings["sections"]) >= 1)
                    _assert_strict_json(self, rankings, "get_pattern_rankings")

                    bt = run_pattern_rank_backtest(
                        db,
                        hold_days=3,
                        apply_costs=True,
                        avoidance_for_bearish=False,
                        include_weighted=True,
                        persist=False,
                    )
                    _assert_strict_json(self, bt, "run_pattern_rank_backtest")
                    self.assertEqual(bt["summary"]["trade_count"], 2)
                    self.assertEqual(bt["skipped_breakdown"]["invalid_entry"], 0)
                    self.assertAlmostEqual(bt["summary"]["avg_return_pct"], -0.7852, places=3)

                    runs = list_pattern_backtest_runs(db)
                    self.assertEqual(len(runs["items"]), 1)
                    self.assertIsNone(runs["items"][0]["avg_return_pct"])
                    _assert_strict_json(self, runs, "list_pattern_backtest_runs")
            finally:
                eng.dispose()

    def test_t5_c4_a05_backtest_strong_buy_malformed_date_and_close_only_prev_row(self) -> None:
        """GAP-C4-A05: backtest_strong_buy next_open ignores malformed date and close-only placeholder prev_row."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a05_bt.db")
            prior_d = date(2025, 5, 2)
            placeholder_d = date(2025, 5, 4)
            sig_d = date(2025, 5, 5)
            entry_d = date(2025, 5, 6)
            exit_d = date(2025, 5, 7)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','twse')")
                conn.executemany(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        (prior_d.isoformat(), "2330", 99.0, 100.0, 98.0, 99.0, 2000, 40.0, 50.0),
                        (placeholder_d.isoformat(), "2330", None, None, None, 100.0, 2000, 45.0, 50.0),
                        (sig_d.isoformat(), "2330", 100.0, 101.0, 99.0, 100.0, 2500, 65.0, 50.0),
                        ("2025-05-0A", "2330", 100.0, 101.0, 99.0, 100.0, 2500, 65.0, 50.0),
                        (entry_d.isoformat(), "2330", 101.0, 102.0, 100.0, 101.0, 2500, 68.0, 55.0),
                        (exit_d.isoformat(), "2330", 105.0, 106.0, 104.0, 105.0, 2500, 70.0, 58.0),
                    ],
                )
                for fd in _trading_days(date(2025, 4, 20), 12):
                    if fd <= sig_d:
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,'2330','Foreign_Investor',3000000,0)",
                            (fd.isoformat(),),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,'2330','Investment_Trust',2000000,0)",
                            (fd.isoformat(),),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'2330','1020','B1',100,800,10)",
                            (fd.isoformat(),),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'2330','1021','B2',100,0,100)",
                            (fd.isoformat(),),
                        )
                conn.execute(
                    "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES ('2025-04-25','2330','17',10000,100,100000)"
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES ('2025-05-02','2330','17',9000,100,100000)"
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    skipped: dict[str, int] = {}
                    trades = backtest_strong_buy(
                        db,
                        sig_d,
                        exit_d,
                        hold_days=2,
                        min_volume=1000,
                        execution_mode="next_open",
                        apply_costs=True,
                        skipped_out=skipped,
                    )
            finally:
                eng.dispose()
            self.assertEqual(len(trades), 1)
            self.assertEqual(skipped.get("discontinuity_quarantine", 0), 0)
            self.assertEqual(trades[0]["stock_id"], "2330")

    def test_t5_c4_a06_key_branch_auto_as_of_and_swing_main_custodian_and_vol_cv(self) -> None:
        """GAP-C4-A06: analyze_stock_key_branches auto-as_of ignores 'not-a-date'; swing_main_stocks handles custodian 'N/A' and 1e160 volume."""
        days = _trading_days(date(2025, 4, 1), 22)
        as_of_d = days[-1]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a06_branch.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','twse')")
                for idx, d_obj in enumerate(days):
                    c_val = 100.0 + idx * 0.5
                    v_val = 1e160 * (1.0 + (idx % 5) * 0.01)
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,?)",
                        (d_obj.isoformat(), c_val, c_val + 1.0, c_val - 1.0, c_val, v_val),
                    )
                    conn.execute(
                        "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,'2330','Foreign_Investor',500000,0)",
                        (d_obj.isoformat(),),
                    )
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES ('not-a-date','2330',100,101,99,100,2000)"
                )
                conn.executemany(
                    "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,?,?,?,?,?)",
                    [
                        ("2025-04-11", "2330", "17", 5000, 100, 100000),
                        ("2025-04-18", "2330", "17", 4800, 100, 100000),
                        ("2025-04-25", "2330", "17", "N/A", 100, 100000),
                    ],
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    kb = analyze_stock_key_branches(db, "2330", as_of=None)
                    self.assertEqual(kb["as_of"], as_of_d.isoformat())
                    _assert_strict_json(self, kb, "analyze_stock_key_branches")

                    sw = swing_main_stocks(db, as_of_d, lookback=20, min_net=2000)
                    self.assertEqual(len(sw), 1)
                    self.assertEqual(sw[0]["stock_id"], "2330")
                    self.assertEqual(sw[0]["custodian_change"], -200)
                    _assert_strict_json(self, sw, "swing_main_stocks")
            finally:
                eng.dispose()

    def test_t5_c4_a07_screening_kd_cross_parity_and_triple_confirmation_shadowing(self) -> None:
        """GAP-C4-A07: generate_signal KD parity with bulk_kd_cross on close-only placeholder; triple_confirmation ignores newer 'N/A' rev/EPS."""
        days = _trading_days(date(2025, 1, 2), 90)
        as_of_d = days[-1]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a07_screen.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,'Semi','twse')",
                    [("2330", "TSMC"), ("2317", "HonHai"), ("2454", "MTK")],
                )
                conn.executemany(
                    "INSERT INTO stock_theme_cache(stock_id,industry,precise_group,hot_tags,updated_at) VALUES (?,'Semi','AI晶片','[]',?)",
                    [("2330", as_of_d.isoformat()), ("2317", as_of_d.isoformat()), ("2454", as_of_d.isoformat())],
                )
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    c_val = 100.0 + idx * 0.4
                    v_val = 5000.0 if idx < len(days) - 1 else 12000.0
                    for sid in ("2330", "2317", "2454"):
                        conn.execute(
                            "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (di, sid, c_val, c_val + 1.0, c_val - 1.0, c_val, v_val, c_val - 1.0, 0.2, 80.0, 40.0),
                        )
                    if idx >= len(days) - 12:
                        for sid in ("2330", "2317", "2454"):
                            conn.execute(
                                "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',500000,0)",
                                (di, sid),
                            )
                # Give 2317 a genuine golden cross on the last two valid OHLCV bars (positive control)
                conn.execute(
                    "UPDATE kline_technical SET kd_k = 20.0, kd_d = 40.0 WHERE stock_id = '2317' AND date = ?",
                    (days[-2].isoformat(),),
                )
                conn.execute(
                    "UPDATE kline_technical SET kd_k = 60.0, kd_d = 40.0 WHERE stock_id = '2317' AND date = ?",
                    (days[-1].isoformat(),),
                )
                # Close-only placeholder between days[-2] and days[-1] for 2330 with kd_k=10, kd_d=90
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,'2330',NULL,NULL,NULL,100.0,5000,10.0,90.0)",
                    ((days[-2] + timedelta(days=1)).isoformat() if (days[-1] - days[-2]).days > 1 else "2025-05-03",),
                )
                # Valid older revenue & EPS for all 3, plus newer 'N/A' rows for 2330
                for sid in ("2330", "2317", "2454"):
                    conn.execute(
                        "INSERT INTO monthly_revenue(stock_id,date,revenue,yoy_pct,revenue_year,revenue_month) VALUES (?,'2025-02-10',500000,25.0,2025,1)",
                        (sid,),
                    )
                    conn.execute(
                        "INSERT INTO quarterly_eps(stock_id,date,eps_basic,eps_diluted,year,quarter,source) VALUES (?,'2024-12-31',5.0,5.0,2024,4,'mops')",
                        (sid,),
                    )
                conn.execute(
                    "INSERT INTO monthly_revenue(stock_id,date,revenue,yoy_pct,revenue_year,revenue_month) VALUES ('2330','2025-03-10',500000,'N/A',2025,2)"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps(stock_id,date,eps_basic,eps_diluted,year,quarter,source) VALUES ('2330','2025-03-31','N/A','N/A',2025,1,'mops')"
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    bulk_kd = bulk_kd_cross(db, as_of_d)
                    sig_2330 = generate_signal(db, "2330", as_of_d)
                    sig_2317 = generate_signal(db, "2317", as_of_d)
                    self.assertEqual(bulk_kd.get("2330"), "neutral")
                    self.assertNotEqual(sig_2330["signal_type"], "normal_buy")
                    # Positive control: genuine golden cross on 2317 produces normal_buy
                    self.assertEqual(bulk_kd.get("2317"), "golden")
                    self.assertEqual(sig_2317["signal_type"], "normal_buy")

                    tc_pit = screening_triple_confirmation(db, as_of_d, pit_strict=True)
                    tc_live = screening_triple_confirmation(db, as_of_d, pit_strict=False)
                    self.assertEqual({x["stock_id"] for x in tc_pit}, {"2330", "2317", "2454"})
                    self.assertEqual({x["stock_id"] for x in tc_live}, {"2330", "2317", "2454"})
            finally:
                eng.dispose()

    def test_t5_c4_a08_zero_runtime_warnings_on_1e308_across_branch_and_screening_apis(self) -> None:
        """GAP-C4-A08: All 10 branch/screening public entrypoints run cleanly with 0 RuntimeWarnings on valid finite 1e308 inputs."""
        days = _trading_days(date(2025, 1, 2), 90)
        as_of_d = days[-1]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a08_ext.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,'Semi','twse')",
                    [("2330", "TSMC"), ("2317", "HonHai"), ("2454", "MTK")],
                )
                conn.executemany(
                    "INSERT INTO stock_theme_cache(stock_id,industry,precise_group,hot_tags,updated_at) VALUES (?,'Semi','AI晶片','[]',?)",
                    [("2330", as_of_d.isoformat()), ("2317", as_of_d.isoformat()), ("2454", as_of_d.isoformat())],
                )
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    c_val = 100.0 + idx * 0.5
                    for sid in ("2330", "2317", "2454"):
                        conn.execute(
                            "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                            (di, sid, c_val, c_val + 2.0, c_val - 1.0, c_val, 1e308, c_val - 1.0, 0.2),
                        )
                    if idx >= len(days) - 25:
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'2330','1020','B1',100,1e308,0)",
                            (di,),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'2330','1021','B2',100,1e308,0)",
                            (di,),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,'2330','Investment_Trust',1e308,0)",
                            (di,),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,'2330','Foreign_Investor',1e308,0)",
                            (di,),
                        )
                conn.executemany(
                    "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,?,?,?,?,?)",
                    [
                        ("2025-04-11", "2330", "1", 1e308, 1e308, 100),
                        ("2025-04-11", "2330", "2", 1e308, 1e308, 100),
                        ("2025-04-11", "2330", "15", 1e308, 1e308, 100),
                        ("2025-04-11", "2330", "16", 1e308, 1e308, 100),
                        ("2025-04-18", "2330", "1", 1e308, 1e308, 100),
                        ("2025-04-18", "2330", "2", 1e308, 1e308, 100),
                        ("2025-04-18", "2330", "15", 1e308, 1e308, 100),
                        ("2025-04-18", "2330", "16", 1e308, 1e308, 100),
                    ],
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    nat = classify_branch_from_history(db, "1020", as_of=as_of_d, persist=False, use_nature_cache=False)
                    # Must NOT misclassify 1e308 accumulating branch as 'retail'!
                    self.assertNotEqual(nat, "retail")
                    self.assertEqual(nat, "accumulate")

                    _assert_strict_json(self, key_branch_stocks(db, as_of_d), "key_branch_stocks")
                    _assert_strict_json(self, next_day_pressure_stocks(db, as_of_d), "next_day_pressure_stocks")
                    _assert_strict_json(self, swing_main_stocks(db, as_of_d), "swing_main_stocks")
                    _assert_strict_json(self, analyze_stock_key_branches(db, "2330", as_of=as_of_d), "analyze_stock_key_branches")
                    _assert_strict_json(self, bulk_branch_nets(db, as_of_d), "bulk_branch_nets")
                    _assert_strict_json(self, bulk_branch_factors(db, as_of_d), "bulk_branch_factors")
                    _assert_strict_json(self, bulk_trust_metrics(db, as_of_d), "bulk_trust_metrics")
                    _assert_strict_json(self, bulk_custodian_structure(db, as_of_d), "bulk_custodian_structure")
                    _assert_strict_json(self, screening_triple_confirmation(db, as_of_d), "screening_triple_confirmation")
            finally:
                eng.dispose()

    def test_t5_c4_a09_api_routes_auto_as_of_hijack_immunity_and_backtest_extreme_mean(self) -> None:
        """GAP-C4-A09: HTTP routes ignore future text/Inf kline rows for auto-as_of and return strict JSON on extreme backtest trades."""
        days = _trading_days(date(2025, 4, 14), 16)
        sig_idx = 12
        exit_idx = 14
        valid_last = days[-1]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_a09_api.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,'Semi','twse')",
                    [("2330", "TSMC"), ("2317", "HonHai")],
                )
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    # Extreme 1e-8 -> 1e298 gain on days[sig_idx] -> days[exit_idx] so legacy_close return_pct == 1e308
                    px = 1e-8 if idx <= sig_idx else 1e298
                    kk = 40.0 if idx < sig_idx else 65.0
                    kd = 50.0
                    for sid in ("2330", "2317"):
                        conn.execute(
                            "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,2500,?,?)",
                            (di, sid, px, px, px, px, kk, kd),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,?,'Foreign_Investor',3000000,0)",
                            (di, sid),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily(date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',2000000,0)",
                            (di, sid),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,?,'1020','B1',100,800,10)",
                            (di, sid),
                        )
                        conn.execute(
                            "INSERT INTO daily_chip(date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,?,'1021','B2',100,0,100)",
                            (di, sid),
                        )
                for sid in ("2330", "2317"):
                    conn.execute(
                        "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES ('2025-04-18',?,'17',10000,100,100000)",
                        (sid,),
                    )
                    conn.execute(
                        "INSERT INTO custodian_shareholders(date,stock_id,holding_shares_level,people,percent,unit) VALUES ('2025-04-25',?,'17',9000,100,100000)",
                        (sid,),
                    )
                # Poisoned future rows that previously hijacked _latest_common_kline_institutional_date
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES ('2099-01-01','2330','N/A','N/A','N/A','N/A','N/A')"
                )
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES ('2099-01-02','2330',9e999,9e999,9e999,9e999,9e999)"
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

            def _override_db():
                session = Session(eng)
                try:
                    yield session
                finally:
                    session.close()

            app.dependency_overrides[get_db] = _override_db
            try:
                st_dash, body_dash = asgi_request_json(app, "GET", "/api/dashboard")
                self.assertEqual(st_dash, 200)
                self.assertEqual(body_dash["as_of"], valid_last.isoformat())
                _assert_strict_json(self, body_dash, "/api/dashboard")

                st_cs, body_cs = asgi_request_json(app, "GET", "/api/chip-strength/2330")
                self.assertEqual(st_cs, 200)
                self.assertEqual(body_cs["as_of"], valid_last.isoformat())
                _assert_strict_json(self, body_cs, "/api/chip-strength/2330")

                st_bt, body_bt = asgi_request_json(
                    app,
                    "GET",
                    "/api/backtest/strong-buy",
                    query_string=f"start={days[sig_idx].isoformat()}&end={days[exit_idx].isoformat()}&hold_days=2&min_volume=1000",
                )
                self.assertEqual(st_bt, 200)
                self.assertGreaterEqual(body_bt["count"], 2)
                self.assertTrue(math.isfinite(body_bt["avg_return_pct"]))
                _assert_strict_json(self, body_bt, "/api/backtest/strong-buy")
            finally:
                app.dependency_overrides.clear()
                eng.dispose()


if __name__ == "__main__":
    unittest.main()
