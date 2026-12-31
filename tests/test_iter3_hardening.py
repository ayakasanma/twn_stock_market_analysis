"""White-box unit tests for Iteration 3 & 3b adversarial hardening (all 16 Domain A & Domain B gaps + sibling gates)."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import tempfile
import unittest
import warnings
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services import (
    backtest,
    entry_signal,
    key_branch_analyzer,
    pattern_backtester,
    pattern_ranker,
    strategy_lab,
    strategy_optimizer,
    strategy_regression,
)
from scripts import export_static_api
from scripts.ops import oci_bootstrap_contract, oci_pipeline, oci_shadow_acceptance


def _trading_days(start: date, count: int) -> list[date]:
    out: list[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


class TestIter3WhiteBoxHardening(unittest.TestCase):
    def test_gap_c3_a01_pattern_ranker_private_helpers_on_poisoned_data(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(
                text(
                    "CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
                )
            )
            db.execute(text("INSERT INTO kline_technical VALUES ('2026-04-10', '2330', 100, 102, 99, 101, 1000)"))
            db.execute(text("INSERT INTO kline_technical VALUES ('2099-01-01', '2330', 'N/A', 'N/A', 'N/A', 'N/A', 'N/A')"))
            db.execute(text("INSERT INTO kline_technical VALUES ('2099-02-02', '2330', 1e999, 1e999, 1e999, 1e999, 1e999)"))
            db.execute(text("INSERT INTO kline_technical VALUES ('2099-03-03', '2330', NULL, NULL, NULL, 101, 0)"))
            db.execute(text("INSERT INTO kline_technical VALUES ('2099-99-99', '2330', 100, 102, 99, 101, 1000)"))
            db.commit()
            self.assertEqual(pattern_ranker._latest_kline_date(db), date(2026, 4, 10))

        # Positive control: valid numeric score & confidence contribute properly
        self.assertEqual(
            pattern_ranker._weighted_signal_score({"score": 0.8, "confidence": 0.5}, {"success_rate": "70%"}),
            round(0.8 * 0.45 + 0.5 * 0.40 + 0.7 * 0.15, 4),
        )
        self.assertEqual(
            pattern_ranker._weighted_signal_score({"score": "N/A", "confidence": float("inf")}, {"success_rate": "70%"}),
            round(0.7 * 0.15, 4),
        )
        self.assertEqual(
            pattern_ranker._weighted_signal_score({"score": True, "confidence": float("nan")}, {}),
            round(0.6 * 0.15, 4),
        )

    def test_gap_c3_a02_and_a08_cost_helpers_overflow_safe(self) -> None:
        for fn in (strategy_lab._net_long_return, backtest._apply_tw_long_costs):
            val = fn(1.797e308, 1.797e308)
            self.assertTrue(math.isfinite(val))
            self.assertAlmostEqual(val, -0.7848, places=3)
            # Positive control on normal return
            self.assertAlmostEqual(fn(100.0, 110.0), 9.1952, places=3)
            self.assertTrue(math.isnan(fn(0.0, 100.0)))
            self.assertTrue(math.isnan(fn(float("inf"), 100.0)))
            self.assertTrue(math.isnan(fn(True, 100.0)))
            self.assertTrue(math.isnan(fn(1e-200, 1e200)))
            self.assertTrue(math.isnan(fn(1.0, 1e307)))

    def test_gap_c3_a02_strategy_source_watermark_handles_inf_and_overflow(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(
                text(
                    "CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
                )
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('2026-04-10', '2330', 1e308, 1e308, 1e308, 1e308, 1000), "
                    "('2026-04-11', '2330', 1e308, 1e308, 1e308, 1e308, 1e999), "
                    "(X'39393939', '2330', 100, 100, 100, 100, 50)"
                )
            )
            db.commit()
            wm = strategy_lab._strategy_source_watermark(db)
            dumped = json.dumps(wm, allow_nan=False)
            self.assertIsInstance(dumped, str)
            kt = wm["kline_technical"]
            self.assertEqual(kt["last_date"], "2026-04-11")
            # SQL typeof/ABS<9e999 guard excludes 1e999 volume while keeping valid rows (1000 + 50, weighted 2*1000 + 4*50)
            self.assertEqual(kt["value_sums"]["volume"], 1050.0)
            self.assertEqual(kt["weighted_sums"]["volume"], 2200.0)
            self.assertIsNone(kt["weighted_sums"]["open"])
            open_sum = kt["value_sums"]["open"]
            self.assertTrue(open_sum is None or math.isfinite(open_sum))

    def test_gap_c3_a05_apply_current_chip_confirmations_sanitizes_inf_factors(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            with patch(
                "backend.services.strategy_lab.bulk_branch_nets",
                return_value={
                    "2330": {5: float("-inf"), "main_5d_vol_pct": float("nan")},
                    "2317": {5: 100.0, "main_5d_vol_pct": 2.0},
                    "2454": {5: -100.0, "main_5d_vol_pct": -2.5},
                },
            ), patch(
                "backend.services.strategy_lab.bulk_institutional_5d_net",
                return_value={
                    "2330": {"inst_5d_net_lots": float("inf"), "inst_5d_vol_pct": float("-inf"), "is_fresh": True},
                    "2317": {"inst_5d_net_lots": 50.0, "inst_5d_vol_pct": 1.2, "is_fresh": True},
                    "2454": {"inst_5d_net_lots": -60.0, "inst_5d_vol_pct": -1.8, "is_fresh": True},
                },
            ), patch(
                "backend.services.strategy_lab.bulk_custodian_structure",
                return_value={
                    "2330": {"available": True, "small_people_change": float("-inf")},
                    "2317": {"available": True, "small_people_change": -50.0},
                    "2454": {"available": True, "small_people_change": -20.0},
                },
            ), patch(
                "backend.services.strategy_lab.bulk_custodian_change",
                return_value={
                    "2330": {"delta": float("nan")},
                    "2317": {"delta": -20.0},
                    "2454": {"delta": -10.0},
                },
            ), patch(
                "backend.services.strategy_lab.bulk_trust_metrics",
                return_value={
                    "2330": {"net_2d_lots": float("-inf"), "trust_2d_vol_pct": float("-inf"), "is_fresh": True},
                    "2317": {"net_2d_lots": 30.0, "trust_2d_vol_pct": 1.0, "is_fresh": True},
                    "2454": {"net_2d_lots": -30.0, "trust_2d_vol_pct": -1.5, "is_fresh": True},
                },
            ):
                res = strategy_lab._apply_current_chip_confirmations(
                    db,
                    date(2026, 4, 10),
                    [
                        {"stock_id": "2330", "decision": "buy_on_confirmation"},
                        {"stock_id": "2317", "decision": "buy_on_confirmation"},
                        {"stock_id": "2454", "decision": "buy_on_confirmation"},
                    ],
                )
        by_sid = {item["stock_id"]: item for item in res}
        self.assertEqual(len(by_sid), 3)

        # 2330: poisoned non-finite factors -> unknown/None, downgraded to wait_chip_confirmation, no exit alert
        r_bad = by_sid["2330"]
        self.assertEqual(r_bad["decision"], "wait_chip_confirmation")
        self.assertEqual(r_bad["final_decision"], "wait_chip_confirmation")
        self.assertEqual(r_bad["chip_confirmation"]["status"], "insufficient")
        factors = {f["id"]: f for f in r_bad["chip_confirmation"]["factors"]}
        for fid in ("capital_flow_5d", "tdcc_concentration"):
            self.assertEqual(factors[fid]["state"], "unknown")
            self.assertIsNone(factors[fid]["value"])
        legacy_factors = {f["id"]: f for f in r_bad["chip_confirmation"]["legacy_factors"]}
        for fid in ("main_5d_buy", "retail_selling", "custodian_accounts_decreasing"):
            self.assertEqual(legacy_factors[fid]["state"], "unknown")
            self.assertIsNone(legacy_factors[fid]["value"])
        self.assertFalse(r_bad["exit_alert"]["triggered"])
        for ef in r_bad["exit_alert"]["factors"]:
            self.assertEqual(ef["state"], "unknown")
            self.assertIsNone(ef["value"])

        # 2317: healthy positive control -> passes capital flow & TDCC concentration, retains buy_on_confirmation
        r_ok = by_sid["2317"]
        self.assertEqual(r_ok["chip_confirmation"]["status"], "pass")
        self.assertEqual(r_ok["decision"], "buy_on_confirmation")
        self.assertEqual(r_ok["final_decision"], "buy_on_confirmation")
        self.assertFalse(r_ok["exit_alert"]["triggered"])

        # 2454: meaningful negative branch + negative trust selling -> triggers exit alert & avoid_or_reduce
        r_exit = by_sid["2454"]
        self.assertTrue(r_exit["exit_alert"]["triggered"])
        self.assertEqual(r_exit["final_decision"], "avoid_or_reduce")

    def test_gap_c3_a06_reconcile_tranches_extreme_stop_no_inf(self) -> None:
        plan = {
            "buy_range": [1e308, 1.5e308],
            "risk_stop": 1.797e308,
            "tranches": [
                {"label": "1", "weight_pct": 30, "limit_price": 0},
                {"label": "2", "weight_pct": 30, "limit_price": 0},
                {"label": "3", "weight_pct": 40, "limit_price": 0},
            ],
        }
        entry_signal._reconcile_tranches(plan)
        for tr in plan["tranches"]:
            self.assertTrue(math.isfinite(tr["limit_price"]))
            self.assertEqual(tr["limit_price"], round(1.797e308, 2))

        # Positive control: normal buy range and stop compute exact descending tranche limits
        plan_ok = {
            "buy_range": [100.0, 105.0],
            "risk_stop": 95.0,
            "tranches": [
                {"label": "1", "weight_pct": 30, "limit_price": 0},
                {"label": "2", "weight_pct": 30, "limit_price": 0},
                {"label": "3", "weight_pct": 40, "limit_price": 0},
            ],
        }
        entry_signal._reconcile_tranches(plan_ok)
        self.assertEqual([tr["limit_price"] for tr in plan_ok["tranches"]], [105.0, 100.0, 98.0])

    def test_gap_c3_a07_key_branch_extreme_overflow_and_warnings(self) -> None:
        bdf = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-04-06", "2026-04-07", "2026-04-08"]),
                "buy": [1e308, 1e308, 0.0],
                "sell": [0.0, 1e308, 1e308],
                "net": [1e308, 0.0, -1e308],
            }
        )
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            rate, sample = key_branch_analyzer._overnight_flip_rate(bdf)
        self.assertEqual(len(w_rec), 0)
        self.assertEqual(sample, 2)
        self.assertIsNotNone(rate)
        self.assertAlmostEqual(rate, 1.0, places=6)

        # Case 1: finite forward return r=1e307 where avg*100 overflows -> samples_t1=1, win_rate_t1=100.0, edge_t1=None
        kdf_edge_inf = pd.DataFrame(
            {
                "open": [1.0, 1e-5, 1e302],
                "high": [1.0, 1e-5, 1e302],
                "low": [1.0, 1e-5, 1e302],
                "close": [1.0, 1e-5, 1e302],
                "volume": [1000.0, 1000.0, 1000.0],
            },
            index=pd.to_datetime(["2026-04-06", "2026-04-07", "2026-04-08"]),
        )
        ev_df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-04-06"]),
                "buy": [100.0],
                "sell": [0.0],
                "net": [100.0],
            }
        )
        ev = key_branch_analyzer._evaluate_branch_events(ev_df, kdf_edge_inf, fwd_days=(1,))
        self.assertEqual(ev["samples_t1"], 1)
        self.assertEqual(ev["win_rate_t1"], 100.0)
        self.assertIsNone(ev["edge_t1"])

        # Case 2: 105 events with r=1.75e306 where sum(arr)=inf, scaled sum(x/n_arr)=1.75e306 -> finite edge=1.75e308
        kdf_sum_inf = pd.DataFrame(
            {
                "open": [1.0, 1e-5, 1.75e301],
                "high": [1.0, 1e-5, 1.75e301],
                "low": [1.0, 1e-5, 1.75e301],
                "close": [1.0, 1e-5, 1.75e301],
                "volume": [1000.0, 1000.0, 1000.0],
            },
            index=pd.to_datetime(["2026-04-06", "2026-04-07", "2026-04-08"]),
        )
        ev_df_105 = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-04-06"] * 105),
                "buy": [100.0] * 105,
                "sell": [0.0] * 105,
                "net": [100.0] * 105,
            }
        )
        ev2 = key_branch_analyzer._evaluate_branch_events(ev_df_105, kdf_sum_inf, fwd_days=(1,))
        self.assertEqual(ev2["samples_t1"], 105)
        self.assertIsNotNone(ev2["edge_t1"])
        self.assertTrue(math.isclose(ev2["edge_t1"], 1.75e308, rel_tol=1e-6))

        # Case 3: positive control with normal 10% gain
        kdf_ok = pd.DataFrame(
            {
                "open": [100.0, 100.0, 110.0],
                "high": [100.0, 100.0, 110.0],
                "low": [100.0, 100.0, 110.0],
                "close": [100.0, 100.0, 110.0],
                "volume": [1000.0, 1000.0, 1000.0],
            },
            index=pd.to_datetime(["2026-04-06", "2026-04-07", "2026-04-08"]),
        )
        ev_ok = key_branch_analyzer._evaluate_branch_events(ev_df, kdf_ok, fwd_days=(1,))
        self.assertEqual(ev_ok["samples_t1"], 1)
        self.assertEqual(ev_ok["edge_t1"], 10.0)

    def test_gap_c3_a08_pattern_backtester_avg_and_median_overflow_safe(self) -> None:
        self.assertAlmostEqual(pattern_backtester._avg([1e308, 1e308]), 1e308, delta=1e300)
        self.assertAlmostEqual(pattern_backtester._median([1e308, 1e308]), 1e308, delta=1e300)
        self.assertIsNone(pattern_backtester._round(float("inf")))
        # Positive controls & bool/non-finite filtering
        self.assertEqual(pattern_backtester._avg([1.0, 3.0]), 2.0)
        self.assertEqual(pattern_backtester._avg([2.0, True, np.bool_(True), float("inf")]), 2.0)
        self.assertEqual(pattern_backtester._median([1.0, 3.0]), 2.0)
        self.assertEqual(pattern_backtester._median([1.0, 5.0, 9.0]), 5.0)
        self.assertEqual(pattern_backtester._round(1.23456), 1.2346)

    def test_gap_c3_a09_regression_private_helpers_parity_and_wipeout_mdd(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE institutional_daily (stock_id TEXT, date TEXT, name TEXT, buy REAL, sell REAL)"))
            db.execute(
                text(
                    "INSERT INTO institutional_daily VALUES "
                    "('2330', '2026-04-10', 'Foreign_Investor', 1e308, -1e308), "
                    "('2317', '2026-04-10', 'Foreign_Investor', 50000.0, 20000.0)"
                )
            )
            db.commit()
            bulk = strategy_regression._bulk_institutional_nets_exact_windows(
                db, date(2026, 4, 10), (1,), strict_recency=False
            )
            self.assertEqual(bulk["2330"][1], 0.0)
            self.assertEqual(bulk["2317"][1], 30.0)

        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            metrics = strategy_regression._compute_horizon_metrics_from_codes(
                np.array([1e200, 1e200, -100.0], dtype=np.float64),
                np.array([1e200, 1e200, -100.0], dtype=np.float64),
                np.array([0, 1, 2], dtype=np.int32),
                np.array([0, 1, 2], dtype=np.int32),
                np.array([True, True, True], dtype=bool),
                strategy_direction="long",
                horizon_days=1.0,
            )
            metrics_norm = strategy_regression._compute_horizon_metrics_from_codes(
                np.array([10.0, -20.0, 5.0], dtype=np.float64),
                np.array([10.0, -20.0, 5.0], dtype=np.float64),
                np.array([0, 1, 2], dtype=np.int32),
                np.array([0, 1, 2], dtype=np.int32),
                np.array([True, True, True], dtype=bool),
                strategy_direction="long",
                horizon_days=1.0,
            )
            ic_agg = strategy_regression._aggregate_ic_lists(
                [0.5, 0.6], [0.5, 0.6], [1e308, 1e308], [-1e308, -1e308], [1e308, 1e308]
            )
        self.assertEqual(len(w_rec), 0)
        self.assertEqual(metrics["sleeve_max_drawdown_pct"], -100.0)
        self.assertEqual(metrics_norm["sleeve_max_drawdown_pct"], -20.0)
        self.assertIsNotNone(ic_agg["top_quintile_return_pct"])
        self.assertLess(abs(ic_agg["top_quintile_return_pct"] - 1e308), 1e300)
        self.assertIsNotNone(ic_agg["bottom_quintile_return_pct"])
        self.assertLess(abs(ic_agg["bottom_quintile_return_pct"] + 1e308), 1e300)
        self.assertIsNotNone(ic_agg["top_bottom_spread_pct"])
        self.assertLess(abs(ic_agg["top_bottom_spread_pct"] - 1e308), 1e300)

    def test_gap_c2_i3_2_optimizer_private_helpers_zero_warnings_and_finite(self) -> None:
        days = _trading_days(date(2024, 1, 2), 10)
        n = len(days)
        # _compute_limit_masks(stock_codes, o_arr, h_arr, l_arr, c_arr, seg_arr) with near-DBL_MAX OHLC
        extreme_px = np.full(n, 1.79e308, dtype=np.float64)
        zeros = np.zeros(n, dtype=np.int32)
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            lim_up, lim_dn = strategy_optimizer._compute_limit_masks(
                zeros, extreme_px, extreme_px, extreme_px, extreme_px, zeros
            )
        self.assertEqual(len(w_rec), 0)
        self.assertEqual(lim_up.shape, (n,))
        self.assertEqual(lim_dn.shape, (n,))
        self.assertEqual(lim_up.dtype, np.bool_)
        self.assertEqual(lim_dn.dtype, np.bool_)
        self.assertFalse(bool(lim_up.any()))
        self.assertFalse(bool(lim_dn.any()))

        # Positive control: normal locked limit-up (day 1) & locked limit-down (day 2)
        lu_pos, ld_pos = strategy_optimizer._compute_limit_masks(
            np.zeros(3, dtype=np.int32),
            np.array([100.0, 110.0, 99.0], dtype=np.float64),
            np.array([101.0, 110.0, 99.0], dtype=np.float64),
            np.array([99.0, 110.0, 99.0], dtype=np.float64),
            np.array([100.0, 110.0, 99.0], dtype=np.float64),
            np.zeros(3, dtype=np.int32),
        )
        self.assertEqual(lu_pos.tolist(), [True, False, False])
        self.assertEqual(ld_pos.tolist(), [False, False, True])

        def _make_pidx(px_list: list[float]) -> strategy_regression.ForwardPriceIndex:
            px_arr = np.array(px_list, dtype=np.float64)
            disc_arr = np.zeros(n, dtype=bool)
            seg_arr = np.zeros(n, dtype=np.int32)
            ser = strategy_regression.StockPriceSeries(
                stock_id="2330",
                dates=[d.isoformat() for d in days],
                date_to_idx={d.isoformat(): i for i, d in enumerate(days)},
                date_ordinals=np.array([d.toordinal() for d in days], dtype=np.int32),
                opens=px_arr,
                highs=px_arr,
                lows=px_arr,
                closes=px_arr,
                volumes=np.full(n, 1000.0, dtype=np.float64),
                eval_opens=px_arr,
                eval_highs=px_arr,
                eval_lows=px_arr,
                eval_closes=px_arr,
                discontinuity=disc_arr,
                segment_id=seg_arr,
                eval_discontinuity=disc_arr,
                eval_segment_id=seg_arr,
            )
            return strategy_regression.ForwardPriceIndex(series_by_stock={"2330": ser})

        # _screener_forward_outcome: exercise ratio=inf (round(eo,8)>0!), gross=inf, near-DBL_MAX ratio slippage, and positive control
        with warnings.catch_warnings(record=True) as w_sc:
            warnings.simplefilter("always", RuntimeWarning)
            pidx_ratio_inf = _make_pidx([100.0, 1e-5] + [1e305] * (n - 2))
            self.assertIsNone(strategy_optimizer._screener_forward_outcome(pidx_ratio_inf, "2330", days[0].isoformat(), 2, "long", False))
            self.assertIsNone(strategy_optimizer._screener_forward_outcome(pidx_ratio_inf, "2330", days[0].isoformat(), 2, "avoid", False))

            pidx_gross_inf = _make_pidx([100.0, 1.0] + [1e307] * (n - 2))
            self.assertIsNone(strategy_optimizer._screener_forward_outcome(pidx_gross_inf, "2330", days[0].isoformat(), 2, "long", False))
            self.assertIsNone(strategy_optimizer._screener_forward_outcome(pidx_gross_inf, "2330", days[0].isoformat(), 2, "avoid", False))

            pidx_dbl_max = _make_pidx([1.797e308] * n)
            dbl_long = strategy_optimizer._screener_forward_outcome(pidx_dbl_max, "2330", days[0].isoformat(), 2, "long", False)
            dbl_avoid = strategy_optimizer._screener_forward_outcome(pidx_dbl_max, "2330", days[0].isoformat(), 2, "avoid", False)

            pidx_normal = _make_pidx([100.0, 100.0] + [110.0] * (n - 2))
            norm_long = strategy_optimizer._screener_forward_outcome(pidx_normal, "2330", days[0].isoformat(), 2, "long", False)
            norm_avoid = strategy_optimizer._screener_forward_outcome(pidx_normal, "2330", days[0].isoformat(), 2, "avoid", False)
        self.assertEqual(len(w_sc), 0)
        self.assertIsNotNone(dbl_long)
        self.assertAlmostEqual(dbl_long[0], -0.7848, places=3)
        self.assertAlmostEqual(dbl_long[1], 0.0, places=6)
        self.assertIsNotNone(dbl_avoid)
        self.assertAlmostEqual(dbl_avoid[0], 0.0, places=6)
        self.assertIsNotNone(norm_long)
        self.assertAlmostEqual(norm_long[1], 10.0, places=6)
        self.assertAlmostEqual(norm_long[0], 9.1952, places=3)
        self.assertIsNotNone(norm_avoid)
        self.assertAlmostEqual(norm_avoid[0], -10.0, places=6)

    def test_gap_c2_i3_4_and_i3_5_oci_private_helpers_fail_closed(self) -> None:
        # oci_pipeline._cutover_report_fingerprint passes valid baseline, then rejects NaN/Infinity strictly as "malformed"
        valid_report = {
            "status": "ready",
            "errors": [],
            "expected_latest_session": "2026-04-15",
            "current_authority": {
                "status": "success",
                "remote_verified": True,
                "database_release": "db-20260415",
                "database_sha256": "a" * 64,
                "site_release": "site-20260415",
                "site_manifest_sha256": "b" * 64,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            rp = state / "shadow-acceptance.json"
            valid_json = json.dumps(valid_report)
            rp.write_text(valid_json, encoding="utf-8")
            # Positive control: clean complete report MUST pass
            fp = oci_pipeline._cutover_report_fingerprint(root, not_older_than_ns=0)
            self.assertEqual(fp["expected_latest_session"], "2026-04-15")
            self.assertEqual(fp["database_release"], "db-20260415")
            self.assertEqual(fp["site_release"], "site-20260415")
            # Adversarial NaN injection into the exact same passing report MUST fail as malformed
            rp.write_text(valid_json[:-1] + ',"maximum_memory_peak_ratio":NaN}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "malformed"):
                oci_pipeline._cutover_report_fingerprint(root, not_older_than_ns=0)
            # Adversarial Infinity injection MUST also fail as malformed
            rp.write_text(valid_json[:-1] + ',"maximum_memory_peak_ratio":Infinity}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "malformed"):
                oci_pipeline._cutover_report_fingerprint(root, not_older_than_ns=0)

        # oci_pipeline.verify_authority strict JSON & non-dict report_json check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_dir = root / "site" / "current" / "static-api"
            static_dir.mkdir(parents=True)
            manifest_path = static_dir / "_manifest.json"
            manifest_path.write_text('{"exported_stock_count":1800}', encoding="utf-8")
            current_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            oci_pipeline.record_state(
                root,
                {
                    "run_id": "full-strict-json",
                    "stage": "full",
                    "started_at": oci_pipeline.utc_now(),
                    "finished_at": oci_pipeline.utc_now(),
                    "status": "success",
                    "database_promoted": True,
                    "site_promoted": True,
                    "publish_target": "shadow",
                    "candidate_manifest_sha256": current_hash,
                },
            )
            args = SimpleNamespace(root=root, required_stage="full")
            with patch("scripts.ops.oci_pipeline.validate_data_root", return_value={}), patch(
                "scripts.ops.oci_pipeline.validate_database"
            ), patch("scripts.ops.oci_pipeline.validate_site_directory", return_value={}), patch("builtins.print"):
                # Positive control: clean strict JSON report_json passes
                self.assertEqual(oci_pipeline.verify_authority(args), 0)
                # Inject NaN into the exact same matching row -> strict parser MUST reject & fail closed
                nan_report = json.dumps({"candidate_manifest_sha256": current_hash})[:-1] + ',"elapsed_seconds":NaN}'
                with closing(sqlite3.connect(root / "state" / "ops.db")) as conn:
                    conn.execute(
                        "UPDATE pipeline_runs SET report_json = ? WHERE run_id = ?",
                        (nan_report, "full-strict-json"),
                    )
                    conn.commit()
                with self.assertRaisesRegex(RuntimeError, "no successful promoted full"):
                    oci_pipeline.verify_authority(args)
                # Inject non-dict JSON list -> must fail closed with RuntimeError, NOT AttributeError
                with closing(sqlite3.connect(root / "state" / "ops.db")) as conn:
                    conn.execute(
                        "UPDATE pipeline_runs SET report_json = ? WHERE run_id = ?",
                        ('["not-a-dict"]', "full-strict-json"),
                    )
                    conn.commit()
                with self.assertRaisesRegex(RuntimeError, "no successful promoted full"):
                    oci_pipeline.verify_authority(args)

        # oci_shadow_acceptance._normalize_committed_evidence passes schema_version=1, then rejects schema_version=True
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            rel = "20260416T013000Z"
            payload = {"evidence_commit_state": "awaiting_guard", "evidence_committed_at": "2026-04-16T01:31:00Z"}
            raw = json.dumps(payload).encode("utf-8")
            marker = {
                "schema_version": 1,
                "guard_state": "passed",
                "backup_release_name": rel,
                "evidence_sha256": hashlib.sha256(raw).hexdigest(),
                "started_at": "2026-04-16T01:30:00Z",
                "guarded_at": "2026-04-16T01:32:00Z",
                "elapsed_seconds": 120.0,
                "resource_usage": {},
            }
            (d / f"{rel}.commit").write_text(json.dumps(marker), encoding="utf-8")
            # Positive control: integer schema_version=1 commits cleanly
            committed = oci_shadow_acceptance._normalize_committed_evidence(dict(payload), raw, directory=d, release_name=rel)
            self.assertEqual(committed["evidence_commit_state"], "committed")
            # Mutate ONLY schema_version to bool True -> must reject
            marker["schema_version"] = True
            (d / f"{rel}.commit").write_text(json.dumps(marker), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "durable commit proof failed"):
                oci_shadow_acceptance._normalize_committed_evidence(dict(payload), raw, directory=d, release_name=rel)

        # oci_shadow_acceptance audit helpers handle non-dict/unhashable nested fields without AttributeError/TypeError
        policy = {
            "expected_ocpus": 1,
            "expected_memory_gb": 6,
            "max_memory_peak_ratio": 0.90,
            "max_swap_peak_bytes": 1024**3,
            "minimum_free_gb": 8.0,
            "minimum_stock_count": 1800,
            "shadow_url": "https://shadow.example",
        }
        self.assertTrue(oci_shadow_acceptance._resource_errors({"resource_usage": [1, 2]}, policy))
        self.assertTrue(oci_shadow_acceptance._storage_errors({"storage_before": "bad", "storage_after": 123}, policy))
        self.assertTrue(
            oci_shadow_acceptance._site_errors(
                {"site_contract": [], "smoke": "bad", "browser_smoke": {"ok": True, "checked_routes": 123}},
                target="2026-04-15",
                stage="full",
                policy=policy,
            )
        )
        self.assertTrue(
            oci_shadow_acceptance._site_errors(
                {
                    "site_contract": {"exported_stock_count": 1800},
                    "smoke": {"ok": True},
                    "browser_smoke": {"ok": True, "checked_routes": ["/", {"unhashable": 1}]},
                },
                target="2026-04-15",
                stage="full",
                policy=policy,
            )
        )
        self.assertTrue(
            oci_shadow_acceptance._full_manifest_errors(
                {"manifest_evidence": {"production_freshness": "bad", "quality": [], "export": 42}},
                target="2026-04-15",
            )
        )
        self.assertTrue(
            oci_shadow_acceptance._full_manifest_errors(
                {
                    "manifest_evidence": {
                        "production_freshness": {
                            "ok": True,
                            "target_date": "2026-04-15",
                            "market": [1],
                            "mainforce": "bad",
                        },
                        "quality": {},
                        "export": {},
                    }
                },
                target="2026-04-15",
            )
        )

    def test_iter3b_sibling_gate_hardening(self) -> None:
        # 1) oci_pipeline.read_json wraps malformed/NaN JSON into RuntimeError
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.json"
            p.write_text('{"ok": true}', encoding="utf-8")
            self.assertEqual(oci_pipeline.read_json(p), {"ok": True})
            for bad_text in ('{"x": NaN}', "{truncated", "[]"):
                p.write_text(bad_text, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    oci_pipeline.read_json(p)

        # 2) OverflowError safety in _strict_finite_float, _finite_number, and entry_signal._safe_finite_float
        self.assertEqual(oci_pipeline._strict_finite_float(12.5), 12.5)
        self.assertIsNone(oci_pipeline._strict_finite_float(10**400))
        self.assertEqual(oci_shadow_acceptance._finite_number(3.5), 3.5)
        self.assertIsNone(oci_shadow_acceptance._finite_number(10**400))
        self.assertEqual(entry_signal._safe_finite_float(12.5), 12.5)
        self.assertIsNone(entry_signal._safe_finite_float(10**400))
        self.assertIsNone(entry_signal._safe_finite_float(np.bool_(True)))

        # 3) oci_pipeline._validate_site_contract: unhashable entry.source, truthy "false" freshness.ok, & 10**400 OHLC
        session = "2026-04-15"
        sids = ["8358"] + [f"{1000 + i}" for i in range(1799)]
        urls: list[dict] = []
        assets: dict[str, dict] = {}
        for sid in sids:
            for tf, lim in (("D", "360"), ("W", "200"), ("M", "120")):
                fn = f"k_{sid}_{tf}.json"
                urls.append({"url": f"/api/stocks/{sid}/kline?limit={lim}&tf={tf}", "file": fn, "source": "computed"})
                assets[fn] = {
                    "stock_id": sid,
                    "count": 1,
                    "bars": [{"date": session, "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 1000}],
                }
            afn = f"a_{sid}.json"
            urls.append({"url": f"/api/stocks/{sid}/analysis", "file": afn, "source": "computed"})
            assets[afn] = {"stock_id": sid, "as_of": session}
        expected_fams = list(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS)
        extra_assets = {
            "/api/health": ("health.json", {"ok": True}),
            "/api/dashboard": ("dashboard.json", {"ok": True}),
            "/api/market/supply-chain-map": ("supply.json", {"ok": True}),
            "/api/market/stock-index": ("index.json", {"ok": True}),
            "/api/market/strategy-lab": (
                "strategy_lab.json",
                {
                    "model_version": oci_pipeline.EXPECTED_STRATEGY_MODEL_VERSION,
                    "status": "ready",
                    "families": [{"family": f} for f in expected_fams],
                },
            ),
            "/api/etf/recommendations": (
                "etf_recs.json",
                {"as_of": session, "count": 20, "items": [{"etf_id": f"00{i:03d}"} for i in range(20)]},
            ),
            "/api/etf/toolkit": (
                "etf_toolkit.json",
                {
                    "availability": {
                        "performance": "ready",
                        "similarity": "ready",
                        "dividend_calendar": "ready",
                        "retirement_calculator": "ready",
                        "performance_current_ratio": 0.98,
                        "performance_expected_date": session,
                        "dividend_covered_etf_count": 20,
                        "dividend_tracked_etf_count": 20,
                    }
                },
            ),
        }
        for url, (fn, payload) in extra_assets.items():
            urls.append({"url": url, "file": fn, "source": "computed"})
            assets[fn] = payload
        manifest = {
            "count": len(urls),
            "exported_stock_count": len(sids),
            "market_stock_count": len(sids),
            "exported_global_stock_count": 0,
            "expected_taiwan_stock_asset_count": len(sids) * 4,
            "expected_global_stock_asset_count": 0,
            "required_stock_asset_count": 4,
            "strategy_lab_family_count": len(expected_fams),
            "strategy_lab_family_ids": expected_fams,
            "strategy_lab_ready_variants": 12,
            "strategy_lab_actionable_long_family_count": 3,
            "production_freshness": {"ok": True, "target_date": session},
            "urls": urls,
        }
        # Positive control passes
        ok_res = oci_pipeline._validate_site_contract(
            manifest, lambda fn: assets[fn], expected_session=session, deployment_kind="full", required_stock_id="8358"
        )
        self.assertEqual(ok_res["exported_stock_count"], 1800)

        # Unhashable entry["source"] = ["computed"] must raise RuntimeError, NOT TypeError
        urls[0]["source"] = ["computed"]
        with self.assertRaises(RuntimeError):
            oci_pipeline._validate_site_contract(
                manifest, lambda fn: assets[fn], expected_session=session, deployment_kind="full", required_stock_id="8358"
            )
        urls[0]["source"] = "computed"

        # Truthy string freshness.ok = "false" must raise RuntimeError
        manifest["production_freshness"]["ok"] = "false"
        with self.assertRaises(RuntimeError):
            oci_pipeline._validate_site_contract(
                manifest, lambda fn: assets[fn], expected_session=session, deployment_kind="full", required_stock_id="8358"
            )
        manifest["production_freshness"]["ok"] = True

        # Arbitrary-precision JSON int 10**400 in 8358 OHLC must raise RuntimeError, NOT OverflowError
        assets["k_8358_D.json"]["bars"][0]["open"] = 10**400
        with self.assertRaises(RuntimeError):
            oci_pipeline._validate_site_contract(
                manifest, lambda fn: assets[fn], expected_session=session, deployment_kind="full", required_stock_id="8358"
            )

        # 4) oci_shadow_acceptance.load_official_calendar rejects non-dict cache [] / null with RuntimeError (not AttributeError)
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "twse-holiday-calendar.json"
            now_dt = datetime(2026, 4, 15, 10, 0, tzinfo=timezone.utc)
            for bad_cache in ("[]", "null", "123", '{"rows": [], "x": NaN}'):
                cal_path.write_text(bad_cache, encoding="utf-8")
                with patch("urllib.request.urlopen", side_effect=OSError("offline")):
                    with self.assertRaises(RuntimeError):
                        oci_shadow_acceptance.load_official_calendar(cal_path, now=now_dt)

        # 5) oci_bootstrap_contract rejects non-dict manifest with RuntimeError (not AttributeError)
        self.assertEqual(
            oci_bootstrap_contract.site_authority_target({"production_freshness": {"target_date": "2026-04-15"}}),
            "2026-04-15",
        )
        self.assertEqual(
            oci_bootstrap_contract.site_authority_deployment_kinds({}, "2026-04-15"),
            ("full",),
        )
        for bad_manifest in ([], None, "not-a-dict"):
            with self.assertRaises(RuntimeError):
                oci_bootstrap_contract.site_authority_target(bad_manifest)  # type: ignore[arg-type]
            with self.assertRaises(RuntimeError):
                oci_bootstrap_contract.site_authority_deployment_kinds(bad_manifest, "2026-04-15")  # type: ignore[arg-type]

        # 6) export_static_api.validate_strategy_lab_payload handles unhashable stance & 10**400 score without TypeError/OverflowError
        fams = list(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS)
        base_payload = {
            "status": "ready",
            "model_version": oci_pipeline.EXPECTED_STRATEGY_MODEL_VERSION,
            "families": [{"family": f, "metrics": {"status": "ready", "sample_count": 50}} for f in fams],
            "variants": [
                {"id": f"v{i}", "family": fams[i % len(fams)], "metrics": {"status": "ready", "sample_count": 50}}
                for i in range(6)
            ],
            "evidence_policy": {"actionable_long_family_count": 2},
            "stock_decisions": [
                {
                    "stock_id": f"{2300 + i}",
                    "decision": "wait_for_signal",
                    "is_active_signal": False,
                    "market_view": {"stance": "bullish", "score": 50.0, "coverage_ratio": 0.9},
                }
                for i in range(100)
            ],
        }
        sids_100 = [item["stock_id"] for item in base_payload["stock_decisions"]]
        # Positive control passes
        export_static_api.validate_strategy_lab_payload(base_payload, len(sids_100), sids_100)
        # Mutate 6 stocks (exceeding allowed_decision_gaps=5) to unhashable list stance and 10**400 score -> RuntimeError, not TypeError/OverflowError
        for i in range(6):
            base_payload["stock_decisions"][i]["market_view"]["stance"] = ["bullish"] if i % 2 == 0 else "bullish"
            base_payload["stock_decisions"][i]["market_view"]["score"] = 10**400 if i % 2 == 1 else 50.0
        with self.assertRaises(RuntimeError):
            export_static_api.validate_strategy_lab_payload(base_payload, len(sids_100), sids_100)


if __name__ == "__main__":
    unittest.main()
