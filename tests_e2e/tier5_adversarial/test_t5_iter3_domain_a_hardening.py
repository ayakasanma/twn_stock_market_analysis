"""Tier 5 Iteration 3 Adversarial E2E Tests — Domain A Hardening (GAP-C3-A01..A09).

Strictly opaque-box: imports and invokes ONLY documented public interfaces and CLIs.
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
import warnings

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.backtest import backtest_strong_buy
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import (
    daily_etf_changes,
    etf_holdings_diff,
    etf_overview,
    etf_recommendations,
    etf_top_holdings_ranking,
    stock_etf_exposure,
    stock_etf_reverse_lookup,
)
from backend.services.key_branch_analyzer import analyze_stock_key_branches
from backend.services.kline_read import aggregate_kline_bars, get_kline_series
from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.pattern_ranker import compute_pattern_rankings_pit, get_pattern_rankings
from backend.services.screening_bulk import bulk_custodian_change, bulk_custodian_structure
from backend.services.screening_engine import generate_signal, screening_triple_confirmation
from backend.services.strategy_lab import (
    build_kline_features,
    build_strategy_lab_payload,
    get_strategy_lab_snapshot,
    summarize_trades,
)
from backend.services.strategy_regression import (
    ForwardPriceIndex,
    StockPriceSeries,
    compute_equal_weight_benchmark,
    compute_horizon_metrics,
    compute_market_view_history,
    run_full_strategy_regression,
)
from backend.services.valuation_engine import (
    build_monthly_pe,
    evaluate_valuation_pit,
    get_valuation,
    rebuild_valuation_snapshot,
    valuation_detail_index,
)
from backend.services.valuation_inputs import catalyst_scenarios, latest_capital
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


class TestTier5Iter3DomainAHardening(unittest.TestCase):
    def test_t5_c3_a01_kline_read_and_pattern_ranker_poisoned_sqlite(self) -> None:
        """GAP-C3-A01: kline_read & pattern_ranker reject text/Inf OHLCV, limit<=0, global_indicator_kline, and poisoned cache."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a01.db")
            days = _trading_days(date(2025, 10, 1), 60)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi'), ('2881', 'Fubon', 'Finance')"
                )
                for idx, d in enumerate(days):
                    px = 100.0 + idx * 0.5
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, ma20) VALUES (?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", px, px + 2.0, px - 1.0, px + 1.0, 2000, 55.0, px),
                    )
                    if idx == len(days) - 2:
                        # In-window dirty OHLCV row on 2881 so compute_pattern_rankings_pit processes a dirty stock
                        conn.execute(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, ma20) VALUES (?,?,?,?,?,?,?,?,?)",
                            (d.isoformat(), "2881", "N/A", "N/A", px - 1.0, 1e999, "N/A", 50.0, px),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, ma20) VALUES (?,?,?,?,?,?,?,?,?)",
                            (d.isoformat(), "2881", px, px + 2.0, px - 1.0, px + 1.0, 2500, 55.0, px),
                        )
                # Poisoned future rows: text 'N/A' and +Inf
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, ma20) VALUES ('2099-01-01','2330','N/A','N/A','N/A','N/A','N/A','N/A',1e999)"
                )
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, ma20) VALUES ('2099-01-02','2330',1e999,1e999,1e999,1e999,1e999,1e999,1e999)"
                )
                # Poisoned indicator on a valid bar
                conn.execute(
                    "UPDATE kline_technical SET kd_k = 'N/A', ma20 = 1e999 WHERE stock_id='2330' AND date=?",
                    (days[-1].isoformat(),),
                )
                # Global indicator kline (lowercase 'sox') with 1 valid bar and 1 text-volume poisoned bar
                conn.execute(
                    "INSERT INTO global_indicator_kline(symbol, date, name, market, currency, open, high, low, close, volume) VALUES "
                    "('sox', '2025-12-20', 'SOX', 'US', 'USD', 100.0, 102.0, 99.0, 101.0, 5000.0),"
                    "('sox', '2025-12-21', 'SOX', 'US', 'USD', 101.0, 103.0, 100.0, 102.0, 'N/A')"
                )
                conn.commit()

            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                daily = get_kline_series(db, "2330", limit=5, tf="D")
                self.assertEqual(len(daily), 5)
                self.assertEqual(daily[-1]["date"], days[-1].isoformat())
                self.assertIsNone(daily[-1]["kd_k"])
                self.assertIsNone(daily[-1]["ma20"])
                _assert_strict_json(self, daily, "kline_daily")

                dirty_d = get_kline_series(db, "2881", limit=100, tf="D")
                self.assertEqual(len(dirty_d), 59)
                dirty_w = get_kline_series(db, "2881", limit=100, tf="W")
                self.assertGreater(len(dirty_w), 0)
                _assert_strict_json(self, dirty_d, "kline_2881_d")
                _assert_strict_json(self, dirty_w, "kline_2881_w")

                sox = get_kline_series(db, "sox", limit=10, tf="D")
                self.assertEqual(len(sox), 1)
                self.assertEqual(sox[0]["date"], "2025-12-20")
                _assert_strict_json(self, sox, "kline_sox")

                weekly = get_kline_series(db, "2330", limit=4, tf="W")
                self.assertGreater(len(weekly), 0)
                _assert_strict_json(self, weekly, "kline_weekly")

                # limit <= 0 must return [] across all timeframes
                for tf_val in ("D", "W", "M"):
                    self.assertEqual(get_kline_series(db, "2330", limit=0, tf=tf_val), [])
                    self.assertEqual(get_kline_series(db, "2330", limit=-3, tf=tf_val), [])

                # Mixed dirty bars into aggregate_kline_bars must not crash
                agg_dirty = aggregate_kline_bars(
                    [
                        {"date": "2026-04-06", "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 1000},
                        {"date": "2026-04-07", "open": "N/A", "high": "N/A", "low": "N/A", "close": "N/A", "volume": "N/A"},
                        {"date": "bad-date", "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 1000},
                    ],
                    "W",
                )
                self.assertEqual(len(agg_dirty), 1)
                _assert_strict_json(self, agg_dirty, "agg_dirty")

                # Poisoned pattern_rank_cache must not crash get_pattern_rankings or hijack as_of
                pit = compute_pattern_rankings_pit(db, days[-1])
                self.assertEqual(pit["as_of"], days[-1].isoformat())
                _assert_strict_json(self, pit, "pattern_pit")

                pit_auto = compute_pattern_rankings_pit(db, as_of=None)
                self.assertEqual(pit_auto["as_of"], days[-1].isoformat())
                _assert_strict_json(self, pit_auto, "pattern_pit_auto")

                live = get_pattern_rankings(db, force=False, top_n=10, min_volume=100)
                self.assertEqual(live["as_of"], days[-1].isoformat())
                db.execute(
                    text(
                        """
                        INSERT INTO pattern_rank_cache(as_of, timeframe, direction, pattern_id, rank_no, stock_id, name, confidence, score, volume, pattern_json)
                        VALUES (:d, 'D', 'bullish', 'cup', 1, '2330', 'TSMC', 'N/A', 1e999, 'N/A', '{}')
                        """
                    ),
                    {"d": days[-1].isoformat()},
                )
                db.commit()
                live_after = get_pattern_rankings(db, force=False, top_n=10, min_volume=0)
                self.assertEqual(live_after["as_of"], days[-1].isoformat())
                _assert_strict_json(self, live_after, "pattern_live_poisoned_cache")

    def test_t5_c3_a02_strategy_lab_extreme_trades_and_poisoned_snapshot(self) -> None:
        """GAP-C3-A02: summarize_trades scale-invariant Petersen t-stat, wipeout & normal MDD, and auto-as_of immunity."""
        trades_df = pd.DataFrame(
            {
                "return_pct": [1e200, 2e200, 3e200, 4e200],
                "exit_date": ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"],
                "year": [2025, 2025, 2025, 2025],
            }
        )
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            summary = summarize_trades(trades_df)
        self.assertEqual(len(w_rec), 0)
        self.assertIsNotNone(summary["daily_t_stat"])
        self.assertAlmostEqual(summary["daily_t_stat"], math.sqrt(15.0), places=2)
        self.assertEqual(summary["max_drawdown_pct"], 0.0)
        self.assertEqual(summary["sleeve_max_drawdown_pct"], 0.0)
        _assert_strict_json(self, summary, "extreme_summary")

        wipeout_df = pd.DataFrame(
            {
                "return_pct": [1e200, 1e200, -100.0],
                "exit_date": ["2025-01-02", "2025-01-03", "2025-01-06"],
                "year": [2025, 2025, 2025],
            }
        )
        with warnings.catch_warnings(record=True) as w_wipe:
            warnings.simplefilter("always", RuntimeWarning)
            w_summary = summarize_trades(wipeout_df)
        self.assertEqual(len(w_wipe), 0)
        self.assertEqual(w_summary["max_drawdown_pct"], -100.0)
        self.assertEqual(w_summary["sleeve_max_drawdown_pct"], -100.0)
        _assert_strict_json(self, w_summary, "wipeout_summary")

        # Positive control: normal drawdown calculation
        norm_df = pd.DataFrame(
            {
                "return_pct": [10.0, -20.0, 5.0],
                "exit_date": ["2025-01-02", "2025-01-03", "2025-01-06"],
                "year": [2025, 2025, 2025],
            }
        )
        n_summary = summarize_trades(norm_df)
        self.assertEqual(n_summary["max_drawdown_pct"], -20.0)
        self.assertEqual(n_summary["sleeve_max_drawdown_pct"], -20.0)

        # Poisoned future kline_technical & Inf institutional_daily must not hijack build_strategy_lab_payload / snapshot
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a02.db")
            days = _trading_days(date(2025, 1, 2), 90)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', 'TSMC', 'Semi')")
                for idx, d in enumerate(days):
                    px = 100.0 + idx * 0.2
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", px, px + 1.0, px - 1.0, px + 0.5, 3000),
                    )
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2099-01-01','2330','N/A','N/A','N/A','N/A','N/A')"
                )
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2099-02-02','2330',1e999,1e999,1e999,1e999,1e999)"
                )
                conn.execute(
                    "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (?, '2330', 'Foreign_Investor', 1e999, 0)",
                    (days[-1].isoformat(),),
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                payload = build_strategy_lab_payload(db, as_of=None)
                self.assertEqual(payload["status"], "ready")
                self.assertEqual(payload["as_of"], days[-1].isoformat())
                _assert_strict_json(self, payload, "strategy_lab_payload")
                snap = get_strategy_lab_snapshot(db, force=True)
                self.assertEqual(snap["status"], "ready")
                self.assertEqual(snap["as_of"], days[-1].isoformat())
                _assert_strict_json(self, snap, "strategy_lab_snapshot")

    def test_t5_c3_a03_etf_loader_hardened_against_text_inf_and_weight_hijack(self) -> None:
        """GAP-C3-A03: All ETF public APIs handle text/Inf shares & weights, market_as_of hijack, and ranking order."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a03.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO etf_basic(etf_id, name, issuer, is_active) VALUES ('0050', 'TW50', 'Yuanta', 1)")
                conn.execute("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi'),('2317','HonHai','Elec'),('2454','MTK','Semi')")
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-04-10','2330',100,102,99,101,5000),('2026-04-10','2317',50,51,49,50,5000),('2026-04-10','2454',80,82,79,81,5000)"
                )
                # Poisoned future kline
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2099-01-01','2330','N/A','N/A','N/A','N/A','N/A')"
                )
                # Two ETF snapshot dates with poisoned rows
                conn.execute(
                    "INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES "
                    "('2026-04-09','0050','2330','TSMC',30.0,1000),"
                    "('2026-04-09','0050','2317','HonHai','N/A','N/A'),"
                    "('2026-04-09','0050','2454','MTK',1e999,1e999),"
                    "('2026-04-10','0050','2330','TSMC',30.0,2000),"
                    "('2026-04-10','0050','2317','HonHai','N/A','N/A'),"
                    "('2026-04-10','0050','2454','MTK',1e999,1e999)"
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                diff = etf_holdings_diff(db, "0050", as_of="2026-04-10")
                _assert_strict_json(self, diff, "etf_holdings_diff")
                ov = etf_overview(db)
                self.assertEqual(len(ov), 1)
                _assert_strict_json(self, ov, "etf_overview")
                rev = stock_etf_reverse_lookup(db, "2317")
                _assert_strict_json(self, rev, "stock_etf_reverse_lookup")
                exp = stock_etf_exposure(db, "2454")
                self.assertEqual(exp["holder_count"], 1)
                _assert_strict_json(self, exp, "stock_etf_exposure")
                chg = daily_etf_changes(db, as_of="2026-04-10", only_active=True)
                _assert_strict_json(self, chg, "daily_etf_changes")

                top = etf_top_holdings_ranking(db, only_active=True, limit=10)
                _assert_strict_json(self, top, "etf_top_holdings_ranking")
                self.assertEqual(top["items"][0]["stock_id"], "2330")
                self.assertEqual(top["items"][0]["total_weight_pct"], 30.0)

                recs = etf_recommendations(
                    db,
                    strategy_decisions={
                        "2330": {"market_view": {"stance": "bullish", "score": 1e308}},
                        "2317": {"market_view": {"stance": "bullish", "score": 1e308}},
                    },
                )
                self.assertEqual(recs["as_of"], "2026-04-10")
                self.assertEqual(recs["items"][0]["freshness"], "current")
                self.assertEqual(recs["items"][0]["top10_weight_pct"], 30.0)
                self.assertEqual(recs["items"][0]["top_holdings"][0]["stock_id"], "2330")
                _assert_strict_json(self, recs, "etf_recommendations")

    def test_t5_c3_a04_valuation_engine_and_inputs_hardened(self) -> None:
        """GAP-C3-A04: valuation engine & inputs reject text/Inf, close-only placeholders, extreme PE/price, and fair_price midpoint overflow."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a04.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi')")
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES "
                    "('2026-04-10','2330',100,102,99,101,1000),"
                    "('2026-04-11','2330',NULL,NULL,NULL,999,1000)"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES "
                    "('2330','2025-03-31',1.25,2025,1),"
                    "('2330','2025-06-30',1.25,2025,2),"
                    "('2330','2025-09-30',1.25,2025,3),"
                    "('2330','2025-12-31',1.25,2025,4),"
                    "('2330','2026-03-31',1e999,'N/A','N/A')"
                )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot(stock_id, date, issued_common_shares, diluted_shares, source_name, source_url, updated_at) VALUES ('2330','2026-04-01','N/A','N/A','test','https://example.test','2026-04-01T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO catalyst_scenario(scenario_id, stock_id, title, review_status, published_at, diluted_shares, asp, fx_rate, attribution_ratio, net_margin, units_low, units_base, units_high, updated_at) VALUES "
                    "('sc1','2330','AI','approved','2026-04-01','N/A',1e200,1e200,1.0,1.0,1e100,'N/A',1e100,'2026-04-01T00:00:00Z')"
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                self.assertIsNone(latest_capital(db, "2330"))
                scens = catalyst_scenarios(db, "2330")
                self.assertEqual(len(scens), 1)
                _assert_strict_json(self, scens, "catalyst_scenarios")

                idx = valuation_detail_index(db, quarters=8)
                _assert_strict_json(self, idx, "valuation_detail_index")
                self.assertEqual(len(idx["items"][0]["recent_quarters"]), 4)

                build_monthly_pe(db, years=5)
                close_avg = db.execute(
                    text("SELECT close_avg FROM monthly_pe WHERE stock_id='2330' AND ym='2026-04'")
                ).scalar_one()
                self.assertEqual(close_avg, 101.0)
                rebuild_valuation_snapshot(db, as_of=date(2026, 4, 15))
                val_live = get_valuation(db, "2330")
                self.assertEqual(val_live["snapshot"]["current_close"], 101.0)
                _assert_strict_json(self, val_live, "get_valuation")

                # Positive control: normal 101.0 / 5.0 yields forward_pe == 20.2
                pit_ok = evaluate_valuation_pit(db, date(2026, 4, 15), stock_ids=["2330"])
                self.assertEqual(pit_ok["2330"]["forward_pe"], 20.2)

                # Extreme close / tiny EPS must not leak Inf into evaluate_valuation_pit or valuation_snapshot
                db.execute(
                    text("UPDATE kline_technical SET close = 1e308, open = 1e308, high = 1e308, low = 1e308 WHERE stock_id='2330' AND date='2026-04-10'")
                )
                db.execute(
                    text("UPDATE quarterly_eps SET eps_basic = 1e-10 WHERE stock_id='2330' AND year = 2025")
                )
                db.commit()
                pit = evaluate_valuation_pit(db, date(2026, 4, 15), stock_ids=["2330"])
                self.assertIsNone(pit["2330"]["forward_pe"])
                _assert_strict_json(self, pit, "evaluate_valuation_pit")

                rebuild_valuation_snapshot(db, as_of=date(2026, 4, 15))
                val_ext = get_valuation(db, "2330")
                self.assertIsNone(val_ext["snapshot"]["current_pe"])
                _assert_strict_json(self, val_ext, "get_valuation_extreme")

            # Compact in-memory 25-month PE fallback (empty monthly_pe table) + fair_price midpoint overflow check
            im_path = create_empty_schema_db(tmp, filename="a04_im.db")
            with closing(sqlite3.connect(im_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi'),('2317','HonHai','Elec')"
                )
                for y in (2022, 2023, 2024, 2025):
                    for q, md in ((1, "03-31"), (2, "06-30"), (3, "09-30"), (4, "12-31")):
                        conn.execute(
                            "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES (?,?,?,?,?)",
                            ("2330", f"{y}-{md}", 1.25, y, q),
                        )
                        conn.execute(
                            "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES (?,?,?,?,?)",
                            ("2317", f"{y}-{md}", 2.5e306, y, q),
                        )
                prices_2330 = [90.0] * 8 + [100.0] * 9 + [110.0] * 8
                prices_2317 = [1.1e308] * 8 + [1.2e308] * 9 + [1.3e308] * 8
                for m_idx in range(25):
                    total_m = 2024 * 12 + 2 + m_idx  # 2024-03 .. 2026-03 (all < 2026-04)
                    yy, mm = divmod(total_m, 12)
                    mm += 1
                    p30 = prices_2330[m_idx]
                    p17 = prices_2317[m_idx]
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (f"{yy:04d}-{mm:02d}-15", "2330", p30, p30 + 2.0, p30 - 1.0, p30, 1000),
                    )
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (f"{yy:04d}-{mm:02d}-16", "2330", None, None, None, 999.0, 1000),
                    )
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (f"{yy:04d}-{mm:02d}-15", "2317", p17, p17, p17, p17, 1000),
                    )
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES "
                    "('2026-04-10', '2330', 100.0, 102.0, 99.0, 100.0, 1000),"
                    "('2026-04-10', '2317', 1.2e308, 1.2e308, 1.2e308, 1.2e308, 1000)"
                )
                conn.commit()
            im_engine = create_engine(f"sqlite:///{im_path}")
            with Session(im_engine) as db_im:
                pit_im = evaluate_valuation_pit(db_im, date(2026, 4, 15), stock_ids=["2330", "2317"])
                self.assertGreaterEqual(pit_im["2330"]["months_covered"], 24)
                self.assertEqual(pit_im["2330"]["status"], "ok_own_pe")
                self.assertEqual(pit_im["2330"]["fair_price"], 100.0)
                self.assertEqual(pit_im["2317"]["status"], "ok_own_pe")
                self.assertIsNotNone(pit_im["2317"]["fair_price"])
                self.assertTrue(math.isfinite(pit_im["2317"]["fair_price"]))
                self.assertTrue(math.isclose(pit_im["2317"]["fair_price"], 1.2e308, rel_tol=1e-6))
                _assert_strict_json(self, pit_im, "evaluate_valuation_pit_in_memory")

    def test_t5_c3_a05_screening_engine_and_bulk_hardened(self) -> None:
        """GAP-C3-A05: generate_signal, screening_triple_confirmation (non-empty), and bulk custodian loaders fail closed."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a05.db")
            days = _trading_days(date(2025, 11, 3), 90)
            real_last = days[-1]
            ph_day = real_last + timedelta(days=1)
            while ph_day.weekday() >= 5:
                ph_day += timedelta(days=1)
            sids = ("2330", "2382", "3231")
            with closing(sqlite3.connect(db_path)) as conn:
                for sid in (*sids, "2331"):
                    conn.execute(
                        "INSERT INTO stock_basic(stock_id, name, industry) VALUES (?, ?, 'Semi')",
                        (sid, f"Co{sid}"),
                    )
                for sid in sids:
                    for idx, d in enumerate(days):
                        if idx < 87:
                            px, vol = 100.0, 2000
                        else:
                            px, vol = 108.0 + (idx - 87) * 2.0, 4000
                        conn.execute(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                            (d.isoformat(), sid, px - 1.0, px + 1.0, px - 2.0, px, vol, 100.0, 0.5),
                        )
                    for d in days[-10:-3]:
                        conn.execute(
                            "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (?,?,?,?,?)",
                            (d.isoformat(), sid, "Investment_Trust", 10000, 50000),
                        )
                    for d in days[-3:]:
                        conn.execute(
                            "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (?,?,?,?,?)",
                            (d.isoformat(), sid, "Investment_Trust", 500000, 10000),
                        )
                    conn.execute(
                        "INSERT INTO monthly_revenue(stock_id, date, revenue, yoy_pct, revenue_year, revenue_month) VALUES (?,'2026-01-10',100000,25.0,2025,12)",
                        (sid,),
                    )
                    conn.execute(
                        "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES (?,'2025-12-31',5.0,2025,4)",
                        (sid,),
                    )
                # Future close-only placeholder bar on ph_day
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,'2330',NULL,NULL,NULL,200.0,5000)",
                    (ph_day.isoformat(),),
                )
                # Extreme finite bar on 2331
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,'2331',1.7e308,1.7e308,1.7e308,1.7e308,2000)",
                    (real_last.isoformat(),),
                )
                # Custodian rows: extreme percent delta + valid people delta (-10), Inf row excluded before ROW_NUMBER, extreme delta on 2331
                conn.execute(
                    "INSERT INTO custodian_shareholders(stock_id, date, holding_shares_level, people, percent, unit) VALUES "
                    "('2330','2026-02-01','1',100,-1e308,1000),"
                    "('2330','2026-02-08','1',90,1e308,1000),"
                    "('2330','2026-02-01','17',5000,100,100000),"
                    "('2330','2026-02-08','17',4500,100,100000),"
                    "('2330','2026-02-10','17',1e999,100,100000),"
                    "('2331','2026-02-01','17',-1e308,100,100000),"
                    "('2331','2026-02-08','17',1e308,100,100000)"
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                gmap = {sid: "AI伺服器" for sid in sids}
                tc_explicit = screening_triple_confirmation(db, as_of=real_last, group_map=gmap)
                tc_auto = screening_triple_confirmation(db, as_of=None, group_map=gmap)
                self.assertEqual(len(tc_explicit), 3)
                self.assertEqual(len(tc_auto), len(tc_explicit))
                self.assertGreater(len(tc_auto), 0)
                _assert_strict_json(self, tc_auto, "triple_confirmation")

                sig_ph = generate_signal(db, "2330", ph_day, seven_result={"stock_id": "2330", "count_bull": 6, "count_bear": 0})
                self.assertIsNone(sig_ph["close"])
                self.assertEqual(sig_ph["signal_type"], "neutral")

                sig_ext = generate_signal(db, "2331", real_last, seven_result={"stock_id": "2331", "count_bull": 6, "count_bear": 0})
                self.assertEqual(sig_ext["signal_type"], "strong_buy")
                self.assertIsNone(sig_ext["target_price"])
                self.assertIsNotNone(sig_ext["stop_loss_price"])
                _assert_strict_json(self, sig_ext, "generate_signal_extreme")

                sig_ok = generate_signal(db, "2330", real_last, seven_result={"stock_id": "2330", "count_bull": 6, "count_bear": 0})
                self.assertEqual(sig_ok["signal_type"], "strong_buy")
                self.assertIsNotNone(sig_ok["target_price"])
                self.assertGreater(sig_ok["target_price"], sig_ok["close"])

                cs = bulk_custodian_structure(db, date(2026, 2, 10))
                self.assertIsNone(cs["2330"]["small_percent_change"])
                self.assertEqual(cs["2330"]["small_people_change"], -10)
                _assert_strict_json(self, cs, "custodian_structure")

                cc = bulk_custodian_change(db, date(2026, 2, 10))
                self.assertEqual(cc["2330"]["people"], 4500)
                self.assertEqual(cc["2330"]["delta"], -500.0)
                self.assertIsNone(cc["2331"]["delta"])
                _assert_strict_json(self, cc, "custodian_change")

    def test_t5_c3_a06_entry_signal_extreme_finite_ohlcv_and_strategy_stop(self) -> None:
        """GAP-C3-A06: build_entry_signals covers extreme ratios, fallback ma20, non-vetoed extreme stop tranches, and positive control."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a06.db")
            days = _trading_days(date(2026, 2, 2), 25)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES "
                    "('2330','TSMC','Semi'),('2317','HonHai','Elec'),('2454','MTK','Semi'),('2881','Fubon','Finance')"
                )
                for idx, d in enumerate(days):
                    # 2330: 1e-10 -> 1e308 jump with ma20=1e-10 -> overflowing day_chg_pct & ma20_gap_pct
                    p1 = 1e-10 if idx < 24 else 1e308
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20) VALUES (?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", p1, p1, p1, p1, 2000, 1e-10),
                    )
                    # 2317: 25 bars of 1e308 with ma20=NULL -> exercises overflow-safe fallback ma20
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20) VALUES (?,?,?,?,?,?,?,NULL)",
                        (d.isoformat(), "2317", 1e308, 1e308, 1e308, 1e308, 2000),
                    )
                    # 2454: 25 bars of 1.5e308 with wait_pullback + stop=1.797e308 (not vetoed!) -> 3 finite tranches
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2454", 1.5e308, 1.5e308, 1.5e308, 1.5e308, 2000, 1.5e308, 0.5),
                    )
                    # 2881: normal positive control
                    p4 = 100.0 + idx * 0.2
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2881", p4, p4 + 1.0, p4 - 1.0, p4, 2000, 102.0, 0.5),
                    )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                out = build_entry_signals(
                    db,
                    as_of=days[-1],
                    stock_ids=["2330", "2317", "2454", "2881"],
                    valuation_map={
                        "2454": {"status": "ok_own_pe", "tier": "便宜"},
                        "2881": {"status": "ok_own_pe", "tier": "便宜"},
                    },
                    strategy_decisions={
                        "2454": {
                            "decision": "wait_pullback",
                            "entry": {"range": [1.5e308, 1.6e308]},
                            "exit": {"stop": 1.797e308, "targets": [float("inf")]},
                        },
                        "2881": {
                            "decision": "buy_on_confirmation",
                            "entry": {"range": [101.0, 104.0]},
                            "exit": {"stop": 96.0, "targets": [115.0]},
                        },
                    },
                )
                self.assertEqual(len(out["items"]), 4)
                by_sid = {it["stock_id"]: it for it in out["items"]}

                self.assertIsNone(by_sid["2330"]["day_chg_pct"])
                self.assertIsNone(by_sid["2330"]["ma20_gap_pct"])

                self.assertIsNotNone(by_sid["2317"]["ma20"])
                self.assertTrue(math.isfinite(by_sid["2317"]["ma20"]))
                self.assertEqual(by_sid["2317"]["ma20"], 1e308)

                tr2454 = by_sid["2454"]["entry_plan"]["tranches"]
                self.assertEqual(len(tr2454), 3)
                for tr in tr2454:
                    self.assertTrue(math.isfinite(tr["limit_price"]))
                    self.assertEqual(tr["limit_price"], round(1.797e308, 2))
                self.assertEqual(by_sid["2454"]["exit_plan"]["targets"], [])

                tr2881 = by_sid["2881"]["entry_plan"]["tranches"]
                self.assertEqual(len(tr2881), 3)
                self.assertEqual([tr["limit_price"] for tr in tr2881], [104.0, 101.0, 98.98])
                self.assertIsNotNone(by_sid["2881"]["day_chg_pct"])
                self.assertIsNotNone(by_sid["2881"]["ma20_gap_pct"])
                _assert_strict_json(self, out, "entry_signals_extreme")

    def test_t5_c3_a07_key_branch_analyzer_extreme_finite_volumes(self) -> None:
        """GAP-C3-A07 (VIOL-3): analyze_stock_key_branches executes _overnight_flip_rate & _evaluate_branch_events on real branches."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a07.db")
            days = _trading_days(date(2026, 1, 5), 30)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES "
                    "('2330','TSMC','Semi'),('2317','HonHai','Elec'),('2454','MTK','Semi')"
                )
                for idx, d in enumerate(days):
                    px1 = 100.0 + idx
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", px1, px1 + 1.0, px1 - 1.0, px1, 5000),
                    )
                    px2 = 1e-5 if idx == 6 else (1e302 if idx in (11, 16) else 100.0 + idx * 0.5)
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2317", px2, px2, px2, px2, 5000),
                    )
                    px3 = 100.0 + idx * 2.0
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2454", px3, px3 + 1.0, px3 - 1.0, px3, 5000),
                    )
                # 2330: 4 consecutive trading days with total_net = +1e308 (>= 1) while raw flip/buy sums overflow float64
                conn.execute(
                    "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES "
                    "(?, '2330', '9A00', 'BrokerA', 100.0, 1e308, 0.0),"
                    "(?, '2330', '9A00', 'BrokerA', 101.0, 1e308, 1e308),"
                    "(?, '2330', '9A00', 'BrokerA', 102.0, 0.0, 1e308),"
                    "(?, '2330', '9A00', 'BrokerA', 103.0, 1e308, 0.0)",
                    (days[10].isoformat(), days[11].isoformat(), days[12].isoformat(), days[13].isoformat()),
                )
                # 2317: significant buy on days[5] -> forward return r=1e307 on T+5 and T+10 (edge*100 overflows -> None)
                conn.execute(
                    "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES "
                    "(?, '2317', '9B00', 'BrokerB', 100.0, 1000.0, 0.0)",
                    (days[5].isoformat(),),
                )
                # 2454: positive control normal rising stock
                conn.execute(
                    "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES "
                    "(?, '2454', '9C00', 'BrokerC', 110.0, 500.0, 0.0)",
                    (days[5].isoformat(),),
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                with warnings.catch_warnings(record=True) as w_rec:
                    warnings.simplefilter("always", RuntimeWarning)
                    res_flip = analyze_stock_key_branches(db, "2330", as_of=days[-1], use_nature_cache=False)
                    res_edge = analyze_stock_key_branches(db, "2317", as_of=days[-1], use_nature_cache=False)
                    res_pos = analyze_stock_key_branches(db, "2454", as_of=days[-1], use_nature_cache=False)
                self.assertEqual(len(w_rec), 0)

                self.assertEqual(res_flip["branches_total"], 1)
                b_flip = res_flip["branches"][0]
                self.assertEqual(b_flip["securities_trader_id"], "9A00")
                self.assertEqual(b_flip["overnight_flip_samples"], 2)
                self.assertEqual(b_flip["overnight_flip_rate"], 1.0)
                _assert_strict_json(self, res_flip, "key_branch_flip_overflow")

                self.assertGreaterEqual(res_edge["branches_total"], 1)
                b_edge = res_edge["branches"][0]
                self.assertEqual(b_edge["samples_t5"], 1)
                self.assertEqual(b_edge["samples_t10"], 1)
                self.assertIsNone(b_edge["edge_t5"])
                self.assertIsNone(b_edge["edge_t10"])
                _assert_strict_json(self, res_edge, "key_branch_edge_overflow")

                self.assertEqual(res_pos["branches_total"], 1)
                b_pos = res_pos["branches"][0]
                self.assertEqual(b_pos["samples_t5"], 1)
                self.assertIsNotNone(b_pos["edge_t5"])
                self.assertGreater(b_pos["edge_t5"], 0.0)
                self.assertIsNotNone(b_pos["edge_t10"])
                self.assertGreater(b_pos["edge_t10"], 0.0)
                _assert_strict_json(self, res_pos, "key_branch_positive_control")

    def test_t5_c3_a08_pattern_backtester_and_backtest_strong_buy_hardened(self) -> None:
        """GAP-C3-A08: pattern_backtester preserves valid rows while dropping text/Inf, and backtest_strong_buy executes despite phantom calendar dates."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a08.db")
            days = _trading_days(date(2026, 3, 2), 12)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi'),('9999','Phantom','Other')"
                )
                for idx, d in enumerate(days):
                    px = 100.0 + idx
                    kd_k = 40.0 if idx == 2 else (60.0 if idx == 3 else 50.0)
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, kd_k, kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", px, px + 2.0, px - 1.0, px + 1.0, 2000, kd_k, 50.0),
                    )
                for idx in (1, 2, 3):
                    conn.execute(
                        "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES "
                        "(?, '2330', 'Foreign_Investor', 300000, 50000),"
                        "(?, '2330', 'Investment_Trust', 200000, 20000)",
                        (days[idx].isoformat(), days[idx].isoformat()),
                    )
                conn.execute(
                    "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES "
                    "(?, '2330', '9200', 'BrokerBuy', 104.0, 600.0, 0.0),"
                    "(?, '2330', '9600', 'BrokerSell', 104.0, 0.0, 100.0)",
                    (days[3].isoformat(), days[3].isoformat()),
                )
                # Two phantom calendar dates on unrelated 9999 right between entry_date (2026-03-06) and sell_date (2026-03-09)
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES "
                    "('2026-03-07','9999','N/A','N/A','N/A','N/A','N/A'),"
                    "('2026-03-08','9999',NULL,NULL,NULL,100.0,2000)"
                )
                # pattern_rank_history: poisoned text/Inf rows plus 1 valid positive-control row
                conn.execute(
                    "INSERT INTO pattern_rank_history(as_of, timeframe, direction, pattern_id, rank_no, stock_id, name, confidence, score, close_price, pattern_json) VALUES "
                    "(?, 'D', 'bullish', 'cup', 1, '2330', 'TSMC', 'N/A', 'N/A', 100.0, '{}'),"
                    "(?, 'D', 'bullish', 'flag', 1, '2330', 'TSMC', 1e999, 1e999, 100.0, '{}'),"
                    "(?, 'D', 'bullish', 'breakout', 1, '2330', 'TSMC', 0.85, 85.0, 101.0, '{}')",
                    (days[0].isoformat(), days[0].isoformat(), days[0].isoformat()),
                )
                conn.commit()
            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                bt = run_pattern_rank_backtest(db, hold_days=2, include_weighted=True, apply_costs=True)
                self.assertEqual(bt["source_rows"], 1)
                self.assertEqual(bt["summary"]["trade_count"], 1)
                _assert_strict_json(self, bt, "pattern_backtest_poisoned")

                skipped: dict[str, int] = {}
                sb = backtest_strong_buy(
                    db,
                    start_date=days[0],
                    end_date=days[-1],
                    hold_days=2,
                    execution_mode="next_open",
                    apply_costs=True,
                    skipped_out=skipped,
                )
                self.assertGreaterEqual(len(sb), 1)
                self.assertEqual(skipped["insufficient_future"], 0)
                self.assertEqual(skipped["invalid_entry"], 0)
                self.assertEqual(sb[0]["signal_date"], days[3].isoformat())
                self.assertEqual(sb[0]["sell_date"], days[5].isoformat())
                _assert_strict_json(self, sb, "backtest_strong_buy")

    def test_t5_c3_a09_strategy_regression_benchmark_wipeout_and_extreme_volume(self) -> None:
        """GAP-C3-A09: benchmark isolation, wipeout & normal MDD, extreme volume market_view, and unavailable text fundamentals."""
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            hm = compute_horizon_metrics(
                [1e200, 1e200, -100.0],
                [1e200, 1e200, -100.0],
                exit_dates=["2025-01-02", "2025-01-03", "2025-01-06"],
                signal_dates=["2025-01-01", "2025-01-02", "2025-01-03"],
                benchmark_values=[1e308, 1e308, 1e308],
                close_to_close_pct=[1e308, 1e308, 1e308],
                overnight_gap_pct=[1e308, 1e308, 1e308],
                include_1d_decomp=True,
                strategy_direction="long",
                horizon_days=1.0,
            )
            hm_norm = compute_horizon_metrics(
                [10.0, -20.0, 5.0],
                [10.0, -20.0, 5.0],
                exit_dates=["2025-01-02", "2025-01-03", "2025-01-06"],
                signal_dates=["2025-01-01", "2025-01-02", "2025-01-03"],
                strategy_direction="long",
                horizon_days=1.0,
            )
        self.assertEqual(len(w_rec), 0)
        self.assertEqual(hm["sleeve_max_drawdown_pct"], -100.0)
        self.assertEqual(hm["benchmark_return_pct"], 1e308)
        self.assertEqual(hm["close_to_close_avg_pct"], 1e308)
        self.assertEqual(hm["overnight_gap_avg_pct"], 1e308)
        self.assertEqual(hm_norm["sleeve_max_drawdown_pct"], -20.0)
        _assert_strict_json(self, hm, "horizon_metrics_wipeout")

        # 2-stock benchmark isolation: healthy 2330 survives overflowing 2317 (o_bad[5]=1e-8 -> c_bad=1e305)
        days = _trading_days(date(2025, 1, 2), 20)
        d_strs = [d.isoformat() for d in days]
        n_b = len(days)
        df_rows = []
        for i, d in enumerate(days):
            df_rows.append(
                {
                    "stock_id": "2330",
                    "date": d.isoformat(),
                    "open": 100.0 + i,
                    "high": 102.0 + i,
                    "low": 99.0 + i,
                    "close": 101.0 + i,
                    "volume": 2000.0,
                }
            )
            df_rows.append(
                {
                    "stock_id": "2317",
                    "date": d.isoformat(),
                    "open": 1e-8 if i == 5 else 1e305,
                    "high": 1e305,
                    "low": 1e-8 if i == 5 else 1e305,
                    "close": 1e305,
                    "volume": 1e308,
                }
            )
        df_b = pd.DataFrame(df_rows)
        with warnings.catch_warnings(record=True) as w_bm:
            warnings.simplefilter("always", RuntimeWarning)
            feats, _ = build_kline_features(df_b)
            mv = compute_market_view_history(feats)
            date_to_idx = {ds: idx for idx, ds in enumerate(d_strs)}
            ords = np.array([d.toordinal() for d in days], dtype=np.int32)
            disc_b = np.zeros(n_b, dtype=bool)
            seg_b = np.zeros(n_b, dtype=np.int32)

            o_ok = np.array([100.0 + i for i in range(n_b)], dtype=np.float64)
            h_ok = o_ok + 2.0
            l_ok = o_ok - 1.0
            c_ok = o_ok + 1.0
            v_ok = np.full(n_b, 2000.0, dtype=np.float64)
            ser_ok = StockPriceSeries(
                stock_id="2330",
                dates=d_strs,
                date_to_idx=date_to_idx,
                date_ordinals=ords,
                opens=o_ok,
                highs=h_ok,
                lows=l_ok,
                closes=c_ok,
                volumes=v_ok,
                eval_opens=o_ok,
                eval_highs=h_ok,
                eval_lows=l_ok,
                eval_closes=c_ok,
                discontinuity=disc_b,
                segment_id=seg_b,
                eval_discontinuity=disc_b,
                eval_segment_id=seg_b,
            )

            o_bad = np.full(n_b, 1e305, dtype=np.float64)
            o_bad[5] = 1e-8
            c_bad = np.full(n_b, 1e305, dtype=np.float64)
            v_bad = np.full(n_b, 1e308, dtype=np.float64)
            ser_bad = StockPriceSeries(
                stock_id="2317",
                dates=d_strs,
                date_to_idx=date_to_idx,
                date_ordinals=ords,
                opens=o_bad,
                highs=c_bad,
                lows=o_bad,
                closes=c_bad,
                volumes=v_bad,
                eval_opens=o_bad,
                eval_highs=c_bad,
                eval_lows=o_bad,
                eval_closes=c_bad,
                discontinuity=disc_b,
                segment_id=seg_b,
                eval_discontinuity=disc_b,
                eval_segment_id=seg_b,
            )
            pidx = ForwardPriceIndex({"2330": ser_ok, "2317": ser_bad})
            bench_summary, daily_bench = compute_equal_weight_benchmark(
                pidx,
                {"2330", "2317"},
                eval_start_iso=days[0].isoformat(),
                eval_end_iso=days[-1].isoformat(),
                horizons=(1, 5),
            )
        self.assertEqual(len(w_bm), 0)
        self.assertEqual(len(mv["score"]), len(feats))
        self.assertIsNotNone(bench_summary["horizons"]["5d"]["avg_return_pct"])
        self.assertGreater(bench_summary["horizons"]["5d"]["avg_return_pct"], 0.0)
        self.assertLess(bench_summary["horizons"]["5d"]["avg_return_pct"], 10.0)
        self.assertAlmostEqual(daily_bench[5][d_strs[4]], (110.0 / 105.0 - 1.0) * 100.0, places=4)
        _assert_strict_json(self, bench_summary, "bench_summary_extreme")
        _assert_strict_json(self, daily_bench, "daily_bench_extreme")

        # Full regression with text 'N/A' fundamental rows must cleanly mark strategies unavailable
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="a09.db")
            rdays = _trading_days(date(2025, 1, 2), 45)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi')")
                for idx, d in enumerate(rdays):
                    px = 100.0 + idx * 0.5
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", px, px + 1.0, px - 1.0, px + 0.5, 2000),
                    )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot(stock_id, date, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
                    "VALUES ('2330','2024-12-01',1000000,1000000,'test','https://example.test','2024-12-01T00:00:00Z')"
                )
                for mm in range(1, 13):
                    conn.execute(
                        "INSERT INTO monthly_revenue(stock_id, date, revenue, yoy_pct, revenue_year, revenue_month) VALUES (?,?,?,?,?,?)",
                        ("2330", f"2024-{mm:02d}-10", "N/A", "N/A", 2024, mm),
                    )
                conn.execute(
                    "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES ('2330','2024-12-31','N/A',2024,4)"
                )
                conn.commit()
            rep = run_full_strategy_regression(
                db_path,
                strategies=["rising_storm", "valuation_engine"],
                min_stock_count=1,
            )
            self.assertEqual(rep["strategies"]["rising_storm"]["status"], "unavailable")
            self.assertEqual(rep["strategies"]["valuation_engine"]["status"], "unavailable")
            self.assertEqual(rep["strategies"]["valuation_engine"]["reason"], "no_eligible_fundamental_valuation_inputs")
            _assert_strict_json(self, rep, "regression_text_fundamentals")

            # Add 2 extra stocks + stock_theme_cache + Investment_Trust to reach triple_confirmation revenue/eps pre-filter
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2317','HonHai','Elec'),('2454','MTK','Semi')"
                )
                for sid in ("2317", "2454"):
                    for idx, d in enumerate(rdays):
                        px = 100.0 + idx * 0.5
                        conn.execute(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                            (d.isoformat(), sid, px, px + 1.0, px - 1.0, px + 0.5, 2000),
                        )
                for sid in ("2330", "2317", "2454"):
                    conn.execute(
                        "INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at) VALUES (?,?,?,?,?,?)",
                        (sid, f"Co{sid}", "Semi", "AI伺服器", "[]", "2025-01-01T00:00:00Z"),
                    )
                    for td in (rdays[-2], rdays[-1]):
                        conn.execute(
                            "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (?,?,?,?,?)",
                            (td.isoformat(), sid, "Investment_Trust", 100000, 10000),
                        )
                conn.commit()
            rep_tc = run_full_strategy_regression(
                db_path,
                strategies=["triple_confirmation"],
                min_stock_count=1,
            )
            self.assertEqual(rep_tc["strategies"]["triple_confirmation"]["status"], "unavailable")
            self.assertEqual(rep_tc["strategies"]["triple_confirmation"]["reason"], "no_eligible_revenue_or_eps")
            _assert_strict_json(self, rep_tc, "regression_tc_text_fundamentals")


if __name__ == "__main__":
    unittest.main()
