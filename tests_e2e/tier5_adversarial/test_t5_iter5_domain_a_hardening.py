"""Tier 5 Iteration 5 Adversarial E2E Tests — Domain A Hardening (GAP-C5-A01..A06).

Strictly opaque-box: imports and invokes ONLY documented public interfaces.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.pattern_ranker import compute_pattern_rankings_pit
from backend.services.screening_engine import generate_signal, screening_seven_factors
from backend.services.strategy_lab import (
    STRATEGIES,
    build_kline_features,
    build_strategy_lab_payload,
    evaluate_strategy_records,
    summarize_trades,
)
from backend.services.strategy_regression import run_full_strategy_regression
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


def _assert_strict_json(case: unittest.TestCase, payload: object, label: str) -> None:
    assert_all_finite(case, payload, path=label)
    encoded = json.dumps(payload, allow_nan=False)
    case.assertIsInstance(encoded, str)


class TestTier5Iter5DomainAHardening(unittest.TestCase):
    def test_t5_c5_a01_avoid_direction_mfe_mae_cross_engine_parity(self) -> None:
        """GAP-C5-A01: strategy_lab and strategy_regression agree on avoid-direction MFE/MAE orientation."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="t5_c5_a01_avoid.db")
            days = _trading_days(date(2025, 1, 2), 60)
            # Construct a clean distribution_warning_base trigger on bar 25:
            # 25 flat bars around 100, then bars 21..25 surge +12% (ret5_pct >= 10%) with bar 25 close < open
            # and volume_ratio >= 1.5; then entry on bar 26 opens at 112.0, spikes adversely to 113.0, drops to 84.0,
            # and closes at 84.0 on primary horizon bar 30 (t+5).
            k_rows = []
            for i, d_obj in enumerate(days):
                if i < 21:
                    o, h, lo, c, v = 100.0, 100.5, 99.5, 100.0, 1000
                elif i < 25:
                    step = 100.0 + (i - 20) * 3.0
                    o, h, lo, c, v = step, step + 0.5, step - 0.5, step, 1000
                elif i == 25:
                    # Signal day: close=112.0 (+12% vs bar 20 close=100), close < open, volume_ratio >= 2.5
                    o, h, lo, c, v = 114.0, 114.5, 111.5, 112.0, 3000
                elif i == 26:
                    # Entry day (t+1): entry_open=112.0, adverse spike 113.0, favorable drop 84.0
                    o, h, lo, c, v = 112.0, 113.0, 84.0, 90.0, 1500
                elif i <= 30:
                    o, h, lo, c, v = 88.0, 90.0, 84.0, 84.0, 1500
                else:
                    o, h, lo, c, v = 84.0, 85.0, 83.0, 84.0, 1200
                k_rows.append(("2330", d_obj.isoformat(), o, h, lo, c, v))
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    sl_payload = build_strategy_lab_payload(db, as_of=days[-1])
            finally:
                eng.dispose()
            _assert_strict_json(self, sl_payload, "t5_c5_a01_strategy_lab")
            self.assertEqual(sl_payload["status"], "ready")
            sl_dist = next(v for v in sl_payload["variants"] if v["id"] == "distribution_warning_base")
            sl_m = sl_dist["metrics"]
            self.assertGreaterEqual(int(sl_m["sample_count"]), 1)
            self.assertAlmostEqual(float(sl_m["avg_return_pct"]), 25.0, places=3)
            self.assertAlmostEqual(float(sl_m["avg_mfe_pct"]), 25.0, places=3)
            self.assertAlmostEqual(float(sl_m["avg_mae_pct"]), -0.893, places=3)

            # Cross-engine parity with strategy_regression
            sr_rep = run_full_strategy_regression(
                db_path,
                strategies=["strategy_lab:distribution_warning"],
                horizons=(1, 5),
            )
            _assert_strict_json(self, sr_rep, "t5_c5_a01_regression")
            sr_dist = next(v for v in sr_rep["strategy_lab_variants"] if v["variant_id"] == "distribution_warning_base")
            sr_m = sr_dist["managed_metrics"]
            self.assertAlmostEqual(float(sl_m["avg_mfe_pct"]), float(sr_m["avg_mfe_pct"]), places=3)
            self.assertAlmostEqual(float(sl_m["avg_mae_pct"]), float(sr_m["avg_mae_pct"]), places=3)

            # Positive control: long strategy keeps long-side MFE/MAE sign
            raw_df = pd.DataFrame(k_rows, columns=["stock_id", "date", "open", "high", "low", "close", "volume"])
            feat, _ = build_kline_features(raw_df, as_of=days[-1])
            long_def = next(d for d in STRATEGIES if d.id == "breakout_base")
            long_mask = pd.Series(False, index=feat.index)
            long_mask.iloc[25] = True
            long_trades, _ = evaluate_strategy_records(feat, masks={long_def.id: long_mask})
            self.assertEqual(len(long_trades), 1)
            long_sum = summarize_trades(long_trades)
            self.assertAlmostEqual(float(long_sum["avg_mfe_pct"]), 0.893, places=3)
            self.assertAlmostEqual(float(long_sum["avg_mae_pct"]), -25.0, places=3)

    def test_t5_c5_a02_strategy_lab_payload_survives_invalid_calendar_and_timestamped_dates(self) -> None:
        """GAP-C5-A02: build_strategy_lab_payload handles '2025-02-30', mixed 'YYYY-MM-DD 00:00:00', and duplicates cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            days = _trading_days(date(2025, 1, 2), 60)

            def _make_db(fname: str, *, inject_corrupt_dates: bool) -> str:
                p = create_empty_schema_db(tmp, filename=fname)
                k_rows = []
                for i, d_obj in enumerate(days):
                    if i < 21:
                        o, h, lo, c, v = 100.0, 100.5, 99.5, 100.0, 1000
                    elif i < 25:
                        step = 100.0 + (i - 20) * 3.0
                        o, h, lo, c, v = step, step + 0.5, step - 0.5, step, 1000
                    elif i == 25:
                        o, h, lo, c, v = 114.0, 114.5, 111.5, 112.0, 3000
                    elif i == 26:
                        o, h, lo, c, v = 112.0, 113.0, 84.0, 90.0, 1500
                    elif i < 30:
                        o, h, lo, c, v = 88.0, 90.0, 85.0, 90.0, 1500
                    elif i == 30:
                        o, h, lo, c, v = 88.0, 90.0, 84.0, 84.0, 1500
                    else:
                        o, h, lo, c, v = 84.0, 85.0, 83.0, 84.0, 1200
                    d_txt = f"{d_obj.isoformat()} 00:00:00" if (inject_corrupt_dates and i == len(days) - 1) else d_obj.isoformat()
                    k_rows.append(("2330", d_txt, o, h, lo, c, v))
                if inject_corrupt_dates:
                    # Invalid calendar date passing SQL GLOB + duplicate timestamped row inside holding window days[27]
                    k_rows.append(("2330", "2025-02-30", 100.0, 101.0, 99.0, 100.0, 1500))
                    k_rows.append(("2330", f"{days[27].isoformat()} 00:00:00", 88.0, 90.0, 85.0, 90.0, 1500))
                with closing(sqlite3.connect(p)) as conn:
                    conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
                    conn.executemany(
                        "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                        k_rows,
                    )
                    conn.commit()
                return str(p)

            clean_path = _make_db("t5_c5_a02_clean.db", inject_corrupt_dates=False)
            corrupt_path = _make_db("t5_c5_a02_corrupt.db", inject_corrupt_dates=True)

            eng_clean = create_engine(f"sqlite:///{clean_path}")
            eng_corrupt = create_engine(f"sqlite:///{corrupt_path}")
            try:
                with Session(eng_clean) as db_c:
                    p_clean = build_strategy_lab_payload(db_c)
                with Session(eng_corrupt) as db_x:
                    p_corrupt = build_strategy_lab_payload(db_x)
            finally:
                eng_clean.dispose()
                eng_corrupt.dispose()

            _assert_strict_json(self, p_corrupt, "t5_c5_a02_corrupt_payload")
            self.assertEqual(p_clean["status"], "ready")
            self.assertEqual(p_corrupt["status"], "ready")
            self.assertEqual(p_corrupt["as_of"], days[-1].isoformat())
            self.assertEqual(p_corrupt["as_of"], p_clean["as_of"])
            self.assertEqual(len(p_corrupt["stock_decisions"]), 1)
            self.assertEqual(p_corrupt["stock_decisions"][0]["as_of"], days[-1].isoformat())
            # Duplicate bar on days[27] must be deduplicated so signal_idx+5 lands on days[30] (close=84.0 => +25.0%), not days[29] (90.0)
            v_clean = next(v for v in p_clean["variants"] if v["id"] == "distribution_warning_base")
            v_corrupt = next(v for v in p_corrupt["variants"] if v["id"] == "distribution_warning_base")
            self.assertAlmostEqual(float(v_clean["metrics"]["avg_return_pct"]), 25.0, places=3)
            self.assertAlmostEqual(float(v_corrupt["metrics"]["avg_return_pct"]), 25.0, places=3)
            self.assertAlmostEqual(
                float(v_corrupt["metrics"]["avg_return_pct"]),
                float(v_clean["metrics"]["avg_return_pct"]),
                places=3,
            )

    def test_t5_c5_a03_generate_signal_two_bar_kd_cross_production_parity(self) -> None:
        """GAP-C5-A03: strategy_regression matches production screening_engine.generate_signal on 2-bar KD golden & death crosses."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="t5_c5_a03_e2e.db")
            inst_days = _trading_days(date(2026, 2, 18), 10)
            sig_d = inst_days[-1]
            prev_d = inst_days[-2]
            fwd_days = _trading_days(sig_d + timedelta(days=1), 6)

            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [
                        ("2330", "TSMC", "Semi", "TWSE"),
                        ("2317", "HonHai", "Elec", "TWSE"),
                        ("2454", "MTK", "Semi", "TWSE"),
                    ],
                )
                k_rows = [
                    ("2330", prev_d.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 30.0, 40.0),
                    ("2330", sig_d.isoformat(), 100.0, 102.0, 99.5, 101.0, 2000, 60.0, 45.0),
                    ("2317", prev_d.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 70.0, 50.0),
                    ("2317", sig_d.isoformat(), 100.0, 100.5, 98.0, 99.0, 2000, 35.0, 48.0),
                    # 1-bar negative control (must NOT trigger KD cross)
                    ("2454", sig_d.isoformat(), 100.0, 101.0, 99.0, 100.5, 2000, 60.0, 45.0),
                ]
                for i, fd in enumerate(fwd_days):
                    k_rows.append(("2330", fd.isoformat(), 101.0 + i, 102.0 + i, 100.0 + i, 101.5 + i, 2000, 65.0, 50.0))
                    k_rows.append(("2317", fd.isoformat(), 98.5 - i * 0.5, 99.0 - i * 0.5, 97.5 - i * 0.5, 98.0 - i * 0.5, 2000, 30.0, 45.0))
                    k_rows.append(("2454", fd.isoformat(), 100.5 + i * 0.2, 101.0 + i * 0.2, 100.0 + i * 0.2, 100.7 + i * 0.2, 2000, 60.0, 50.0))
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                i_rows = []
                for iday in inst_days:
                    i_rows.append(("2330", iday.isoformat(), "Foreign_Investor", 600_000.0, 100_000.0))
                    i_rows.append(("2317", iday.isoformat(), "Foreign_Investor", 100_000.0, 600_000.0))
                    i_rows.append(("2454", iday.isoformat(), "Foreign_Investor", 600_000.0, 100_000.0))
                conn.executemany(
                    "INSERT INTO institutional_daily(stock_id,date,name,buy,sell) VALUES (?,?,?,?,?)",
                    i_rows,
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    seven = {
                        str(x["stock_id"]): x
                        for x in screening_seven_factors(db, sig_d, min_volume=1000, use_branch=False, strict_recency=True)
                    }
                    prod_labels = {
                        sid: generate_signal(db, sid, sig_d, seven_result=seven.get(sid), strict_recency=True)["signal_type"]
                        for sid in ("2330", "2317", "2454")
                    }
            finally:
                eng.dispose()

            self.assertEqual(prod_labels, {"2330": "normal_buy", "2317": "normal_sell", "2454": "observe_buy"})

            rep = run_full_strategy_regression(
                db_path,
                start_date=sig_d.isoformat(),
                end_date=sig_d.isoformat(),
                strategies=["generate_signal"],
                horizons=(1, 5),
            )
            _assert_strict_json(self, rep, "t5_c5_a03_regression")
            buckets = rep["strategies"]["generate_signal"]["sub_buckets"]
            self.assertEqual(buckets["normal_buy"]["horizons"]["1d"]["sample_count"], 1)
            self.assertEqual(buckets["normal_sell"]["horizons"]["1d"]["sample_count"], 1)
            self.assertEqual(buckets["observe_buy"]["horizons"]["1d"]["sample_count"], 1)

    def test_t5_c5_a04_non_1d_horizons_zero_ghost_signals_and_exact_skip_accounting(self) -> None:
        """GAP-C5-A04: horizons=(5,10,20) never emits ghost all-NaN signals on end-of-series or pre-horizon discontinuities."""
        with tempfile.TemporaryDirectory() as tmp:
            days = _trading_days(date(2025, 1, 2), 30)

            def _build_db(fname: str, *, disc_idx: int | None) -> str:
                p = create_empty_schema_db(tmp, filename=fname)
                with closing(sqlite3.connect(p)) as conn:
                    conn.executemany(
                        "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                        [("2330", "TSMC", "Semi", "TWSE"), ("2317", "HonHai", "Elec", "TWSE")],
                    )
                    k_rows = []
                    i_rows = []
                    for sid, base in (("2330", 100.0), ("2317", 50.0)):
                        for i, d_obj in enumerate(days):
                            mult = 1.65 if (disc_idx is not None and i >= disc_idx) else 1.0
                            px = base * (1.0 + 0.003 * i) * mult
                            k_rows.append((sid, d_obj.isoformat(), px, px * 1.01, px * 0.99, px, 2500, 60.0, 45.0))
                            i_rows.append((sid, d_obj.isoformat(), "Foreign_Investor", 800_000.0, 100_000.0))
                    conn.executemany(
                        "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                        k_rows,
                    )
                    conn.executemany(
                        "INSERT INTO institutional_daily(stock_id,date,name,buy,sell) VALUES (?,?,?,?,?)",
                        i_rows,
                    )
                    conn.commit()
                return str(p)

            db_clean = _build_db("t5_c5_a04_clean.db", disc_idx=None)
            db_disc = _build_db("t5_c5_a04_disc.db", disc_idx=22)

            # 1) End-of-series (days 27..29): 0 completable 5d/10d/20d outcomes across 6 candidates
            rep_end = run_full_strategy_regression(
                db_clean,
                start_date=days[27].isoformat(),
                end_date=days[29].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors", "generate_signal"],
                horizons=(5, 10, 20),
            )
            _assert_strict_json(self, rep_end, "t5_c5_a04_end")
            for strat in ("strategy_lab:market_view", "seven_factors", "generate_signal"):
                st = rep_end["strategies"][strat]
                self.assertEqual(st["data_window"]["signal_count"], 0)
                self.assertEqual(st["horizons"]["5d"]["sample_count"], 0)
                self.assertEqual(st["skipped_counts"]["insufficient_future"], 6)
                self.assertEqual(st["portfolio_diagnostics"]["avg_daily_picks"], 0.0)
                self.assertEqual(st["portfolio_diagnostics"]["distinct_stocks"], 0)

            # 2) Pre-horizon discontinuity at t+2 (signal day 20, jump at day 22)
            rep_disc = run_full_strategy_regression(
                db_disc,
                start_date=days[20].isoformat(),
                end_date=days[20].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors"],
                horizons=(5, 10, 20),
            )
            _assert_strict_json(self, rep_disc, "t5_c5_a04_disc")
            for strat in ("strategy_lab:market_view", "seven_factors"):
                st = rep_disc["strategies"][strat]
                self.assertEqual(st["data_window"]["signal_count"], 0)
                self.assertEqual(st["skipped_counts"]["discontinuity_quarantine"], 2)
                self.assertEqual(st["portfolio_diagnostics"]["distinct_stocks"], 0)

            # 3) Positive control: uninterrupted earlier window (days 20..22 on clean DB) completes 5d cleanly
            rep_ok = run_full_strategy_regression(
                db_clean,
                start_date=days[20].isoformat(),
                end_date=days[22].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors", "generate_signal"],
                horizons=(5, 10, 20),
            )
            for strat in ("strategy_lab:market_view", "seven_factors", "generate_signal"):
                st = rep_ok["strategies"][strat]
                self.assertEqual(st["data_window"]["signal_count"], 6)
                self.assertEqual(st["horizons"]["5d"]["sample_count"], 6)

    def test_t5_c5_a05_pattern_rankings_start_date_multiyear_weekly_pattern_parity(self) -> None:
        """GAP-C5-A05: start_date-bounded pattern_rankings regression detects 58-200 week patterns matching pattern_ranker."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="t5_c5_a05_e2e.db")
            days = _trading_days(date(2022, 8, 1), 855)
            eval_d = days[849]
            k_rows = []
            for i, d_obj in enumerate(days):
                w = min(i, 849) / 5.0
                if w < 35:
                    px = 160.0 - (60.0 * w / 35.0)
                elif w < 75:
                    px = 100.0 + (30.0 * (w - 35.0) / 40.0)
                elif w < 115:
                    px = 130.0 - (29.0 * (w - 75.0) / 40.0)
                elif w < 165:
                    px = 101.0 + (29.0 * (w - 115.0) / 50.0)
                else:
                    px = 130.0 + (6.0 * (w - 165.0) / 5.0)
                if i > 849:
                    px += (i - 849) * 0.5
                k_rows.append(("2330", d_obj.isoformat(), round(px * 0.995, 2), round(px * 1.01, 2), round(px * 0.99, 2), round(px, 2), 2000))
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    direct = compute_pattern_rankings_pit(db, eval_d, top_n=20, min_volume=0)
            finally:
                eng.dispose()
            direct_keys = {
                f"pattern:{s['timeframe']}:{s['direction']}:{s['pattern_id']}"
                for s in direct["sections"]
            }
            self.assertIn("pattern:W:bullish:double_bottom", direct_keys)

            rep = run_full_strategy_regression(
                db_path,
                start_date=eval_d.isoformat(),
                end_date=eval_d.isoformat(),
                strategies=["pattern_rankings"],
                horizons=(1, 5),
            )
            _assert_strict_json(self, rep, "t5_c5_a05_pattern")
            buckets = rep["strategies"]["pattern_rankings"]["sub_buckets"]
            self.assertIn("pattern:W:bullish:double_bottom", buckets)
            self.assertEqual(buckets["pattern:W:bullish:double_bottom"]["horizons"]["1d"]["sample_count"], 1)

    def test_t5_c5_a06_capital_snapshot_budget_and_pattern_backtester_discontinuity_guard(self) -> None:
        """GAP-C5-A06: valuation_engine resists zero-share/corrupt capital dates, and pattern_backtester resists '2026-02-30' shadowing."""
        with tempfile.TemporaryDirectory() as tmp:
            # Part A: valuation_engine regression parity on 5-year DB with isolated zero-share & corrupt-date copies
            # 6 full years of monthly_revenue (2019-01..2024-12) ensures 12m revenue is ready by 2020-01-10
            # (strictly earlier than real_cap_start = days_5y[-45] = 2024-10-24).
            days_5y = _trading_days(date(2020, 1, 2), 1300)
            sids_13 = [f"{2300 + i:04d}" for i in range(13)]
            real_cap_start = days_5y[-45]

            clean_val_db = create_empty_schema_db(tmp, filename="t5_c5_a06_val_clean.db")
            with closing(sqlite3.connect(clean_val_db)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [(s, f"S{s}", "Semi", "TWSE") for s in sids_13],
                )
                prices_13 = [40.0, 45.0, 50.0, 55.0, 60.0, 100.0, 105.0, 110.0, 150.0, 160.0, 170.0, 180.0, 190.0]
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    [
                        (s, d.isoformat(), px, px * 1.01, px * 0.99, px, 2000)
                        for s, px in zip(sids_13, prices_13)
                        for d in days_5y
                    ],
                )
                rev_rows = [
                    (s, date(yr, mo, 28).isoformat(), yr, mo, 500_000_000.0)
                    for s in sids_13
                    for yr in range(2019, 2025)
                    for mo in range(1, 13)
                ]
                conn.executemany(
                    "INSERT INTO monthly_revenue(stock_id,date,revenue_year,revenue_month,revenue) VALUES (?,?,?,?,?)",
                    rev_rows,
                )
                cap_rows = [
                    (s, real_cap_start.isoformat(), 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z")
                    for s in sids_13
                ]
                conn.executemany(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                    cap_rows,
                )
                conn.commit()

            zero_share_db = Path(tmp) / "t5_c5_a06_val_zero_share.db"
            shutil.copy2(clean_val_db, zero_share_db)
            with closing(sqlite3.connect(zero_share_db)) as conn:
                conn.executemany(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                    [
                        (sids_13[0], "2020-01-02", 0.0, None, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"),
                        (sids_13[1], "2020-01-02", 0.0, float("inf"), "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"),
                        (sids_13[2], "2020-01-02", float("inf"), 0.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"),
                        (sids_13[3], "2020-01-02", -100.0, "not_a_num", "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"),
                    ],
                )
                conn.commit()

            corrupt_dates_db = Path(tmp) / "t5_c5_a06_val_corrupt_dates.db"
            shutil.copy2(clean_val_db, corrupt_dates_db)
            with closing(sqlite3.connect(corrupt_dates_db)) as conn:
                corrupt_rows = []
                for s in sids_13:
                    corrupt_rows.append((s, "", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"))
                    corrupt_rows.append((s, "2020-02-30", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"))
                conn.executemany(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                    corrupt_rows,
                )
                conn.commit()

            rep_c = run_full_strategy_regression(str(clean_val_db), strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40)
            rep_z = run_full_strategy_regression(str(zero_share_db), strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40)
            rep_d = run_full_strategy_regression(str(corrupt_dates_db), strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40)
            _assert_strict_json(self, rep_z, "t5_c5_a06_val_zero")
            _assert_strict_json(self, rep_d, "t5_c5_a06_val_dates")
            vc = rep_c["strategies"]["valuation_engine"]
            vz = rep_z["strategies"]["valuation_engine"]
            vd = rep_d["strategies"]["valuation_engine"]
            self.assertEqual(vc["status"], "ready")
            self.assertEqual(vc["data_window"]["first_date"], real_cap_start.isoformat())
            for label, vx in (("zero_share", vz), ("corrupt_dates", vd)):
                self.assertEqual(vx["status"], "ready", f"{label} status")
                self.assertEqual(vx["data_window"]["first_date"], real_cap_start.isoformat(), f"{label} first_date")
                self.assertEqual(vx["data_window"]["sampling_stride"], vc["data_window"]["sampling_stride"], f"{label} stride")
                self.assertEqual(vx["data_window"]["evaluated_dates"], vc["data_window"]["evaluated_dates"], f"{label} evaluated_dates")
                self.assertGreater(vx["data_window"]["signal_count"], 0, f"{label} signal_count > 0")
                self.assertEqual(vx["data_window"]["signal_count"], vc["data_window"]["signal_count"], f"{label} signal_count")

            # Part B: pattern_backtester discontinuity quarantine & deduplication parity despite '2026-02-30' / garbage-suffix / timestamp rows
            db_pb = create_empty_schema_db(tmp, filename="t5_c5_a06_pb.db")
            with closing(sqlite3.connect(db_pb)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [("2330", "TSMC", "Semi", "TWSE"), ("2317", "HonHai", "Elec", "TWSE")],
                )
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    [
                        ("2330", "2026-02-26", 100.0, 101.0, 99.0, 100.0, 2000),
                        ("2330", "2026-02-27garbage", 155.0, 156.0, 154.0, 155.0, 2000),
                        ("2330", "2026-02-30", 155.0, 156.0, 154.0, 155.0, 2000),
                        ("2330", "2026-03-02", 160.0, 161.0, 159.0, 160.0, 2000),
                        ("2330", "2026-03-03", 162.0, 165.0, 161.0, 164.0, 2000),
                        ("2330", "2026-03-04", 164.0, 166.0, 163.0, 165.0, 2000),
                        ("2317", "2026-02-26", 100.0, 101.0, 99.0, 100.0, 2000),
                        ("2317", "2026-02-30", 101.0, 102.0, 100.0, 101.0, 2000),
                        ("2317", "2026-03-02", 102.0, 103.0, 101.0, 102.0, 2000),
                        ("2317", "2026-03-02 00:00:00", 102.0, 103.0, 101.0, 102.0, 2000),
                        ("2317", "2026-03-03", 103.0, 105.0, 102.0, 104.0, 2000),
                        ("2317", "2026-03-03 00:00:00", 103.0, 106.0, 102.0, 105.0, 2000),
                        ("2317", "2026-03-04", 104.0, 106.0, 103.0, 105.0, 2000),
                    ],
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pattern_rank_history (
                        as_of TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                        pattern_id TEXT NOT NULL, rank_no INTEGER NOT NULL, stock_id TEXT NOT NULL,
                        name TEXT, confidence REAL, score REAL, last_anchor_date TEXT,
                        close_price REAL, volume REAL, entry_price REAL, target_price REAL,
                        stop_loss REAL, volume_ratio REAL, volume_confirmed INTEGER,
                        source TEXT, pattern_json TEXT, computed_at TEXT,
                        PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
                    )
                    """
                )
                conn.executemany(
                    """
                    INSERT INTO pattern_rank_history(
                        as_of, timeframe, direction, pattern_id, rank_no, stock_id, name,
                        confidence, score, volume, close_price, last_anchor_date
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    [
                        ("2026-03-02", "D", "bullish", "double_bottom", 1, "2330", "TSMC", 0.9, 0.9, 2000, 160.0, "2026-03-02"),
                        ("2026-03-02", "D", "bullish", "double_bottom", 2, "2317", "HonHai", 0.9, 0.9, 2000, 102.0, "2026-03-02"),
                    ],
                )
                conn.commit()

            eng_pb = create_engine(f"sqlite:///{db_pb}")
            try:
                with Session(eng_pb) as db:
                    bt = run_pattern_rank_backtest(
                        db,
                        start_date=date(2026, 3, 2),
                        end_date=date(2026, 3, 2),
                        hold_days=1,
                        apply_costs=True,
                        include_weighted=False,
                        persist=False,
                    )
            finally:
                eng_pb.dispose()
            _assert_strict_json(self, bt, "t5_c5_a06_pb")
            self.assertEqual(bt["summary"]["trade_count"], 1)
            self.assertEqual(bt["skipped_breakdown"]["discontinuity_quarantine"], 1)
            self.assertEqual(bt["top_trades"][0]["stock_id"], "2317")
            self.assertEqual(bt["top_trades"][0]["entry_date"], "2026-03-03")
            self.assertEqual(bt["top_trades"][0]["exit_price"], 105.0)


if __name__ == "__main__":
    unittest.main()
