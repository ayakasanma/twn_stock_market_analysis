"""White-box unit tests for Iteration 4 adversarial hardening (GAP-C4-A01..A09 & GAP-C4-B01..B05).

Tests internal helpers directly alongside positive controls so reverting any fix immediately fails.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend import main as backend_main
from backend.database import Base
from backend.services import (
    branch_classifier,
    etf_holdings_loader,
    pattern_backtester,
    screening_bulk,
    screening_engine,
    strategy_lab,
    strategy_optimizer,
    strategy_regression,
    valuation_engine,
    valuation_inputs,
)
from scripts import export_static_api, fetch_research_dataset
from scripts.ops import (
    oci_bootstrap_contract,
    oci_pipeline,
    oci_shadow_acceptance,
    restore_authority_bundle,
)


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class TestIter4WhiteBoxHardening(unittest.TestCase):
    # ------------------------------------------------------------------
    # GAP-C4-A01: strategy_lab & strategy_regression internal helpers
    # ------------------------------------------------------------------
    def test_c4_a01_strategy_lab_evaluate_records_signal_rows_robustness_exit_breakdown(self) -> None:
        days = _trading_days(date(2025, 1, 2), 30)
        # 1) evaluate_strategy_records on flat 1.797e308 vs normal 100.0
        rows = []
        for sid, px in (("2330", 1.797e308), ("2317", 100.0)):
            for d in days:
                rows.append(
                    {
                        "stock_id": sid,
                        "date": pd.Timestamp(d),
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
        feat = pd.DataFrame(rows)
        first_long = next(d for d in strategy_lab.STRATEGIES if d.direction == "long")
        mask = pd.Series(False, index=feat.index)
        mask.iloc[0] = True
        mask.iloc[len(days)] = True
        trades, _ = strategy_lab.evaluate_strategy_records(feat, masks={first_long.id: mask})
        self.assertEqual(len(trades), 2)
        expected_flat = strategy_lab._net_long_return(100.0, 100.0)
        by_sid = trades.set_index("stock_id")
        self.assertAlmostEqual(float(by_sid.loc["2330", "return_pct"]), expected_flat, places=4)
        self.assertAlmostEqual(float(by_sid.loc["2330", "return_1d_pct"]), expected_flat, places=4)
        self.assertAlmostEqual(float(by_sid.loc["2317", "return_pct"]), expected_flat, places=4)

        # 2) _current_signal_rows on close=1.797e308 (breakout) + normal positive control
        breakout_def = next(d for d in strategy_lab.STRATEGIES if d.family == "breakout")
        sig_df = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": pd.Timestamp(days[-1]),
                    "open": 1.797e308,
                    "high": 1.797e308,
                    "low": 1.797e308,
                    "close": 1.797e308,
                    "volume": 5000.0,
                    "ma20": 1.797e308,
                    "atr14": 1.0e307,
                    "prior60_high": 1.78e308,
                    "ma20_gap_pct": 0.0,
                    "day_return_pct": 0.0,
                    "volume_ratio": 1.5,
                    "median20_traded_value_million": 100.0,
                    "regime": "bull",
                },
                {
                    "stock_id": "2317",
                    "date": pd.Timestamp(days[-1]),
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 5000.0,
                    "ma20": 98.0,
                    "atr14": 2.0,
                    "prior60_high": 100.5,
                    "ma20_gap_pct": 3.0,
                    "day_return_pct": 1.0,
                    "volume_ratio": 1.5,
                    "median20_traded_value_million": 100.0,
                    "regime": "bull",
                },
            ]
        )
        active_masks = {breakout_def.id: pd.Series([True, True], index=sig_df.index)}
        passing_wf = {
            "status": "ready",
            "sample_count": 60,
            "avg_return_pct": 2.0,
            "profit_factor": 1.8,
            "win_rate_pct": 60.0,
            "robustness": {"cost_stress_pass": True, "test_years": 2, "positive_test_years": 2},
        }
        family_payloads = {
            d.family: {
                "direction": d.direction,
                "status": "ready",
                "metrics": dict(passing_wf),
                "selections": [{"selected_strategy_id": breakout_def.id}] if d.family == breakout_def.family else [],
            }
            for d in strategy_lab.STRATEGIES
        }
        mviews = {
            "2330": {"quality_status": "clean", "quality": "clean"},
            "2317": {"quality_status": "clean", "quality": "clean"},
        }
        cur_rows = strategy_lab._current_signal_rows(
            sig_df,
            active_masks,
            pd.DataFrame(),
            family_payloads,
            {"2330": "TSMC", "2317": "HonHai"},
            market_views=mviews,
        )
        cur_by_sid = {r["stock_id"]: r for r in cur_rows}
        self.assertIn("2330", cur_by_sid)
        self.assertIn("2317", cur_by_sid)
        self.assertNotIn(None, cur_by_sid["2330"]["entry"]["range"])
        self.assertNotIn(None, cur_by_sid["2330"]["exit"]["targets"])
        self.assertEqual(cur_by_sid["2330"]["entry"]["range"], [])
        self.assertEqual(cur_by_sid["2330"]["exit"]["targets"], [])
        # Positive control: normal stock keeps 2 finite entry bounds & 1 finite target
        self.assertEqual(len(cur_by_sid["2317"]["entry"]["range"]), 2)
        self.assertTrue(all(isinstance(v, float) and math.isfinite(v) for v in cur_by_sid["2317"]["entry"]["range"]))
        self.assertEqual(len(cur_by_sid["2317"]["exit"]["targets"]), 1)

        # 3) _walk_forward_robustness & _exit_breakdown on [1e308, 1e308, 1e308]
        extreme_trades = pd.DataFrame(
            {
                "stock_id": ["2330", "2317", "2454"],
                "year": [2025, 2025, 2025],
                "return_pct": [1e308, 1e308, 1e308],
                "exit_reason": ["target", "target", "target"],
            }
        )
        rob = strategy_lab._walk_forward_robustness(extreme_trades, "long")
        self.assertIsNotNone(rob["stressed_avg_return_pct"])
        self.assertTrue(math.isfinite(rob["stressed_avg_return_pct"]))
        self.assertAlmostEqual(rob["stressed_avg_return_pct"], 1e308, delta=1e300)
        self.assertIs(rob["cost_stress_pass"], True)
        self.assertEqual(rob["positive_test_years"], 1)
        eb = strategy_lab._exit_breakdown(extreme_trades)
        self.assertEqual(len(eb), 1)
        self.assertAlmostEqual(eb[0]["avg_return_pct"], 1e308, delta=1e300)

    def test_c4_a01_strategy_regression_regime_year_and_variant_summary_extreme_means(self) -> None:
        r = np.array([1e308, 1e308], dtype=np.float64)
        g = np.array([1e308, 1e308], dtype=np.float64)
        ed = np.array(["2025-05-05", "2025-05-06"], dtype=object)
        sd = np.array(["2025-05-02", "2025-05-05"], dtype=object)
        td = np.array(["long", "long"], dtype=object)
        reg = np.array(["bull", "bull"], dtype=object)
        yr = np.array([2025.0, 2025.0], dtype=np.float64)
        by_reg, by_yr, pos_y, tot_y = strategy_regression._summarize_regime_and_year(
            net_returns=r,
            gross_returns=g,
            exit_dates=ed,
            signal_dates=sd,
            trade_directions=td,
            regimes=reg,
            years=yr,
            strategy_direction="long",
            horizon_days=1.0,
        )
        self.assertEqual(pos_y, 1)
        self.assertEqual(tot_y, 1)
        self.assertIn("2025", by_yr)
        self.assertAlmostEqual(by_yr["2025"]["avg_net_return_pct"], 1e308, delta=1e300)

        vdf = pd.DataFrame(
            {
                "return_pct": [10.0, 20.0],
                "gross_return_pct": [10.6, 20.6],
                "exit_date": ["2025-05-05", "2025-05-06"],
                "signal_date": ["2025-05-02", "2025-05-05"],
                "direction": ["long", "long"],
                "holding_bars": [5.0, 5.0],
                "mfe_pct": [1e308, 1e308],
                "mae_pct": [-1e308, -1e308],
                "exit_reason": ["target", "target"],
                "return_1d_pct": [10.0, 20.0],
                "gross_return_1d_pct": [10.6, 20.6],
                "exit_date_1d": ["2025-05-05", "2025-05-06"],
                "ctc_1d_pct": [10.0, 20.0],
                "gap_1d_pct": [0.0, 0.0],
            }
        )
        _, managed = strategy_regression._summarize_variant_dataframe(
            vdf, direction="long", horizons=(1,), daily_bench_by_h={}
        )
        self.assertAlmostEqual(managed["avg_mfe_pct"], 1e308, delta=1e300)
        self.assertAlmostEqual(managed["avg_mae_pct"], -1e308, delta=1e300)

    # ------------------------------------------------------------------
    # GAP-C4-A02: valuation_engine._compute_valuation_records & valuation_inputs._build_consensus_payload
    # ------------------------------------------------------------------
    def test_c4_a02_valuation_overflow_resets_status_and_consensus_no_shadow(self) -> None:
        pe_hist = [10.0 + i * 0.5 for i in range(24)]
        eps_df_ext = pd.DataFrame(
            [
                {"date": pd.Timestamp("2024-03-31"), "eps": 2.5e307, "year": 2024, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2024-06-30"), "eps": 2.5e307, "year": 2024, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2024-09-30"), "eps": 2.5e307, "year": 2024, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2024-12-31"), "eps": 2.5e307, "year": 2024, "quarter": 4, "source": "mops"},
            ]
        )
        eps_df_ok = pd.DataFrame(
            [
                {"date": pd.Timestamp("2024-03-31"), "eps": 2.5, "year": 2024, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2024-06-30"), "eps": 2.5, "year": 2024, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2024-09-30"), "eps": 2.5, "year": 2024, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2024-12-31"), "eps": 2.5, "year": 2024, "quarter": 4, "source": "mops"},
            ]
        )
        raw_recs = valuation_engine._compute_valuation_records(
            all_sids={"2317", "2330"},
            as_of=date(2025, 5, 2),
            close_map={"2317": 100.0, "2330": 150.0},
            stock_meta={
                "2317": {"industry": "Semi", "precise_group": "AI"},
                "2330": {"industry": "Semi", "precise_group": "AI"},
            },
            pe_by_sid={"2317": pe_hist, "2330": pe_hist},
            eps_by_sid={"2317": eps_df_ext, "2330": eps_df_ok},
            rev_yoys_by_sid={},
            revenue_map={"2317": 1_000_000_000.0, "2330": 1_000_000_000.0},
            capital_map={"2317": 1_000_000.0, "2330": 1_000_000.0},
            consensus_by_sid={},
        )
        recs = {r["stock_id"]: r for r in raw_recs}
        self.assertNotEqual(recs["2317"]["status"], "ok_own_pe")
        self.assertEqual(recs["2317"]["valuation_method"], "")
        self.assertEqual(recs["2317"]["band_metric"], "")
        self.assertEqual(recs["2317"]["band_source"], "")
        # Positive control
        self.assertEqual(recs["2330"]["status"], "ok_own_pe")
        self.assertEqual(recs["2330"]["valuation_method"], "own_pe")
        self.assertIsNotNone(recs["2330"]["price_b1"])

        # Consensus shadowing: newer 'N/A' and Inf for BrokerA must NOT shadow older valid 50.0
        rows = [
            ("e3", 2026, "N/A", "BrokerA", "https://a.test", "t3", "2025-05-02", ""),
            ("e2", 2026, float("inf"), "BrokerA", "https://a.test", "t2", "2025-05-01", ""),
            ("e1", 2026, 50.0, "BrokerA", "https://a.test", "t1", "2025-04-20", ""),
        ]
        payload = valuation_inputs._build_consensus_payload(2026, rows)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["median_eps"], 50.0)
        self.assertEqual(payload["source_count"], 1)

    # ------------------------------------------------------------------
    # GAP-C4-A04: pattern_backtester._trade_return bearish overflow
    # ------------------------------------------------------------------
    def test_c4_a04_pattern_backtester_bearish_short_overflow_safe(self) -> None:
        ret_ext = pattern_backtester._trade_return(
            "bearish", 1.797e308, 1.797e308, apply_costs=True, avoidance_for_bearish=False
        )
        ret_norm = pattern_backtester._trade_return(
            "bearish", 100.0, 100.0, apply_costs=True, avoidance_for_bearish=False
        )
        self.assertTrue(math.isfinite(ret_ext))
        self.assertAlmostEqual(ret_ext, ret_norm, places=6)
        self.assertAlmostEqual(ret_ext, -0.7852, places=3)

    # ------------------------------------------------------------------
    # GAP-C4-A07: screening_engine._kd_cross vs bulk_kd_cross parity
    # ------------------------------------------------------------------
    def test_c4_a07_kd_cross_placeholder_parity_and_positive_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "kd.db"
            eng = create_engine(f"sqlite:///{db_path}")
            Base.metadata.create_all(bind=eng)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        ("2025-05-01", "2330", 100.0, 101.0, 99.0, 100.0, 2000, 70.0, 40.0),
                        ("2025-05-02", "2330", 100.0, 101.0, 99.0, 100.0, 2000, 75.0, 45.0),
                        # Close-only placeholder with kd_k=10 < kd_d=90
                        ("2025-05-04", "2330", None, None, None, 100.0, 2000, 10.0, 90.0),
                        ("2025-05-05", "2330", 101.0, 102.0, 100.0, 101.0, 2000, 85.0, 30.0),
                        # Positive control stock 2317 with genuine golden cross on valid OHLCV
                        ("2025-05-02", "2317", 50.0, 51.0, 49.0, 50.0, 2000, 20.0, 40.0),
                        ("2025-05-05", "2317", 51.0, 52.0, 50.0, 51.0, 2000, 60.0, 40.0),
                    ],
                )
                conn.commit()
            try:
                with Session(eng) as db:
                    bulk = screening_bulk.bulk_kd_cross(db, date(2025, 5, 5))
                    single_2330 = screening_engine._kd_cross(db, "2330", date(2025, 5, 5))
                    single_2317 = screening_engine._kd_cross(db, "2317", date(2025, 5, 5))
                    self.assertEqual(bulk.get("2330"), "neutral")
                    self.assertEqual(single_2330, "neutral")
                    self.assertEqual(bulk.get("2317"), "golden")
                    self.assertEqual(single_2317, "golden")
            finally:
                eng.dispose()

    # ------------------------------------------------------------------
    # GAP-C4-A09: backend.main._latest_common_kline_institutional_date & api_backtest
    # ------------------------------------------------------------------
    def test_c4_a09_main_auto_as_of_and_api_backtest_extreme_mean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            eng = create_engine(f"sqlite:///{db_path}")
            Base.metadata.create_all(bind=eng)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES "
                    "('2025-05-02','2330',100,101,99,100,2000),"
                    "('2099-01-01','2330','N/A','N/A','N/A','N/A','N/A'),"
                    "('2099-01-02','2330',9e999,9e999,9e999,9e999,9e999),"
                    "('2099-02-30','2330',100,101,99,100,2000)"
                )
                conn.commit()
            try:
                with Session(eng) as db:
                    resolved = backend_main._latest_common_kline_institutional_date(db)
                    self.assertEqual(resolved, date(2025, 5, 2))
                    fake_trades = [
                        {"stock_id": "2330", "return_pct": 1e308},
                        {"stock_id": "2317", "return_pct": 1e308},
                    ]
                    with patch.object(backend_main, "backtest_strong_buy", return_value=fake_trades):
                        resp = backend_main.api_backtest(
                            start=date(2025, 5, 1),
                            end=date(2025, 5, 10),
                            hold_days=5,
                            min_volume=1000,
                            db=db,
                        )
                    self.assertTrue(math.isfinite(resp["avg_return_pct"]))
                    self.assertAlmostEqual(resp["avg_return_pct"], 1e308, delta=1e300)
                    json.dumps(resp, allow_nan=False)
            finally:
                eng.dispose()

    # ------------------------------------------------------------------
    # GAP-C4-B03: ops private helpers (oci_shadow_acceptance, oci_pipeline, oci_bootstrap_contract)
    # ------------------------------------------------------------------
    def test_c4_b03_ops_private_gates_truthy_strings_sqlite_flags_iso_dates_symlinks(self) -> None:
        # 1) oci_bootstrap_contract._strict_date
        self.assertEqual(oci_bootstrap_contract._strict_date("2026-04-15"), "2026-04-15")
        for bad_date in ("2026-W16-3", "20260415", "2026-02-30", 20260415):
            with self.assertRaises(RuntimeError):
                oci_bootstrap_contract._strict_date(bad_date)

        # 2) oci_shadow_acceptance._strict_iso_date & _record_target
        self.assertEqual(oci_shadow_acceptance._strict_iso_date("2026-04-15"), "2026-04-15")
        self.assertIsNone(oci_shadow_acceptance._strict_iso_date("2026-W16-3"))
        self.assertIsNone(oci_shadow_acceptance._strict_iso_date("20260415"))
        self.assertIsNone(
            oci_shadow_acceptance._record_target(
                {"report": {"expected_session": "2026-W16-3", "stage_report": {"target_date": "20260415"}}}
            )
        )

        # 3) _resource_errors, _site_errors, _full_manifest_errors reject truthy "false"
        policy = {
            "expected_ocpus": 1,
            "expected_memory_gb": 6,
            "max_memory_peak_ratio": 0.90,
            "max_swap_peak_bytes": 1024**3,
            "minimum_free_gb": 8.0,
            "minimum_stock_count": 1800,
            "shadow_url": "https://oracle-shadow.example.test",
            "max_lock_wait_seconds": 60,
            "max_full_seconds": 3600,
        }
        good_res = {
            "resource_usage": {
                "available": True,
                "scope": "cgroup-v2",
                "cgroup_path": "/system.slice/twn-stock@full.service",
                "host_cpu_count": 1,
                "effective_memory_bytes": 6 * 1024**3,
                "memory_peak_bytes": 2 * 1024**3,
                "memory_peak_ratio": 2 / 6,
                "swap_peak_bytes": 0,
                "oom_count": 0,
                "oom_kill_count": 0,
                "cpu_usage_seconds": 10.0,
                "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
            }
        }
        self.assertEqual(oci_shadow_acceptance._resource_errors(good_res, policy), [])
        bad_res = {"resource_usage": {**good_res["resource_usage"], "available": "false"}}
        self.assertTrue(len(oci_shadow_acceptance._resource_errors(bad_res, policy)) > 0)

        h64 = "a" * 64
        good_site = {
            "site_contract": {
                "expected_session": "2026-04-15",
                "deployment_kind": "full",
                "exported_stock_count": 1800,
                "taiwan_asset_count": 7200,
            },
            "candidate_manifest_sha256": h64,
            "smoke": {
                "ok": True,
                "base_url": "https://oracle-shadow.example.test",
                "expected_session": "2026-04-15",
                "deployment_kind": "full",
                "manifest_sha256": h64,
            },
            "browser_smoke": {
                "ok": True,
                "checked_routes": ["/", "/chart?stock_id=8358&auto=1", "/etf-flow"],
                "chart_canvas_count": 1,
            },
        }
        self.assertEqual(
            oci_shadow_acceptance._site_errors(good_site, target="2026-04-15", stage="full", policy=policy),
            [],
        )
        bad_site = {
            **good_site,
            "smoke": {**good_site["smoke"], "ok": "false"},
            "browser_smoke": {**good_site["browser_smoke"], "ok": "false"},
        }
        errs = oci_shadow_acceptance._site_errors(bad_site, target="2026-04-15", stage="full", policy=policy)
        self.assertGreaterEqual(len(errs), 2)

        good_manifest_rep = {
            "manifest_evidence": {
                "production_freshness": {
                    "ok": True,
                    "target_date": "2026-04-15",
                    "market": {"ok": True},
                    "mainforce": {"ok": True},
                },
                "quality": {
                    "analysis_fallback_count": 0,
                    "analysis_fallback_allowed": 5,
                    "kline_affected_stock_count": 0,
                    "kline_affected_stock_allowed": 5,
                    "global_cache_missing_stock_count": 0,
                    "global_cache_missing_stock_allowed": 5,
                    "global_kline_affected_stock_count": 0,
                    "global_kline_affected_stock_allowed": 5,
                    "strategy_lab_family_count": 7,
                    "strategy_lab_family_ids": list(oci_shadow_acceptance.EXPECTED_STRATEGY_FAMILY_IDS),
                    "strategy_lab_ready_variants": 10,
                    "strategy_lab_actionable_long_family_count": 1,
                },
                "export": {
                    "static_export_stock_workers": 1,
                    "static_export_stock_phase_seconds": {
                        "prefetch": 1.0,
                        "klines": 1.0,
                        "analysis": 1.0,
                        "total": 3.0,
                    },
                },
            }
        }
        self.assertEqual(oci_shadow_acceptance._full_manifest_errors(good_manifest_rep, "2026-04-15"), [])
        bad_mf = {
            "manifest_evidence": {
                **good_manifest_rep["manifest_evidence"],
                "production_freshness": {
                    "ok": "false",
                    "target_date": "2026-04-15",
                    "market": {"ok": "false"},
                    "mainforce": {"ok": "false"},
                },
            }
        }
        self.assertGreaterEqual(
            len(oci_shadow_acceptance._full_manifest_errors(bad_mf, "2026-04-15")), 3
        )

        # 4) load_pipeline_runs rejects SQLite TEXT "false"
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            ops_db = troot / "ops.db"
            with closing(sqlite3.connect(ops_db)) as conn:
                conn.execute(
                    "CREATE TABLE pipeline_runs (run_id TEXT, stage TEXT, started_at TEXT, finished_at TEXT, "
                    "status TEXT, database_promoted INTEGER, site_promoted INTEGER, publish_target TEXT, report_json TEXT)"
                )
                conn.execute(
                    "INSERT INTO pipeline_runs VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        "r1",
                        "mainforce",
                        "2026-04-15T10:00:00+00:00",
                        "2026-04-15T10:05:00+00:00",
                        "success",
                        "false",
                        "false",
                        "shadow",
                        json.dumps({"database_promoted": "false", "site_promoted": "false"}),
                    ),
                )
                conn.commit()
            loaded = oci_shadow_acceptance.load_pipeline_runs(ops_db)
            self.assertEqual(len(loaded), 1)
            self.assertIs(loaded[0]["database_promoted"], False)
            self.assertIs(loaded[0]["site_promoted"], False)
            self.assertIn("database_promoted", loaded[0]["column_mismatches"])
            self.assertIn("site_promoted", loaded[0]["column_mismatches"])

            # 5) _valid_backup catches dangling symlink
            bdir = troot / "backup"
            bdir.mkdir()
            dangling = bdir / "bk-1"
            dangling.symlink_to(troot / "does-not-exist")
            ev = {
                "status": "success",
                "evidence_commit_state": "committed",
                "verified_at": "2026-04-16T01:35:00+08:00",
                "evidence_committed_at": "2026-04-16T01:35:00+08:00",
                "restore_verified_at": "2026-04-16T01:34:00+08:00",
                "authority_target_date": "2026-04-15",
                "database_sha256": h64,
                "site_manifest_sha256": h64,
                "authority_database_sha256": h64,
                "authority_site_manifest_sha256": h64,
                "authority_database_release": "run-1",
                "authority_site_release": "run-1",
                "site_contract": {"exported_stock_count": 1800},
                "target_kline_stocks": 1800,
                "required_stock_id": "8358",
                "required_stock_kline_count": 1,
                "elapsed_seconds": 10.0,
                "backup_release": str(dangling),
                "resource_usage": {
                    **good_res["resource_usage"],
                    "cgroup_path": "/system.slice/twn-stock-backup.service",
                },
            }
            b_errs = oci_shadow_acceptance._valid_backup(
                ev,
                root=troot,
                target="2026-04-15",
                after=datetime(2026, 4, 15, 22, 30, tzinfo=timezone(timedelta(hours=8))),
                minimum_stock_count=1800,
                runs=[],
                policy={**policy, "minimum_session_stocks": 1800, "max_backup_seconds": 3600},
                now=datetime(2026, 4, 16, 8, 0, tzinfo=timezone(timedelta(hours=8))),
            )
            self.assertTrue(any("backup release" in e for e in b_errs))

            # 6) oci_pipeline._validate_local_manifest_files rejects symlink, accepts regular file
            sdir = troot / "static-api"
            sdir.mkdir()
            real_f = sdir / "real.json"
            real_f.write_text('{"ok": true}', encoding="utf-8")
            link_f = sdir / "link.json"
            link_f.symlink_to(real_f)
            self.assertEqual(
                oci_pipeline._validate_local_manifest_files(sdir, [{"url": "/api/health", "file": "real.json"}]),
                1,
            )
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                oci_pipeline._validate_local_manifest_files(sdir, [{"url": "/api/health", "file": "link.json"}])

            # 7) oci_pipeline._cutover_report_fingerprint rejects remote_verified="false", accepts True
            state_dir = troot / "state"
            state_dir.mkdir()
            rep_path = state_dir / "shadow-acceptance.json"
            rep_payload = {
                "status": "ready",
                "errors": [],
                "expected_latest_session": "2026-04-15",
                "current_authority": {
                    "status": "success",
                    "remote_verified": "false",
                    "database_release": "r1",
                    "database_sha256": h64,
                    "site_release": "r1",
                    "site_manifest_sha256": h64,
                },
            }
            rep_path.write_text(json.dumps(rep_payload), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline._cutover_report_fingerprint(troot, not_older_than_ns=0)
            rep_payload["current_authority"]["remote_verified"] = True
            rep_path.write_text(json.dumps(rep_payload), encoding="utf-8")
            fp = oci_pipeline._cutover_report_fingerprint(troot, not_older_than_ns=0)
            self.assertEqual(fp["expected_latest_session"], "2026-04-15")

            # 8) export_etf_static_assets rejects performance.freshness.ok == "false" when require_current_toolkit=True
            etf_db_path = troot / "etf_gate.db"
            etf_eng = create_engine(f"sqlite:///{etf_db_path}")
            Base.metadata.create_all(bind=etf_eng)
            exporter = export_static_api.StaticApiExporter(troot / "dist_etf")
            fake_toolkit = {
                "performance": {"freshness": {"ok": "false"}, "items": [{"etf_id": "0050"}]},
                "dividend_calendar": {"status": "ready", "tracked_etf_count": 1, "covered_etf_count": 1},
            }
            try:
                with Session(etf_eng) as db:
                    with (
                        patch.object(export_static_api, "etf_toolkit_payload", return_value=fake_toolkit),
                        patch.object(export_static_api, "etf_data_status", return_value={}),
                        patch.object(export_static_api, "etf_overview", return_value=[]),
                        patch.object(export_static_api, "etf_recommendations", return_value={"items": []}),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "ETF toolkit static contract failed"):
                            export_static_api.export_etf_static_assets(
                                exporter, db, require_toolkit=True
                            )
            finally:
                etf_eng.dispose()

            # 9) oci_pipeline._validated_minimum_free_gb(10**400) -> RuntimeError
            with self.assertRaises(RuntimeError):
                oci_pipeline._validated_minimum_free_gb(10**400)
            with self.assertRaises(RuntimeError):
                oci_pipeline._validated_minimum_free_gb(True)
            self.assertEqual(oci_pipeline._validated_minimum_free_gb(12), 12.0)

    # ------------------------------------------------------------------
    # GAP-C4-B04: strategy_optimizer & fetch_research_dataset internal helpers
    # ------------------------------------------------------------------
    def test_c4_b04_optimizer_and_fetch_extreme_scale_and_gate_hardening(self) -> None:
        # 1) _strict_finite_float & fetch_research_dataset parsers on 10**400
        self.assertIsNone(strategy_optimizer._strict_finite_float(10**400))
        self.assertEqual(strategy_optimizer._strict_finite_float(12.5), 12.5)
        self.assertIsNone(fetch_research_dataset._to_finite_float(10**400))
        self.assertEqual(fetch_research_dataset._to_finite_float(3.5), 3.5)
        self.assertEqual(fetch_research_dataset._parse_int_comma(10**400), 0)
        self.assertEqual(fetch_research_dataset._parse_int_comma("1,234"), 1234)
        self.assertIsNone(fetch_research_dataset._parse_float_comma(10**400))
        self.assertEqual(fetch_research_dataset._parse_float_comma("12.5%"), 12.5)

        # 2) BH / Bonferroni / DSR on 10**308 and 10**400
        self.assertEqual(strategy_optimizer.benjamini_hochberg_qvalues([10**400]), [1.0])
        self.assertEqual(strategy_optimizer.benjamini_hochberg_qvalues([0.01], total_trials=10**400), [1.0])
        self.assertEqual(strategy_optimizer.benjamini_hochberg_qvalues([0.0], total_trials=10**400), [0.0])
        bonf = strategy_optimizer.bonferroni_t_threshold(10**400)
        self.assertTrue(math.isfinite(bonf) and bonf > 40.0)
        dsr_308 = strategy_optimizer.deflated_sharpe_probability([0.5, 1.0, 0.2, 0.8, 0.4], total_trials=10**308)
        dsr_400 = strategy_optimizer.deflated_sharpe_probability([0.5, 1.0, 0.2, 0.8, 0.4], total_trials=10**400)
        self.assertTrue(0.0 <= dsr_308 <= 1.0 and math.isfinite(dsr_308))
        self.assertTrue(0.0 <= dsr_400 <= 1.0 and math.isfinite(dsr_400))

        # 3) _extract_sleeve_daily on [1e308, 1e308]
        sd = strategy_optimizer._extract_sleeve_daily(
            np.array([1e308, 1e308], dtype=np.float64),
            np.array([5, 5], dtype=np.int32),
            np.array([5.0, 5.0], dtype=np.float64),
            5.0,
        )
        self.assertEqual(sd.size, 1)
        self.assertTrue(math.isfinite(float(sd[0])))
        self.assertAlmostEqual(float(sd[0]), 2e307, delta=1e300)

        # 4) compute_industry_relative_strength no sign inversion at [1e308, 1e308, 10.0]
        feat_irs = pd.DataFrame(
            {
                "stock_id": ["2330", "2317", "2454"],
                "date": [pd.Timestamp("2025-05-05")] * 3,
                "open": [100.0, 100.0, 100.0],
                "high": [101.0, 101.0, 101.0],
                "low": [99.0, 99.0, 99.0],
                "close": [100.0, 100.0, 100.0],
                "volume": [2000.0, 2000.0, 2000.0],
                "ret20_pct": [1e308, 1e308, 10.0],
                "ret60_pct": [np.nan, np.nan, np.nan],
                "research_segment_id": [0, 0, 0],
                "research_discontinuity": [False, False, False],
            }
        )
        ctx_irs = strategy_optimizer.build_kline_context(feat_irs)
        irs, _, _ = strategy_optimizer.compute_industry_relative_strength(
            feat_irs, ctx_irs, {"2330": "Semi", "2317": "Semi", "2454": "Semi"}
        )
        self.assertEqual(float(irs[0]), 100.0)
        self.assertEqual(float(irs[1]), 100.0)
        self.assertEqual(float(irs[2]), -100.0)

        # 5) evaluate_promotion_gate corrupt baseline sample_count fails closed + huge avg/pf no OverflowError
        good_oos = {
            "status": "ready",
            "sample_count": 100,
            "years_tested": 3,
            "positive_years": 3,
            "exit_day_count": 50,
            "avg_net_return_pct": 1.0,
            "profit_factor": 1.5,
            "stress_pass": True,
            "excess_return_pct": 0.5,
        }
        plat = {"is_stable_plateau": True}
        dec_corrupt, reasons_corrupt = strategy_optimizer.evaluate_promotion_gate(
            good_oos,
            baseline_metrics={"sample_count": "corrupt", "avg_net_return_pct": 10.0},
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.99,
            plateau_stability=plat,
        )
        self.assertEqual(dec_corrupt, "retain_baseline")
        self.assertIn("does_not_beat_baseline", reasons_corrupt)
        dec_bool, reasons_bool = strategy_optimizer.evaluate_promotion_gate(
            good_oos,
            baseline_metrics={"sample_count": True, "avg_net_return_pct": 10.0},
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.99,
            plateau_stability=plat,
        )
        self.assertEqual(dec_bool, "retain_baseline")
        self.assertIn("does_not_beat_baseline", reasons_bool)
        dec_ovf, _ = strategy_optimizer.evaluate_promotion_gate(
            {**good_oos, "avg_net_return_pct": 10**400, "profit_factor": 10**400},
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.99,
            plateau_stability=plat,
        )
        self.assertEqual(dec_ovf, "retain_baseline")
        # Positive control: valid baseline that candidate beats -> promote
        dec_ok, reasons_ok = strategy_optimizer.evaluate_promotion_gate(
            good_oos,
            baseline_metrics={"sample_count": 50, "avg_net_return_pct": 0.2},
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.99,
            plateau_stability=plat,
        )
        self.assertEqual(dec_ok, "promote")
        self.assertEqual(reasons_ok, [])

        # 6) _audit_ex_dividend_sensitivity on flat raw=100, adj_close=1.797e308 -> 0.0% return delta & 0 warnings
        days = _trading_days(date(2025, 1, 2), 30)
        krows = []
        adj_rows = []
        for sid, adj_c in (("2330", 100.0), ("2317", 1.797e308)):
            for i, d_obj in enumerate(days):
                px = 100.0 + (0.2 if (sid == "2330" and i >= 1) else 0.0)
                krows.append(
                    {
                        "stock_id": sid,
                        "date": pd.Timestamp(d_obj),
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": 2000.0,
                        "research_segment_id": 0,
                        "research_discontinuity": False,
                    }
                )
                adj_rows.append(
                    (sid, d_obj.isoformat(), px if sid == "2330" else adj_c, 0.0, 1.0)
                )
        f_df = pd.DataFrame(krows)
        ctx = strategy_optimizer.build_kline_context(f_df)
        fam = "breakout"
        base_id = strategy_optimizer.FAMILY_BASE_DEFINITION[fam].id
        b_mask = pd.Series(False, index=f_df.index)
        b_mask.iloc[0] = True
        b_mask.iloc[len(days)] = True
        with tempfile.TemporaryDirectory() as tmp_div:
            div_db = Path(tmp_div) / "div.db"
            with closing(sqlite3.connect(div_db)) as conn:
                conn.execute(
                    "CREATE TABLE kline_adjusted_research (stock_id TEXT, date TEXT, adj_close REAL, dividend REAL, split_ratio REAL)"
                )
                conn.executemany(
                    "INSERT INTO kline_adjusted_research VALUES (?,?,?,?,?)",
                    adj_rows,
                )
                conn.commit()
            div_eng = create_engine(f"sqlite:///{div_db}")
            try:
                with Session(div_eng) as db:
                    audit = strategy_optimizer._audit_ex_dividend_sensitivity(
                        db,
                        {"kline_adjusted_research"},
                        {"kline_adjusted_research": {"stock_id", "date", "adj_close", "dividend", "split_ratio"}},
                        ctx,
                        {base_id: b_mask},
                        [fam],
                        as_of_d=days[-1],
                        include_adjusted=True,
                    )
            finally:
                div_eng.dispose()
        fam_res = audit["by_family"][f"strategy_lab:{fam}"]
        self.assertEqual(fam_res["matched_trade_count"], 2)
        self.assertAlmostEqual(fam_res["return_delta_pct"], 0.0, places=4)
        self.assertAlmostEqual(audit["summary"]["avg_return_delta_pct"], 0.0, places=4)


if __name__ == "__main__":
    unittest.main()
