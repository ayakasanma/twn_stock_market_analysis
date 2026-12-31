"""White-box unit tests for Iteration 5 adversarial hardening (GAP-C5-A01..A06 & GAP-C5-B01..B04).

Every adversarial assertion is paired with passing positive controls and non-empty qualifying fixtures
so reverting any single remediation immediately breaks its corresponding test.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import math
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services import (
    pattern_backtester,
    pattern_ranker,
    screening_engine,
    strategy_lab,
    strategy_optimizer,
    strategy_regression,
)
from scripts import export_static_api, export_strategy_research
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _make_valid_strategy_lab_payload(stock_count: int = 120) -> tuple[dict, list[str]]:
    stock_ids = [f"{2000 + i:04d}" for i in range(stock_count)]
    decisions = [
        {
            "stock_id": sid,
            "decision": "wait_for_signal",
            "is_active_signal": False,
            "entry": {"range": []},
            "exit": {"stop": None, "targets": []},
            "market_view": {
                "stance": "bullish",
                "score": 20.0,
                "coverage_ratio": 0.75,
                "confidence": "medium",
                "quality_status": "normal",
            },
        }
        for sid in stock_ids
    ]
    payload = {
        "status": "ready",
        "model_version": strategy_lab.MODEL_VERSION,
        "as_of": "2026-04-15",
        "families": [
            {"family": fam, "metrics": {"status": "ready", "sample_count": 40}}
            for fam in sorted(export_static_api.EXPECTED_STRATEGY_FAMILIES)
        ],
        "variants": [
            {"family": fam, "metrics": {"sample_count": 40}}
            for fam in sorted(export_static_api.EXPECTED_STRATEGY_FAMILIES)
        ],
        "current_count": 5,
        "evidence_policy": {"actionable_long_family_count": 2},
        "decision_count": len(decisions),
        "stock_decisions": decisions,
    }
    return payload, stock_ids


class TestIter5WhiteBoxHardening(unittest.TestCase):
    # ------------------------------------------------------------------
    # GAP-C5-A01: strategy_lab avoid-direction MFE/MAE orientation & parity
    # ------------------------------------------------------------------
    def test_c5_a01_avoid_mfe_mae_orientation_and_long_positive_control(self) -> None:
        days = _trading_days(date(2025, 1, 2), 30)
        rows = []
        for idx, d_obj in enumerate(days):
            if idx == 0:
                o, h, lo, c = 110.0, 112.0, 109.0, 111.0
            elif idx == 1:
                # Entry day: open=112.0, adverse spike to 113.0, favorable drop to 84.0
                o, h, lo, c = 112.0, 113.0, 84.0, 90.0
            elif idx == 5:
                o, h, lo, c = 88.0, 90.0, 84.0, 84.0
            else:
                o, h, lo, c = 90.0, 92.0, 86.0, 88.0
            rows.append(
                {
                    "stock_id": "2330",
                    "date": pd.Timestamp(d_obj),
                    "open": o,
                    "high": h,
                    "low": lo,
                    "close": c,
                    "volume": 2000.0,
                    "regime": "bear_normal_vol",
                    "research_segment_id": 0,
                    "research_discontinuity": False,
                }
            )
        feat = pd.DataFrame(rows)
        avoid_def = next(d for d in strategy_lab.STRATEGIES if d.id == "distribution_warning_base")
        long_def = next(d for d in strategy_lab.STRATEGIES if d.id == "breakout_base")
        mask = pd.Series(False, index=feat.index)
        mask.iloc[0] = True

        trades, skipped = strategy_lab.evaluate_strategy_records(
            feat,
            masks={avoid_def.id: mask, long_def.id: mask},
        )
        self.assertEqual(skipped["invalid_entry"], 0)
        avoid_row = trades.loc[trades["strategy_id"] == avoid_def.id].iloc[0]
        # Avoid trade: entry_open=112, exit close (t+5)=84 => +25.0% return,
        # favorable downward low=84 => MFE = (1 - 84/112)*100 = +25.0%,
        # adverse upward high=113 => MAE = (1 - 113/112)*100 = -0.892857%.
        self.assertAlmostEqual(float(avoid_row["return_pct"]), 25.0, places=4)
        self.assertAlmostEqual(float(avoid_row["mfe_pct"]), 25.0, places=4)
        self.assertAlmostEqual(float(avoid_row["mae_pct"]), (1.0 - 113.0 / 112.0) * 100.0, places=4)
        self.assertGreater(float(avoid_row["mfe_pct"]), 0.0)
        self.assertLess(float(avoid_row["mae_pct"]), 0.0)

        summary = strategy_lab.summarize_trades(trades.loc[trades["strategy_id"] == avoid_def.id])
        self.assertAlmostEqual(float(summary["avg_return_pct"]), 25.0, places=3)
        self.assertAlmostEqual(float(summary["avg_mfe_pct"]), 25.0, places=3)
        self.assertAlmostEqual(float(summary["avg_mae_pct"]), -0.893, places=3)

        # Positive control: long strategy on the exact same OHLCV keeps long-side orientation
        # (high=113 -> positive MFE +0.893%, low=84 -> negative MAE -25.0%).
        long_row = trades.loc[trades["strategy_id"] == long_def.id].iloc[0]
        self.assertAlmostEqual(float(long_row["mfe_pct"]), (113.0 / 112.0 - 1.0) * 100.0, places=4)
        self.assertAlmostEqual(float(long_row["mae_pct"]), (84.0 / 112.0 - 1.0) * 100.0, places=4)

    # ------------------------------------------------------------------
    # GAP-C5-A02: strategy_lab date coercion, deduplication & sibling sites
    # ------------------------------------------------------------------
    def test_c5_a02_strategy_lab_date_coercion_dedup_and_sibling_sites(self) -> None:
        # 1) Direct helper validation across valid, timestamped, invalid, and corrupt inputs
        coerced = strategy_lab._coerce_canonical_dates(
            pd.Series(
                [
                    "2025-01-02",
                    "2025-05-07 00:00:00",
                    "2025-05-08T13:30:00",
                    "2025-02-30",
                    "2025-05-07garbage",
                    "",
                    None,
                    True,
                    b"2025-01-02",
                    date(2025, 1, 3),
                ],
                dtype=object,
            )
        )
        self.assertEqual(str(coerced.iloc[0].date()), "2025-01-02")
        self.assertEqual(str(coerced.iloc[1].date()), "2025-05-07")
        self.assertEqual(str(coerced.iloc[2].date()), "2025-05-08")
        self.assertTrue(pd.isna(coerced.iloc[3]))
        self.assertTrue(pd.isna(coerced.iloc[4]))
        self.assertTrue(pd.isna(coerced.iloc[5]))
        self.assertTrue(pd.isna(coerced.iloc[6]))
        self.assertTrue(pd.isna(coerced.iloc[7]))
        self.assertTrue(pd.isna(coerced.iloc[8]))
        self.assertEqual(str(coerced.iloc[9].date()), "2025-01-03")

        # 2) build_kline_features with invalid calendar date + mixed timestamp + duplicate keep='last'
        days = _trading_days(date(2025, 1, 2), 30)
        raw_rows = [
            {
                "stock_id": "2330",
                "date": d_obj.isoformat(),
                "open": 100.0 + i * 0.5,
                "high": 101.0 + i * 0.5,
                "low": 99.0 + i * 0.5,
                "close": 100.0 + i * 0.5,
                "volume": 2000.0,
            }
            for i, d_obj in enumerate(days)
        ]
        # Inject invalid calendar date and timestamped duplicate of final day (close=199.0 should win keep='last')
        raw_rows.append(
            {
                "stock_id": "2330",
                "date": "2025-02-30",
                "open": 105.0,
                "high": 106.0,
                "low": 104.0,
                "close": 105.0,
                "volume": 2000.0,
            }
        )
        raw_rows.append(
            {
                "stock_id": "2330",
                "date": f"{days[-1].isoformat()} 00:00:00",
                "open": 115.0,
                "high": 116.0,
                "low": 114.0,
                "close": 115.5,
                "volume": 2500.0,
            }
        )
        feat, market = strategy_lab.build_kline_features(pd.DataFrame(raw_rows), as_of=days[-1])
        self.assertEqual(len(feat), len(days))
        self.assertFalse(feat.duplicated(subset=["stock_id", "date"]).any())
        self.assertAlmostEqual(float(feat.iloc[-1]["close"]), 115.5, places=4)
        self.assertEqual(str(feat.iloc[-1]["date"].date()), days[-1].isoformat())
        self.assertGreater(len(market), 0)

        # 3) Sibling paths: evaluate_strategy_records & _stock_slices on mixed/invalid string dates
        mixed_feat = feat.copy()
        mixed_feat["date"] = mixed_feat["date"].dt.strftime("%Y-%m-%d")
        mixed_feat.iloc[-1, mixed_feat.columns.get_loc("date")] = f"{days[-1].isoformat()} 00:00:00"
        bad_row = mixed_feat.iloc[[0]].copy()
        bad_row["date"] = "2025-02-30"
        mixed_with_bad = pd.concat([mixed_feat, bad_row], ignore_index=True)

        sliced, sids_arr, starts, ends = strategy_lab._stock_slices(mixed_with_bad)
        self.assertEqual(len(sliced), len(days))
        self.assertEqual(len(starts), 1)
        self.assertEqual(ends[0] - starts[0], len(days))

        avoid_def = next(d for d in strategy_lab.STRATEGIES if d.id == "distribution_warning_base")
        m = pd.Series(False, index=mixed_with_bad.index)
        m.iloc[0] = True
        trades_mixed, _ = strategy_lab.evaluate_strategy_records(mixed_with_bad, masks={avoid_def.id: m})
        self.assertEqual(len(trades_mixed), 1)

    # ------------------------------------------------------------------
    # GAP-C5-A03: 2-bar KD cross parity in strategy_regression & strategy_optimizer
    # ------------------------------------------------------------------
    def test_c5_a03_generate_signal_two_bar_kd_parity_regression_and_optimizer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c5_a03_kd2bar.db")
            # Signal day 2026-03-03 with ONLY 2 bars in (as_of - 42d, as_of]: 2026-03-02 & 2026-03-03
            # Plus 2026-03-04..2026-03-16 forward bars so outcomes complete.
            # Institutional daily has 10 trading days ending 2026-03-03 so m1/m5/m10 are all populated.
            inst_days = _trading_days(date(2026, 2, 18), 10)
            sig_d = inst_days[-1]  # 2026-03-03
            prev_d = inst_days[-2]  # 2026-03-02
            fwd_days = _trading_days(sig_d + timedelta(days=1), 10)

            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [
                        ("2330", "TSMC", "Semi", "TWSE"),
                        ("2317", "HonHai", "Elec", "TWSE"),
                        ("2454", "MTK", "Semi", "TWSE"),
                    ],
                )
                # Stock 2330: 2-bar bullish golden cross (prev k=30<=d=40, sig k=60>d=45)
                # Stock 2317: 2-bar bearish death cross (prev k=70>=d=50, sig k=35<d=48)
                # Stock 2454 (negative control): ONLY 1 bar on sig_d => kd must be None => observe_buy/neutral, NOT normal_buy
                kline_rows = [
                    ("2330", prev_d.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 30.0, 40.0),
                    ("2330", sig_d.isoformat(), 100.0, 102.0, 99.5, 101.0, 2000, 60.0, 45.0),
                    ("2317", prev_d.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 70.0, 50.0),
                    ("2317", sig_d.isoformat(), 100.0, 100.5, 98.0, 99.0, 2000, 35.0, 48.0),
                    ("2454", sig_d.isoformat(), 100.0, 101.0, 99.0, 100.5, 2000, 60.0, 45.0),
                ]
                for i, fd in enumerate(fwd_days):
                    kline_rows.append(("2330", fd.isoformat(), 101.0 + i, 102.0 + i, 100.5 + i, 101.5 + i, 2000, 62.0, 50.0))
                    kline_rows.append(("2317", fd.isoformat(), 98.0 - i * 0.5, 99.0 - i * 0.5, 97.0 - i * 0.5, 97.5 - i * 0.5, 2000, 30.0, 45.0))
                    kline_rows.append(("2454", fd.isoformat(), 100.5 + i * 0.2, 101.0 + i * 0.2, 100.0 + i * 0.2, 100.7 + i * 0.2, 2000, 60.0, 50.0))
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    kline_rows,
                )
                # Institutional flow for 10 days:
                # 2330: Foreign_Investor buys 500k shares/day (+500 lots/day) => m1/m5/m10 > 0, count_bull < 5
                # 2317: Foreign_Investor sells 500k shares/day (-500 lots/day) => m1/m5 < 0, count_bull=0, count_bear < 5
                # 2454: Foreign_Investor buys 500k shares/day => m1/m5/m10 > 0, 1-bar KD => observe_buy
                inst_rows = []
                for idx_d, iday in enumerate(inst_days):
                    # Alternate day 0..7 slightly for 2330/2317? No: pure Foreign only gives count_bull<=2 (f3+f7=2 < 5)
                    # and count_bear<=2 (f3_bear+f7_bear=2 < 5) because Trust & Branch are absent!
                    inst_rows.append(("2330", iday.isoformat(), "Foreign_Investor", 600_000.0, 100_000.0))
                    inst_rows.append(("2317", iday.isoformat(), "Foreign_Investor", 100_000.0, 600_000.0))
                    inst_rows.append(("2454", iday.isoformat(), "Foreign_Investor", 600_000.0, 100_000.0))
                # Also add a 2nd signal day on fwd_days[0] for optimizer >=2 eval_dates check (bearish 2-bar death cross)
                conn.executemany(
                    "INSERT INTO institutional_daily(stock_id,date,name,buy,sell) VALUES (?,?,?,?,?)",
                    inst_rows,
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    seven = {
                        str(x["stock_id"]): x
                        for x in screening_engine.screening_seven_factors(
                            db, sig_d, min_volume=1000, use_branch=False, strict_recency=True
                        )
                    }
                    g_2330 = screening_engine.generate_signal(
                        db, "2330", sig_d, seven_result=seven.get("2330"), strict_recency=True
                    )
                    g_2317 = screening_engine.generate_signal(
                        db, "2317", sig_d, seven_result=seven.get("2317"), strict_recency=True
                    )
                    g_2454 = screening_engine.generate_signal(
                        db, "2454", sig_d, seven_result=seven.get("2454"), strict_recency=True
                    )
                    self.assertEqual(g_2330["signal_type"], "normal_buy")
                    self.assertEqual(g_2317["signal_type"], "normal_sell")
                    self.assertEqual(g_2454["signal_type"], "observe_buy")
            finally:
                eng.dispose()

            rep = strategy_regression.run_full_strategy_regression(
                db_path,
                start_date=sig_d.isoformat(),
                end_date=sig_d.isoformat(),
                strategies=["generate_signal"],
                horizons=(1, 5),
            )
            gs = rep["strategies"]["generate_signal"]
            buckets = gs["sub_buckets"]
            self.assertIn("normal_buy", buckets)
            self.assertIn("normal_sell", buckets)
            self.assertIn("observe_buy", buckets)
            self.assertEqual(buckets["normal_buy"]["horizons"]["1d"]["sample_count"], 1)
            self.assertEqual(buckets["normal_sell"]["horizons"]["1d"]["sample_count"], 1)
            self.assertEqual(buckets["observe_buy"]["horizons"]["1d"]["sample_count"], 1)

            # Sibling check in strategy_optimizer: bearish 2-bar death cross ONLY (no bullish stocks)
            # across 2 isolated dates separated by >45 days so both dates have exactly 2 bars in (d-42d, d].
            # With the bug (<3 suppression), normal_sell drops to neutral (inc_p=False => sample_count=0).
            db_opt = create_empty_schema_db(tmp, filename="c5_a03_opt_sibling.db")
            # Build 2 isolated 2-bar death-cross windows >50 days apart so each window has exactly 2 bars in (d-42d, d]
            w1_inst = _trading_days(date(2025, 1, 2), 10)
            w1_sig = w1_inst[-1]
            w1_prev = w1_inst[-2]
            w1_fwd = _trading_days(w1_sig + timedelta(days=1), 6)

            w2_inst = _trading_days(date(2025, 6, 2), 10)
            w2_sig = w2_inst[-1]
            w2_prev = w2_inst[-2]
            w2_fwd = _trading_days(w2_sig + timedelta(days=1), 6)

            with closing(sqlite3.connect(db_opt)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2317','HonHai','Elec','TWSE')")
                k_rows = [
                    ("2317", w1_prev.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 70.0, 50.0),
                    ("2317", w1_sig.isoformat(), 100.0, 100.5, 98.0, 99.0, 2000, 35.0, 48.0),
                    ("2317", w2_prev.isoformat(), 100.0, 101.0, 99.0, 100.0, 2000, 70.0, 50.0),
                    ("2317", w2_sig.isoformat(), 100.0, 100.5, 98.0, 99.0, 2000, 35.0, 48.0),
                ]
                for i, fd in enumerate(w1_fwd):
                    k_rows.append(("2317", fd.isoformat(), 98.0 - i * 0.5, 99.0 - i * 0.5, 97.0 - i * 0.5, 97.5 - i * 0.5, 2000, 30.0, 45.0))
                for i, fd in enumerate(w2_fwd):
                    k_rows.append(("2317", fd.isoformat(), 98.0 - i * 0.5, 99.0 - i * 0.5, 97.0 - i * 0.5, 97.5 - i * 0.5, 2000, 30.0, 45.0))
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                inst_r = [
                    ("2317", d_i.isoformat(), "Foreign_Investor", 100_000.0, 600_000.0)
                    for d_i in (*w1_inst, *w2_inst)
                ]
                conn.executemany(
                    "INSERT INTO institutional_daily(stock_id,date,name,buy,sell) VALUES (?,?,?,?,?)",
                    inst_r,
                )
                conn.commit()
            cal = strategy_optimizer.run_walk_forward_calibration(db_opt, as_of=w2_fwd[-1].isoformat())
            gs_cal = cal["screener_calibration"]["generate_signal"]
            # w2_sig is in the OOS second half of the 50/50 split and has a valid 2-bar normal_sell trade!
            self.assertGreaterEqual(int(gs_cal["baseline"]["sample_count"]), 1)

    # ------------------------------------------------------------------
    # GAP-C5-A04: No ghost all-NaN signals when horizons omit 1d or hit discontinuity
    # ------------------------------------------------------------------
    def test_c5_a04_no_ghost_signals_and_exact_skip_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Fixture A: 30 trading days, evaluate last 3 days with horizons=(5, 10, 20) -> 0 completable
            db_a = create_empty_schema_db(tmp, filename="c5_a04_end.db")
            days = _trading_days(date(2025, 1, 2), 30)
            with closing(sqlite3.connect(db_a)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [("2330", "TSMC", "Semi", "TWSE"), ("2317", "HonHai", "Elec", "TWSE")],
                )
                k_rows = []
                i_rows = []
                for sid, base in (("2330", 100.0), ("2317", 50.0)):
                    for i, d_obj in enumerate(days):
                        px = base * (1.0 + 0.004 * i)
                        k_rows.append((sid, d_obj.isoformat(), px, px * 1.01, px * 0.99, px, 2500, 60.0 if i > 20 else 30.0, 45.0))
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

            rep_end = strategy_regression.run_full_strategy_regression(
                db_a,
                start_date=days[27].isoformat(),
                end_date=days[29].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors", "generate_signal"],
                horizons=(5, 10, 20),
            )
            for sid_name in ("strategy_lab:market_view", "seven_factors", "generate_signal"):
                st = rep_end["strategies"][sid_name]
                self.assertEqual(st["data_window"]["signal_count"], 0, f"ghost signal in {sid_name}")
                self.assertEqual(st["horizons"]["5d"]["sample_count"], 0)
                self.assertEqual(st["skipped_counts"]["insufficient_future"], 6, f"wrong skip count in {sid_name}")
                self.assertEqual(st["portfolio_diagnostics"]["avg_daily_picks"], 0.0)
                self.assertEqual(st["portfolio_diagnostics"]["distinct_stocks"], 0)

            # Positive control: same window with horizons=(1, 5, 10, 20) completes 1d on days[27] & days[28] (4 signals)
            rep_1d = strategy_regression.run_full_strategy_regression(
                db_a,
                start_date=days[27].isoformat(),
                end_date=days[29].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors", "generate_signal"],
                horizons=(1, 5, 10, 20),
            )
            for sid_name in ("strategy_lab:market_view", "seven_factors", "generate_signal"):
                st = rep_1d["strategies"][sid_name]
                self.assertEqual(st["data_window"]["signal_count"], 4)
                self.assertEqual(st["horizons"]["1d"]["sample_count"], 4)
                self.assertEqual(st["skipped_counts"]["insufficient_future"], 2)

            # Fixture B: +60% discontinuity at t+2 (day 22) when evaluating day 20 with horizons=(5, 10, 20)
            db_b = create_empty_schema_db(tmp, filename="c5_a04_disc.db")
            with closing(sqlite3.connect(db_b)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [("2330", "TSMC", "Semi", "TWSE"), ("2317", "HonHai", "Elec", "TWSE")],
                )
                k_rows = []
                i_rows = []
                for sid, base in (("2330", 100.0), ("2317", 50.0)):
                    for i, d_obj in enumerate(days):
                        mult = 1.65 if i >= 22 else 1.0
                        px = base * (1.0 + 0.002 * i) * mult
                        k_rows.append((sid, d_obj.isoformat(), px, px * 1.01, px * 0.99, px, 2500, 60.0 if i == 20 else 30.0, 45.0))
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

            rep_disc = strategy_regression.run_full_strategy_regression(
                db_b,
                start_date=days[20].isoformat(),
                end_date=days[20].isoformat(),
                strategies=["strategy_lab:market_view", "seven_factors"],
                horizons=(5, 10, 20),
            )
            for sid_name in ("strategy_lab:market_view", "seven_factors"):
                st = rep_disc["strategies"][sid_name]
                self.assertEqual(st["data_window"]["signal_count"], 0, f"ghost disc signal in {sid_name}")
                self.assertEqual(st["horizons"]["5d"]["sample_count"], 0)
                self.assertEqual(st["skipped_counts"]["discontinuity_quarantine"], 2, f"wrong disc count in {sid_name}")
                self.assertEqual(st["portfolio_diagnostics"]["distinct_stocks"], 0)

    # ------------------------------------------------------------------
    # GAP-C5-A05: pattern_rankings start_date warmup (1050 bars) & perf guard
    # ------------------------------------------------------------------
    def test_c5_a05_pattern_rankings_start_date_warmup_and_non_pattern_perf_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c5_a05_pattern_w.db")
            days = _trading_days(date(2022, 8, 1), 855)
            eval_d = days[849]  # breakout bar; 5 forward bars remain so outcome completes
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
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
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.commit()

            # 1) Direct pattern_ranker detects weekly double_bottom on eval_d
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    pit_direct = pattern_ranker.compute_pattern_rankings_pit(db, eval_d, top_n=20, min_volume=0)
                    direct_w_keys = {
                        f"{s['timeframe']}:{s['direction']}:{s['pattern_id']}"
                        for s in pit_direct["sections"]
                    }
                    self.assertIn("W:bullish:double_bottom", direct_w_keys)

                    # 2) Verify non-pattern default warmup stays 420 calendar days (perf guard!)
                    tables, cols = strategy_regression._inspect_schema(db)
                    pidx_default, _, _, _ = strategy_regression._load_kline_and_price_index(
                        db, tables, cols, as_of=days[-1], start_date=eval_d, include_adjusted=False
                    )
                    self.assertGreaterEqual(pidx_default.all_dates_iso[0], (eval_d - timedelta(days=420)).isoformat())
            finally:
                eng.dispose()

            # 3) start_date-bounded strategy_regression detects the exact same weekly double_bottom
            rep = strategy_regression.run_full_strategy_regression(
                db_path,
                start_date=eval_d.isoformat(),
                end_date=eval_d.isoformat(),
                strategies=["pattern_rankings"],
                horizons=(1, 5),
            )
            pr = rep["strategies"]["pattern_rankings"]
            self.assertIn("pattern:W:bullish:double_bottom", pr["sub_buckets"])
            self.assertGreaterEqual(pr["sub_buckets"]["pattern:W:bullish:double_bottom"]["horizons"]["1d"]["sample_count"], 1)

    # ------------------------------------------------------------------
    # GAP-C5-A06: stock_capital_snapshot MIN(date) & pattern_backtester prior CTE
    # ------------------------------------------------------------------
    def test_c5_a06_capital_snapshot_budget_and_pattern_backtester_prior_cte(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Part A: strategy_regression valuation_engine vs zero-share & corrupt-date stock_capital_snapshot
            # Populate 6 full years of monthly_revenue (2019-01..2024-12) so sorted_avails[11] = 2020-01-10
            # is strictly earlier than real_cap_start = days_5y[-45] (2024-10-24), ensuring cap_first_by_sid
            # truly governs max(cap_first_by_sid, sorted_avails[11]).
            days_5y = _trading_days(date(2020, 1, 2), 1300)
            sids_13 = [f"{2300 + i:04d}" for i in range(13)]
            real_cap_start = days_5y[-45]

            db_clean = create_empty_schema_db(tmp, filename="c5_a06_clean.db")
            with closing(sqlite3.connect(db_clean)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [(s, f"S{s}", "Semi", "TWSE") for s in sids_13],
                )
                prices_13 = [40.0, 45.0, 50.0, 55.0, 60.0, 100.0, 105.0, 110.0, 150.0, 160.0, 170.0, 180.0, 190.0]
                k_rows = [
                    (s, d.isoformat(), px, px * 1.01, px * 0.99, px, 2000)
                    for s, px in zip(sids_13, prices_13)
                    for d in days_5y
                ]
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    k_rows,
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

            # Isolated delta copy 1: early corrupt-share rows on 2020-01-02 (kills positive/finite share-filter reverts)
            db_zero_share = Path(tmp) / "c5_a06_zero_share.db"
            shutil.copy2(db_clean, db_zero_share)
            with closing(sqlite3.connect(db_zero_share)) as conn:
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

            # Isolated delta copy 2: BOTH '' AND '2020-02-30' with positive shares across ALL 13 stocks
            # (kills SQL MIN(date) reverts both with and without GLOB)
            db_corrupt_dates = Path(tmp) / "c5_a06_corrupt_dates.db"
            shutil.copy2(db_clean, db_corrupt_dates)
            with closing(sqlite3.connect(db_corrupt_dates)) as conn:
                corrupt_date_rows = []
                for s in sids_13:
                    corrupt_date_rows.append((s, "", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"))
                    corrupt_date_rows.append((s, "2020-02-30", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-01T00:00:00Z"))
                conn.executemany(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                    corrupt_date_rows,
                )
                conn.commit()

            rep_clean = strategy_regression.run_full_strategy_regression(
                db_clean, strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40
            )
            rep_zero = strategy_regression.run_full_strategy_regression(
                db_zero_share, strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40
            )
            rep_dates = strategy_regression.run_full_strategy_regression(
                db_corrupt_dates, strategies=["valuation_engine"], horizons=(1, 5), max_eval_dates=40
            )
            vc = rep_clean["strategies"]["valuation_engine"]
            vz = rep_zero["strategies"]["valuation_engine"]
            vd = rep_dates["strategies"]["valuation_engine"]
            self.assertEqual(vc["status"], "ready")
            self.assertEqual(vc["data_window"]["first_date"], real_cap_start.isoformat())
            for label, vx in (("zero_share", vz), ("corrupt_dates", vd)):
                self.assertEqual(vx["status"], "ready", f"{label} status")
                self.assertEqual(vx["data_window"]["first_date"], real_cap_start.isoformat(), f"{label} first_date")
                self.assertEqual(vx["data_window"]["sampling_stride"], vc["data_window"]["sampling_stride"], f"{label} stride")
                self.assertEqual(vx["data_window"]["evaluated_dates"], vc["data_window"]["evaluated_dates"], f"{label} evaluated_dates")
                self.assertGreater(vx["data_window"]["signal_count"], 0, f"{label} signal_count > 0")
                self.assertEqual(vx["data_window"]["signal_count"], vc["data_window"]["signal_count"], f"{label} signal_count")

            # Part B: pattern_backtester._bulk_kline_index prior CTE & _future_bars with '2026-02-30' and garbage suffix
            db_pb = create_empty_schema_db(tmp, filename="c5_a06_pb.db")
            with closing(sqlite3.connect(db_pb)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [("2330", "TSMC", "Semi", "TWSE"), ("2317", "HonHai", "Elec", "TWSE")],
                )
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                    [
                        # 2330: +60% jump from 2026-02-26 (100) to 2026-03-02 (160) with corrupt 2026-02-30 & garbage suffix in between
                        ("2330", "2026-02-26", 100.0, 101.0, 99.0, 100.0, 2000),
                        ("2330", "2026-02-27garbage", 155.0, 156.0, 154.0, 155.0, 2000),
                        ("2330", "2026-02-30", 155.0, 156.0, 154.0, 155.0, 2000),
                        ("2330", "2026-03-02", 160.0, 161.0, 159.0, 160.0, 2000),
                        ("2330", "2026-03-03", 162.0, 165.0, 161.0, 164.0, 2000),
                        ("2330", "2026-03-04", 164.0, 166.0, 163.0, 165.0, 2000),
                        # 2317 (positive control): continuous +2% bar with same corrupt 2026-02-30
                        ("2317", "2026-02-26", 100.0, 101.0, 99.0, 100.0, 2000),
                        ("2317", "2026-02-30", 101.0, 102.0, 100.0, 101.0, 2000),
                        ("2317", "2026-03-02", 102.0, 103.0, 101.0, 102.0, 2000),
                        ("2317", "2026-03-02 00:00:00", 102.0, 103.0, 101.0, 102.0, 2000),
                        ("2317", "2026-03-03", 103.0, 105.0, 102.0, 104.0, 2000),
                        ("2317", "2026-03-04", 104.0, 106.0, 103.0, 105.0, 2000),
                    ],
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pattern_rank_history (
                        as_of TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        pattern_id TEXT NOT NULL,
                        rank_no INTEGER NOT NULL,
                        stock_id TEXT NOT NULL,
                        name TEXT,
                        confidence REAL,
                        score REAL,
                        last_anchor_date TEXT,
                        close_price REAL,
                        volume REAL,
                        entry_price REAL,
                        target_price REAL,
                        stop_loss REAL,
                        volume_ratio REAL,
                        volume_confirmed INTEGER,
                        source TEXT,
                        pattern_json TEXT,
                        computed_at TEXT,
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

            eng = create_engine(f"sqlite:///{db_pb}")
            try:
                with Session(eng) as db:
                    idx = pattern_backtester._bulk_kline_index(
                        db, ["2330", "2317"], "2026-03-02", include_signal_context=True
                    )
                    self.assertEqual(idx["2330"][0][0], "2026-02-26")
                    self.assertEqual(idx["2330"][1][0]["close"], 100.0)
                    # Deduplicated 2026-03-02 for 2317
                    self.assertEqual(idx["2317"][0], ["2026-02-26", "2026-03-02", "2026-03-03", "2026-03-04"])
                    # Sibling _future_bars ignores 2026-03-02 00:00:00 timestamp and returns 2026-03-03..04
                    fb = pattern_backtester._future_bars(db, "2317", "2026-03-02", 2)
                    self.assertEqual([r["date"] for r in fb], ["2026-03-03", "2026-03-04"])
                    # Sibling include_signal_context=False also excludes same-day 2026-03-02 00:00:00
                    idx_no_ctx = pattern_backtester._bulk_kline_index(
                        db, ["2317"], "2026-03-02", include_signal_context=False
                    )
                    self.assertEqual(idx_no_ctx["2317"][0], ["2026-03-03", "2026-03-04"])

                    bt = pattern_backtester.run_pattern_rank_backtest(
                        db,
                        start_date=date(2026, 3, 2),
                        end_date=date(2026, 3, 2),
                        hold_days=1,
                        apply_costs=True,
                        include_weighted=False,
                        persist=False,
                    )
                    # 2330 quarantined (+60% jump detected!), 2317 executed cleanly (positive control!)
                    self.assertEqual(bt["summary"]["trade_count"], 1)
                    self.assertEqual(bt["skipped_breakdown"]["discontinuity_quarantine"], 1)
                    self.assertEqual(bt["top_trades"][0]["stock_id"], "2317")
            finally:
                eng.dispose()

    # ------------------------------------------------------------------
    # GAP-C5-B01: strategy_optimizer avoid-direction screener IC sign parity
    # ------------------------------------------------------------------
    def test_c5_b01_optimizer_avoid_screener_ic_sign_parity(self) -> None:
        # 10 stocks across 280 trading days (2 calendar years) so we cover BOTH split_sample and walk_forward!
        days_wf = _trading_days(date(2024, 1, 2), 280)
        sids_10 = [f"{2300 + i:04d}" for i in range(10)]
        series_map: dict[str, strategy_regression.StockPriceSeries] = {}
        for rank_i, sid in enumerate(sids_10):
            # rank_i=0 has lowest risk score (10) -> BEST forward return (+4.5%)
            # rank_i=9 has highest risk score (100) -> WORST forward return (-4.5%)
            # Construct alternating daily closes so 5d open->close return monotonically decreases with rank_i.
            n_d = len(days_wf)
            d_list = [d.isoformat() for d in days_wf]
            ords = np.array([d.toordinal() for d in days_wf], dtype=np.int32)
            daily_drift = (0.045 - 0.01 * rank_i) / 5.0
            opens = np.full(n_d, 100.0, dtype=np.float64)
            closes = np.full(n_d, 100.0 * (1.0 + daily_drift * 5.0), dtype=np.float64)
            highs = np.maximum(opens, closes) * 1.005
            lows = np.minimum(opens, closes) * 0.995
            vols = np.full(n_d, 2000.0, dtype=np.float64)
            disc = np.zeros(n_d, dtype=bool)
            seg = np.zeros(n_d, dtype=np.int32)
            series_map[sid] = strategy_regression.StockPriceSeries(
                stock_id=sid,
                dates=d_list,
                date_to_idx={d_s: j for j, d_s in enumerate(d_list)},
                date_ordinals=ords,
                opens=opens,
                highs=highs,
                lows=lows,
                closes=closes,
                volumes=vols,
                discontinuity=disc,
                segment_id=seg,
                eval_opens=opens,
                eval_highs=highs,
                eval_lows=lows,
                eval_closes=closes,
                eval_discontinuity=disc,
                eval_segment_id=seg,
                adjusted_applied=False,
            )
        pidx = strategy_regression.ForwardPriceIndex(series_map)

        def _make_avoid_recs(eval_days: list[date]) -> list[tuple[str, str, str, float, bool]]:
            recs = []
            for d_obj in eval_days:
                d_iso = d_obj.isoformat()
                for rank_i, sid in enumerate(sids_10):
                    risk_score = 10.0 * (rank_i + 1)
                    recs.append((d_iso, sid, "avoid", risk_score, True))
            return recs

        # 1) split_sample for both next_day_pressure and high_risk
        split_days = days_wf[:20]
        split_recs = _make_avoid_recs(split_days)
        for strat_id in ("next_day_pressure", "high_risk"):
            entry, _, _ = strategy_optimizer._evaluate_screener_grid(
                strat_id,
                primary_horizon=5,
                eval_dates=split_days,
                total_window_dates=len(split_days),
                sampling_stride=1,
                grid_configs=[{"config_id": "base", "coord": (0, 0), "params": {}, "records": split_recs}],
                price_index=pidx,
                daily_bench_by_h={5: {}},
                use_adjusted=False,
                pit_caveats=[],
            )
            self.assertEqual(entry["evaluation_mode"], "split_sample")
            cs = entry["baseline_cross_sectional"]
            self.assertIsNotNone(cs)
            self.assertAlmostEqual(float(cs["pearson_ic"]), 1.0, places=3, msg=f"{strat_id} split pearson_ic")
            self.assertAlmostEqual(float(cs["spearman_rank_ic"]), 1.0, places=3, msg=f"{strat_id} split spearman")
            self.assertGreater(float(cs["top_bottom_spread_pct"]), 5.0, msg=f"{strat_id} split spread")

        # 2) walk_forward (>=250 days, >=2 years) for next_day_pressure
        wf_days = days_wf[:265]
        wf_recs = _make_avoid_recs(wf_days)
        entry_wf, _, _ = strategy_optimizer._evaluate_screener_grid(
            "next_day_pressure",
            primary_horizon=5,
            eval_dates=wf_days,
            total_window_dates=len(wf_days),
            sampling_stride=1,
            grid_configs=[{"config_id": "base", "coord": (0, 0), "params": {}, "records": wf_recs}],
            price_index=pidx,
            daily_bench_by_h={5: {}},
            use_adjusted=False,
            pit_caveats=[],
        )
        self.assertEqual(entry_wf["evaluation_mode"], "walk_forward")
        cs_wf = entry_wf["baseline_cross_sectional"]
        self.assertIsNotNone(cs_wf)
        self.assertAlmostEqual(float(cs_wf["pearson_ic"]), 1.0, places=3)
        self.assertAlmostEqual(float(cs_wf["spearman_rank_ic"]), 1.0, places=3)
        self.assertGreater(float(cs_wf["top_bottom_spread_pct"]), 5.0)

        # 3) Exact sign parity with strategy_regression._evaluate_signal_records_strategy
        sr_recs = [
            strategy_regression.SignalRecord(
                strategy_id="next_day_pressure",
                stock_id=sid,
                signal_date=d_iso,
                direction="avoid",
                score=sc,
                include_in_primary=True,
                include_in_ic=True,
            )
            for d_iso, sid, _, sc, _ in split_recs
        ]
        sr_res = strategy_regression._evaluate_signal_records_strategy(
            "next_day_pressure",
            sr_recs,
            [d.isoformat() for d in split_days],
            pidx,
            horizons=(5,),
            daily_bench_by_h={5: {}},
            regime_by_date={},
            pit_caveats=[],
            use_adjusted=False,
            enable_cross_sectional=True,
        )
        sr_cs = sr_res["cross_sectional"]
        self.assertAlmostEqual(float(sr_cs["spearman_rank_ic"]), float(cs["spearman_rank_ic"]), places=3)
        self.assertAlmostEqual(float(sr_cs["pearson_ic"]), float(cs["pearson_ic"]), places=3)

        # 4) Positive control: directional screener (generate_signal) with bullish-signed scores is NOT negated
        dir_recs = [
            (d_obj.isoformat(), sid, "long", 10.0 * (10 - rank_i), True)
            for d_obj in split_days
            for rank_i, sid in enumerate(sids_10)
        ]
        entry_dir, _, _ = strategy_optimizer._evaluate_screener_grid(
            "generate_signal",
            primary_horizon=5,
            eval_dates=split_days,
            total_window_dates=len(split_days),
            sampling_stride=1,
            grid_configs=[{"config_id": "base", "coord": (0, 0), "params": {}, "records": dir_recs}],
            price_index=pidx,
            daily_bench_by_h={5: {}},
            use_adjusted=False,
            pit_caveats=[],
        )
        cs_dir = entry_dir["baseline_cross_sectional"]
        self.assertIsNotNone(cs_dir)
        self.assertAlmostEqual(float(cs_dir["spearman_rank_ic"]), 1.0, places=3)

        # 5) Boolean score guard: bool True on worst-performing stock must be ignored (not cast to float 1.0)
        bool_poison_recs = list(split_recs) + [
            (d_obj.isoformat(), sids_10[-1], "avoid", True, False)
            for d_obj in split_days
        ]
        entry_bool, _, _ = strategy_optimizer._evaluate_screener_grid(
            "next_day_pressure",
            primary_horizon=5,
            eval_dates=split_days,
            total_window_dates=len(split_days),
            sampling_stride=1,
            grid_configs=[{"config_id": "base", "coord": (0, 0), "params": {}, "records": bool_poison_recs}],
            price_index=pidx,
            daily_bench_by_h={5: {}},
            use_adjusted=False,
            pit_caveats=[],
        )
        cs_bool = entry_bool["baseline_cross_sectional"]
        self.assertIsNotNone(cs_bool)
        self.assertAlmostEqual(float(cs_bool["spearman_rank_ic"]), 1.0, places=3)

    # ------------------------------------------------------------------
    # GAP-C5-B02: strategy_optimizer stock_capital_snapshot corrupt date & zero-share guard
    # ------------------------------------------------------------------
    def test_c5_b02_optimizer_valuation_capital_corrupt_dates_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            days = _trading_days(date(2025, 1, 2), 60)
            real_cap_start = days[20]  # 2025-01-30 -> 40 eligible trading days
            sids_6 = [f"{2300 + i:04d}" for i in range(6)]
            rev_months = [(2023, 12)] + [(2024, m) for m in range(1, 12)]

            def _build_ps_db(fname: str, *, corrupt: bool) -> Path:
                p = create_empty_schema_db(tmp, filename=fname)
                with closing(sqlite3.connect(p)) as conn:
                    conn.executemany(
                        "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                        [(s, f"S{s}", "Semi", "TWSE") for s in sids_6],
                    )
                    conn.executemany(
                        "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                        [
                            (s, d.isoformat(), 100.0 + idx * 0.2, 101.0 + idx * 0.2, 99.0 + idx * 0.2, 100.5 + idx * 0.2, 2000)
                            for s in sids_6
                            for idx, d in enumerate(days)
                        ],
                    )
                    # sorted_avails[11] = 2024-12-10 < days[0] < real_cap_start so cap_first_by_sid governs window start
                    rev_rows = [
                        (s, date(yr, mo, 28).isoformat(), yr, mo, 400_000_000.0)
                        for s in sids_6
                        for yr, mo in rev_months
                    ]
                    conn.executemany(
                        "INSERT INTO monthly_revenue(stock_id,date,revenue_year,revenue_month,revenue) VALUES (?,?,?,?,?)",
                        rev_rows,
                    )
                    cap_rows = [
                        (s, real_cap_start.isoformat(), 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z")
                        for s in sids_6
                    ]
                    if corrupt:
                        # Inject BOTH '' AND '2020-02-30' across ALL 6 stocks + early zero/negative-share placeholders on days[0]
                        for s in sids_6:
                            cap_rows.append((s, "", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                            cap_rows.append((s, "2020-02-30", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                        cap_rows.append((sids_6[0], days[0].isoformat(), 0.0, None, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                        cap_rows.append((sids_6[1], days[0].isoformat(), -50.0, 0.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                    conn.executemany(
                        "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                        cap_rows,
                    )
                    conn.commit()
                return p

            db_ok = _build_ps_db("c5_b02_ok.db", corrupt=False)
            db_bad = _build_ps_db("c5_b02_bad.db", corrupt=True)
            cal_ok = strategy_optimizer.run_walk_forward_calibration(db_ok, as_of=days[-1].isoformat())
            cal_bad = strategy_optimizer.run_walk_forward_calibration(db_bad, as_of=days[-1].isoformat())
            v_ok = cal_ok["screener_calibration"]["valuation_engine"]
            v_bad = cal_bad["screener_calibration"]["valuation_engine"]
            self.assertEqual(int(v_ok["evaluated_trading_days"]), 40)
            self.assertEqual(v_bad["evaluated_trading_days"], v_ok["evaluated_trading_days"])
            self.assertIsNone(v_bad.get("reason"))

    # ------------------------------------------------------------------
    # GAP-C5-B03: export_strategy_research diagnostics & strict --as-of
    # ------------------------------------------------------------------
    def test_c5_b03_export_strategy_research_diagnostics_and_strict_as_of(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = create_empty_schema_db(tmp, filename="c5_b03.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
                conn.execute("INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES ('2330','2026-04-15',100,102,99,101,2000)")
                conn.commit()

            malformed_cases: list[tuple[str, object, type[Exception]]] = [
                ("list_payload", ["not-a-dict"], RuntimeError),
                ("bad_decision_row", {"status": "ready", "stock_decisions": ["bad_row"]}, RuntimeError),
                ("bad_family_row", {"status": "ready", "families": ["bad_fam"], "stock_decisions": []}, RuntimeError),
                ("bad_current_count", {"status": "ready", "current_count": "not_an_int", "stock_decisions": []}, RuntimeError),
                (
                    "nan_and_nested_bad",
                    {
                        "status": "ready",
                        "current_count": True,
                        "evidence_policy": {"bad": float("nan")},
                        "families": [{"family": "breakout", "metrics": {"avg": float("inf")}, "selections": ["bad"]}],
                        "stock_decisions": [{"stock_id": "2330", "market_view": "bad"}],
                    },
                    ValueError,  # _write_json on full payload rejects NaN; summary must still sanitize & write!
                ),
            ]
            for idx, (label, bad_payload, expected_exc) in enumerate(malformed_cases):
                out_dir = root / f"out_{idx}_{label}"
                step_md = out_dir / "step_summary.md"

                def _reject(_p, _n, _ids):
                    raise RuntimeError("validator rejected payload")

                with self.assertRaises(expected_exc) as ctx:
                    export_strategy_research.export_strategy_research(
                        db_path,
                        out_dir,
                        min_stock_count=1,
                        payload_builder=lambda _db, _d, p=bad_payload: p,
                        payload_validator=_reject,
                        github_step_summary=step_md,
                    )
                if expected_exc is RuntimeError:
                    self.assertIn("validator rejected payload", str(ctx.exception))
                summary_path = out_dir / "strategy-research-summary.json"
                self.assertTrue(summary_path.is_file(), f"missing summary for {label}")
                self.assertTrue(step_md.is_file(), f"missing step summary for {label}")
                parsed = json.loads(summary_path.read_text(encoding="utf-8"))
                self.assertEqual(parsed["status"], "failed", f"expected failed status for {label}")
                self.assertTrue(parsed["validation_error"])
                self.assertEqual(parsed["decisions"]["current_signal_count"], 0)
                # Strict JSON check (zero NaN/Inf)
                json.dumps(parsed, allow_nan=False)

            # Positive control: clean payload succeeds cleanly
            ok_dir = root / "out_ok"
            ok_summary = export_strategy_research.export_strategy_research(
                db_path,
                ok_dir,
                min_stock_count=1,
                payload_builder=lambda _db, _d: {"status": "ready", "current_count": 3, "stock_decisions": []},
                payload_validator=lambda _p, _n, _ids: {"strategy_lab_status": "ready"},
            )
            self.assertEqual(ok_summary["status"], "passed")
            self.assertEqual(ok_summary["decisions"]["current_signal_count"], 3)

            # Strict --as-of validation rejects ISO week, compact, impossible, and empty strings
            for bad_date in ("2026-W16-3", "20260415", "2026-02-30", ""):
                with self.assertRaises(ValueError, msg=f"accepted bad --as-of {bad_date!r}"):
                    export_strategy_research.main(
                        ["--database", str(db_path), "--output-dir", str(root / "bad_cli"), "--as-of", bad_date]
                    )
            self.assertEqual(export_strategy_research._parse_strict_iso_date("2026-04-15"), date(2026, 4, 15))

    # ------------------------------------------------------------------
    # GAP-C5-B04: validate_strategy_lab_payload duplicate stock_id no-shadow
    # ------------------------------------------------------------------
    def test_c5_b04_validate_strategy_lab_payload_duplicate_stock_id_no_shadow(self) -> None:
        # 1) Unsafe quarantined entry shadowed by later normal entry for same stock_id="2000"
        payload, stock_ids = _make_valid_strategy_lab_payload(120)
        unsafe_quarantined_entry = {
            "stock_id": "2000",
            "decision": "buy_on_confirmation",
            "is_active_signal": True,
            "entry": {"range": [100.0, 105.0]},
            "exit": {"stop": 95.0, "targets": [115.0]},
            "research_quality": {"status": "quarantined"},
            "market_view": {
                "stance": "bullish",
                "score": 40.0,
                "coverage_ratio": 0.5,
                "confidence": "high",
                "quality_status": "quarantined",
            },
        }
        payload["stock_decisions"].insert(0, unsafe_quarantined_entry)
        with self.assertRaises(RuntimeError) as ctx:
            export_static_api.validate_strategy_lab_payload(payload, 120, stock_ids)
        msg = str(ctx.exception)
        self.assertIn("duplicate_decisions=True", msg)
        self.assertIn("unsafe_quarantined=['2000']", msg)

        # 2) Benign duplicate entry with full 120/120 coverage still fails closed on duplicate_decisions=True
        payload_dup_benign, stock_ids_b = _make_valid_strategy_lab_payload(120)
        payload_dup_benign["stock_decisions"].append(dict(payload_dup_benign["stock_decisions"][0]))
        with self.assertRaisesRegex(RuntimeError, "duplicate_decisions=True"):
            export_static_api.validate_strategy_lab_payload(payload_dup_benign, 120, stock_ids_b)

        # 2b) Whitespace-padded duplicate " 2000 " colliding with "2000" also fails closed on duplicate_decisions=True
        payload_dup_ws, stock_ids_ws = _make_valid_strategy_lab_payload(120)
        ws_dup = dict(payload_dup_ws["stock_decisions"][0])
        ws_dup["stock_id"] = " 2000 "
        payload_dup_ws["stock_decisions"].append(ws_dup)
        with self.assertRaisesRegex(RuntimeError, "duplicate_decisions=True"):
            export_static_api.validate_strategy_lab_payload(payload_dup_ws, 120, stock_ids_ws)

        # 2c) Out-of-universe "9999" unsafe quarantined trade plan is still caught by raw-row inspection
        payload_oou, stock_ids_oou = _make_valid_strategy_lab_payload(120)
        oou_unsafe = dict(unsafe_quarantined_entry)
        oou_unsafe["stock_id"] = "9999"
        payload_oou["stock_decisions"].append(oou_unsafe)
        with self.assertRaisesRegex(RuntimeError, r"unsafe_quarantined=\['9999'\]"):
            export_static_api.validate_strategy_lab_payload(payload_oou, 120, stock_ids_oou)

        # 3) Backwards compatibility: 995 copies of single stock still reports decisions=1/1000
        payload_995, _ = _make_valid_strategy_lab_payload(120)
        payload_995["stock_decisions"] = [
            {
                "stock_id": "2330",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.5},
            }
            for _ in range(995)
        ]
        with self.assertRaisesRegex(RuntimeError, "decisions=1/1000"):
            export_static_api.validate_strategy_lab_payload(payload_995, 1000)

        # 4) Positive control: clean 120-stock payload with 1 safely quarantined stock passes
        payload_clean, stock_ids_c = _make_valid_strategy_lab_payload(120)
        payload_clean["stock_decisions"][0] = {
            "stock_id": "2000",
            "decision": "wait_for_signal",
            "is_active_signal": False,
            "entry": {"range": []},
            "exit": {"stop": None, "targets": []},
            "research_quality": {"status": "quarantined"},
            "market_view": {
                "stance": "bearish",
                "score": -10.0,
                "coverage_ratio": 0.0,
                "confidence": "low",
                "quality_status": "quarantined",
            },
        }
        out = export_static_api.validate_strategy_lab_payload(payload_clean, 120, stock_ids_c)
        self.assertEqual(out["strategy_lab_status"], "ready")
        self.assertEqual(out["strategy_lab_decision_count"], 120)
        self.assertEqual(out["strategy_lab_quarantined_decision_count"], 1)


if __name__ == "__main__":
    unittest.main()
