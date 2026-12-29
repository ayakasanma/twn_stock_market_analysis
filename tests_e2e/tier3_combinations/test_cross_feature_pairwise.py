"""Tier 3 E2E Pairwise Cross-Feature Combination Tests (10 Cases across F1–F8).

Covers 10 genuine pairwise interactions:
  1. test_t3_01_f1_x_f2_pit_hardening_end_to_end_in_regression             (F1 x F2)
  2. test_t3_02_f2_x_f3_multi_horizon_metrics_benchmark_and_ic_consistency (F2 x F3)
  3. test_t3_03_f1_x_f3_next_open_costs_and_avoidance_parity_across_engines (F1 x F3)
  4. test_t3_04_f4_x_f2_adjusted_research_ex_dividend_in_regression        (F4 x F2)
  5. test_t3_05_f4_x_f5_adjusted_research_ex_dividend_in_calibration       (F4 x F5)
  6. test_t3_06_f5_x_f6_calibration_and_candidate_shared_multiple_testing_budget (F5 x F6)
  7. test_t3_07_f1_x_f5_pit_screeners_and_short_window_calibration_warnings (F1 x F5)
  8. test_t3_08_f6_x_f7_empirical_reports_reconciled_with_production_lockstep (F6 x F7)
  9. test_t3_09_f3_x_f7_backend_strategy_payload_consumed_by_frontend_evidence_model (F3 x F7)
 10. test_t3_10_f7_x_f8_readonly_export_lockstep_workflows_and_handover_docs (F7 x F8)
"""
from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import (
    BASELINE_STRATEGY_FAMILIES,
    CANONICAL_STRATEGY_IDS,
    REPO_ROOT,
    REQUIRED_HORIZON_KEYS,
    TW_STRESS_COST_PCT,
    VALID_PROMOTION_DECISIONS,
    assert_all_finite,
    assert_calibration_report_schema,
    assert_regression_report_schema,
    assert_sqlite_unchanged,
    bh_subset_bounds_ok,
    extract_js_object_keys,
    extract_metric,
    find_forbidden_imports,
    has_positive_exdiv_impact,
    import_contract_module,
    load_strict_json,
    require_callable_params,
    require_contract_attr,
    require_repo_file,
    run_node_eval,
    run_python_cli,
    snapshot_sqlite_hashes,
    tw_avoidance_return_pct,
    tw_gross_return_pct,
    tw_net_long_return_pct,
    two_sided_normal_p_value,
    wilson_ci95_oracle,
)
from tests_e2e.helpers.synthetic_db import (
    SyntheticMarketFixture,
    append_future_market_rows,
    create_market_fixture_db,
    create_pit_boundary_db,
    finalize_sqlite_file,
)


CORE_PAIRWISE_STRATEGIES: tuple[str, ...] = tuple(
    [sid for sid in CANONICAL_STRATEGY_IDS if sid.startswith("strategy_lab:")]
    + ["rising_storm", "high_risk", "seven_factors", "next_day_pressure"]
)

EXDIV_SL_STRATEGIES: tuple[str, ...] = (
    "strategy_lab:annual_high_proximity",
    "strategy_lab:breakout",
    "strategy_lab:ma20_pullback",
    "strategy_lab:persistent_momentum",
    "strategy_lab:distribution_warning",
)

AVOID_STRATEGY_IDS: frozenset[str] = frozenset(
    {
        "strategy_lab:distribution_warning",
        "distribution_warning",
        "high_risk",
        "next_day_pressure",
    }
)


def _open_session(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionMaker()


def _assert_promotion_gates(test_case: unittest.TestCase, item: dict[str, Any], *, fdr_alpha: float | None = None) -> None:
    """Assert PROJECT.md OOS promotion gate invariants on any promoted strategy/candidate."""
    test_case.assertIn(item["promotion_decision"], VALID_PROMOTION_DECISIONS)
    if item["promotion_decision"] != "promote":
        return

    n = int(extract_metric(item, "sample_count") or 0)
    net_raw = extract_metric(item, "avg_net_return_pct", "avg_return_pct")
    test_case.assertIsNotNone(net_raw, f"Promoted item missing net return: {item}")
    net = float(net_raw)
    pf = extract_metric(item, "profit_factor")
    wr = float(extract_metric(item, "win_rate_pct") or 0.0)
    excess_raw = extract_metric(item, "excess_return_pct", "benchmark_alpha_pct", "alpha_pct")
    test_case.assertIsNotNone(excess_raw, f"Promoted item missing benchmark excess/alpha: {item}")
    excess = float(excess_raw)
    stress_pass = extract_metric(item, "stress_pass", "cost_stress_pass")
    pos_y = int(extract_metric(item, "positive_years") or 0)
    tot_y = int(extract_metric(item, "years_tested") or 0)

    sid = str(item.get("strategy_id") or item.get("candidate_id") or item.get("id") or "")
    direction = str(extract_metric(item, "direction") or "").lower()
    is_avoid = direction == "avoid" or sid in AVOID_STRATEGY_IDS

    test_case.assertGreaterEqual(n, 30, f"Promoted {sid} has n={n} < 30")
    test_case.assertGreater(net, 0.0, f"Promoted {sid} has non-positive net return {net}")
    test_case.assertTrue(
        (pf is not None and float(pf) > 1.0) or (pf is None and wr >= 100.0),
        f"Promoted {sid} failed PF > 1.0 gate (pf={pf}, wr={wr})",
    )
    test_case.assertGreater(excess, 0.0, f"Promoted {sid} failed benchmark alpha > 0 ({excess})")
    if is_avoid:
        test_case.assertIn(stress_pass, (None, True), f"Promoted avoid {sid} invalid stress_pass={stress_pass!r}")
    else:
        test_case.assertIs(stress_pass, True, f"Promoted long {sid} failed +0.20% stress gate")
    if tot_y >= 2:
        test_case.assertGreaterEqual(
            pos_y / tot_y,
            0.5,
            f"Promoted {sid} failed multi-year consistency ({pos_y}/{tot_y})",
        )
    q_val = item.get("fdr_q_value")
    if q_val is not None and fdr_alpha is not None:
        test_case.assertLessEqual(
            float(q_val),
            max(float(fdr_alpha), 0.25) + 1e-4,
            f"Promoted {sid} has excessive fdr_q_value={q_val}",
        )


class TestTier3CrossFeaturePairwise(unittest.TestCase):
    """Tier 3: 10 pairwise cross-feature combination tests with lazy read-only class caching."""

    _class_tmp: tempfile.TemporaryDirectory | None = None
    _market_fx: SyntheticMarketFixture | None = None
    _market_hashes: dict[str, str | None] | None = None
    _sl_payload: dict[str, Any] | None = None
    _reg_core_adj: dict[str, Any] | None = None
    _reg_exdiv_raw: dict[str, Any] | None = None

    @classmethod
    def setUpClass(cls) -> None:
        # Allocate only an isolated TemporaryDirectory here; NEVER eagerly import M1-M3 modules!
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls._market_fx = None
        cls._market_hashes = None
        cls._sl_payload = None
        cls._reg_core_adj = None
        cls._reg_exdiv_raw = None

    @classmethod
    def tearDownClass(cls) -> None:
        cls._market_fx = None
        cls._market_hashes = None
        cls._sl_payload = None
        cls._reg_core_adj = None
        cls._reg_exdiv_raw = None
        if cls._class_tmp is not None:
            cls._class_tmp.cleanup()
            cls._class_tmp = None

    def _get_market_fx(self) -> tuple[SyntheticMarketFixture, dict[str, str | None]]:
        cls = type(self)
        if cls._market_fx is None:
            assert cls._class_tmp is not None
            fx = create_market_fixture_db(
                cls._class_tmp.name,
                include_adjusted=True,
                include_anomalies=True,
                leave_active_wal=False,
                filename="tier3_shared_market.db",
            )
            cls._market_fx = fx
            cls._market_hashes = snapshot_sqlite_hashes(fx.db_path)
        assert cls._market_hashes is not None
        return cls._market_fx, cls._market_hashes

    def _get_cached_sl_payload(self) -> dict[str, Any]:
        cls = type(self)
        if cls._sl_payload is None:
            sl_mod = import_contract_module(self, "backend.services.strategy_lab")
            build_payload = require_contract_attr(self, sl_mod, "build_strategy_lab_payload")
            fx, hashes = self._get_market_fx()
            eng, db = _open_session(fx.db_path)
            try:
                payload = build_payload(db)
            finally:
                db.close()
                eng.dispose()
            assert_sqlite_unchanged(self, hashes, fx.db_path, context="Tier 3 cached build_strategy_lab_payload")
            cls._sl_payload = payload
        return cls._sl_payload

    def _get_cached_core_regression(self) -> dict[str, Any]:
        cls = type(self)
        if cls._reg_core_adj is None:
            reg_mod = import_contract_module(self, "backend.services.strategy_regression")
            run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")
            fx, hashes = self._get_market_fx()
            report = run_reg(
                fx.db_path,
                strategies=list(CORE_PAIRWISE_STRATEGIES),
                include_adjusted=True,
            )
            assert_sqlite_unchanged(self, hashes, fx.db_path, context="Tier 3 cached core regression")
            assert_regression_report_schema(self, report, expected_strategies=CORE_PAIRWISE_STRATEGIES)
            cls._reg_core_adj = report
        return cls._reg_core_adj

    def _get_cached_exdiv_raw_regression(self) -> dict[str, Any]:
        cls = type(self)
        if cls._reg_exdiv_raw is None:
            reg_mod = import_contract_module(self, "backend.services.strategy_regression")
            run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")
            fx, hashes = self._get_market_fx()
            report = run_reg(
                fx.db_path,
                strategies=list(EXDIV_SL_STRATEGIES),
                include_adjusted=False,
            )
            assert_sqlite_unchanged(self, hashes, fx.db_path, context="Tier 3 cached exdiv raw regression")
            assert_regression_report_schema(self, report, expected_strategies=EXDIV_SL_STRATEGIES)
            cls._reg_exdiv_raw = report
        return cls._reg_exdiv_raw

    # 1. F1 x F2
    def test_t3_01_f1_x_f2_pit_hardening_end_to_end_in_regression(self) -> None:
        se_mod = import_contract_module(self, "backend.services.screening_engine")
        val_mod = import_contract_module(self, "backend.services.valuation_engine")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")

        triple_fn = require_contract_attr(self, se_mod, "screening_triple_confirmation")
        val_pit_fn = require_contract_attr(self, val_mod, "evaluate_valuation_pit")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")
        require_callable_params(self, triple_fn, ("pit_strict", "group_map"))

        f1_strats = (
            "triple_confirmation",
            "rising_storm",
            "high_risk",
            "seven_factors",
            "pattern_rankings",
            "key_branch",
            "entry_signal",
            "valuation_engine",
            "etf_recommendations",
        )

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14", filename="clean_pit.db")
            db_clean = pit["db_path"]
            as_of_str = pit["as_of"]
            as_of_dt = date.fromisoformat(as_of_str)

            # Direct F1 verification on clean PIT DB
            eng, db = _open_session(db_clean)
            try:
                tc_rows = triple_fn(db, as_of=as_of_dt, pit_strict=True, group_map=pit["group_map"])
                tc_ids = {r["stock_id"] for r in tc_rows}
                self.assertIn("8358", tc_ids)
                self.assertNotIn("2330", tc_ids)

                val_map = val_pit_fn(db, as_of_dt)
                self.assertIn("8358", val_map)
                self.assertNotEqual(val_map["8358"].get("valuation_tier") or val_map["8358"].get("tier"), "瘋狂")
            finally:
                db.close()
                eng.dispose()

            # Clone clean DB -> poison mutable caches & append 35 extreme future trading days
            db_mutated = Path(td) / "mutated_pit.db"
            shutil.copy2(db_clean, db_mutated)
            conn = sqlite3.connect(str(db_mutated))
            try:
                conn.execute("UPDATE branch_point_nature SET nature = 'foreign' WHERE securities_trader_id = '9200'")
                conn.execute(
                    "UPDATE valuation_snapshot SET tier = '便宜', forecast_eps = 999.0 WHERE stock_id = '8358'"
                )
                conn.commit()
            finally:
                conn.close()
            append_future_market_rows(db_mutated, extra_days=35, seed=777, extreme_reversals=True)

            before_clean = snapshot_sqlite_hashes(db_clean)
            before_mut = snapshot_sqlite_hashes(db_mutated)

            rep_clean = run_reg(
                db_clean,
                as_of=as_of_str,
                start_date="2026-04-01",
                end_date=as_of_str,
                strategies=list(f1_strats),
            )
            rep_mut = run_reg(
                db_mutated,
                as_of=as_of_str,
                start_date="2026-04-01",
                end_date=as_of_str,
                strategies=list(f1_strats),
            )
            assert_sqlite_unchanged(self, before_clean, db_clean, context="F1xF2 clean DB")
            assert_sqlite_unchanged(self, before_mut, db_mutated, context="F1xF2 mutated DB")
            assert_regression_report_schema(self, rep_clean, expected_strategies=f1_strats)
            assert_regression_report_schema(self, rep_mut, expected_strategies=f1_strats)

            active_count = sum(
                1 for s in f1_strats if int(rep_clean["strategies"][s]["data_window"]["signal_count"]) > 0
            )
            self.assertGreaterEqual(
                active_count,
                3,
                f"Expected >= 3 non-empty F1 screeners in regression PIT window; got {active_count}",
            )
            self.assertGreater(
                int(rep_clean["strategies"]["valuation_engine"]["data_window"]["signal_count"]),
                0,
                "Expected valuation_engine to emit signals in F1xF2 PIT window",
            )

            for sid in f1_strats:
                sc = rep_clean["strategies"][sid]
                sm = rep_mut["strategies"][sid]
                self.assertEqual(sc["status"], sm["status"], f"{sid}: status drifted after future/cache mutation")
                self.assertEqual(
                    sc["data_window"]["signal_count"],
                    sm["data_window"]["signal_count"],
                    f"{sid}: signal_count leaked future rows or poisoned caches",
                )
                self.assertEqual(
                    sc["data_window"]["distinct_stocks"],
                    sm["data_window"]["distinct_stocks"],
                    f"{sid}: distinct_stocks leaked future rows or poisoned caches",
                )
                self.assertEqual(
                    sc["skipped_counts"],
                    sm["skipped_counts"],
                    f"{sid}: skipped_counts leaked future rows or poisoned caches",
                )
                for hk in REQUIRED_HORIZON_KEYS:
                    hc = sc["horizons"][hk]
                    hm = sm["horizons"][hk]
                    if int(hc.get("sample_count") or 0) > 0 or int(hm.get("sample_count") or 0) > 0:
                        for mk in ("sample_count", "avg_gross_return_pct", "avg_net_return_pct", "win_rate_pct"):
                            self.assertEqual(
                                hc[mk],
                                hm[mk],
                                f"{sid}.{hk}.{mk} drifted after poisoning mutable caches / appending future rows",
                            )

    # 2. F2 x F3
    def test_t3_02_f2_x_f3_multi_horizon_metrics_benchmark_and_ic_consistency(self) -> None:
        report = self._get_cached_core_regression()

        cov_k = report["coverage"]["kline_technical"]
        self.assertGreaterEqual(int(cov_k["distinct_stocks"]), 20)
        cov_first = str(cov_k["first_date"])[:10]
        cov_last = str(cov_k["last_date"])[:10]

        # Benchmark T+1 compounding consistency
        b1 = report["benchmark"]["horizons"]["1d"]
        b_c2c = float(b1["close_to_close_pct"])
        b_gap = float(b1["overnight_gap_pct"])
        b_o2c = float(b1["open_to_close_pct"])
        b_comp = ((1.0 + b_gap / 100.0) * (1.0 + b_o2c / 100.0) - 1.0) * 100.0
        self.assertAlmostEqual(b_c2c, b_comp, delta=0.35, msg="Benchmark T+1 close-to-close compounding mismatch")

        self.assertGreaterEqual(len(report["strategy_lab_variants"]), 28)

        checked_ready_long = 0
        for sid, entry in report["strategies"].items():
            dw = entry["data_window"]
            if int(dw["signal_count"]) > 0:
                self.assertLessEqual(int(dw["distinct_stocks"]), int(cov_k["distinct_stocks"]))
                if dw.get("first_date"):
                    self.assertGreaterEqual(str(dw["first_date"])[:10], cov_first)
                if dw.get("last_date"):
                    self.assertLessEqual(str(dw["last_date"])[:10], cov_last)

            if sid.startswith("strategy_lab:") and sid != "strategy_lab:market_view":
                self.assertIsInstance(entry["managed_metrics"], dict, f"{sid} must report managed_metrics dict")
                if entry["status"] == "ready":
                    self.assertGreater(len(entry["by_year"]), 0, f"{sid} ready family must report by_year")

            if entry["status"] != "ready":
                continue

            self.assertGreaterEqual(int(entry["positive_years"]), 0)
            self.assertLessEqual(int(entry["positive_years"]), int(entry["years_tested"]))

            h1 = entry["horizons"]["1d"]
            if int(h1.get("sample_count") or 0) > 0:
                c2c = float(h1["close_to_close_avg_pct"])
                gap = float(h1["overnight_gap_avg_pct"])
                o2c = float(h1["open_to_close_gross_avg_pct"])
                if entry["direction"] == "long":
                    comp = ((1.0 + gap / 100.0) * (1.0 + o2c / 100.0) - 1.0) * 100.0
                    self.assertAlmostEqual(c2c, comp, delta=0.50, msg=f"{sid} 1d compounding mismatch")
                    self.assertAlmostEqual(
                        float(h1["avg_gross_return_pct"]),
                        o2c,
                        delta=0.02,
                        msg=f"{sid} 1d avg_gross_return_pct != open_to_close_gross_avg_pct",
                    )
                elif entry["direction"] == "avoid":
                    self.assertAlmostEqual(
                        abs(float(h1["avg_gross_return_pct"])),
                        abs(o2c),
                        delta=0.02,
                        msg=f"{sid} avoid 1d gross magnitude != |open_to_close_gross_avg_pct|",
                    )

            for hk in REQUIRED_HORIZON_KEYS:
                hm = entry["horizons"][hk]
                n = int(hm.get("sample_count") or 0)
                if n <= 0:
                    continue
                if entry["direction"] == "long":
                    checked_ready_long += 1
                    self.assertAlmostEqual(
                        float(hm["excess_return_pct"]),
                        float(hm["avg_net_return_pct"]) - float(hm["benchmark_return_pct"]),
                        delta=0.02,
                        msg=f"{sid}.{hk} alpha identity mismatch",
                    )
                wr = float(hm["win_rate_pct"])
                ci = hm["win_rate_ci95"]
                o_lo, o_hi = wilson_ci95_oracle(int(round(wr * n / 100.0)), n)
                self.assertAlmostEqual(float(ci[0]), float(o_lo), delta=0.25)
                self.assertAlmostEqual(float(ci[1]), float(o_hi), delta=0.25)

                self.assertLessEqual(float(hm["worst_net_return_pct"]), float(hm["p10_net_return_pct"]) + 1e-6)
                self.assertLessEqual(float(hm["p10_net_return_pct"]), float(hm["median_net_return_pct"]) + 1e-6)

                if int(hm.get("exit_day_count") or 0) >= 2:
                    t_val = hm.get("daily_t_stat")
                    self.assertIsNotNone(t_val, f"{sid}.{hk} exit_day_count>=2 missing daily_t_stat")
                    t_f = float(t_val)
                    self.assertTrue(math.isfinite(t_f))
                    avg_r = float(hm["avg_net_return_pct"])
                    if abs(avg_r) > 1e-3:
                        self.assertEqual(math.copysign(1.0, t_f), math.copysign(1.0, avg_r))

                mdd = hm.get("sleeve_max_drawdown_pct")
                if mdd is not None:
                    self.assertTrue(-100.0 <= float(mdd) <= 0.0)

        self.assertGreater(checked_ready_long, 0)

        # Cross-sectional IC consistency on strategy_lab:market_view
        mv = report["strategies"]["strategy_lab:market_view"]
        self.assertEqual(mv["status"], "ready")
        cs = mv["cross_sectional"]
        self.assertIsInstance(cs, dict)
        self.assertTrue(-1.0 <= float(cs["pearson_ic"]) <= 1.0)
        self.assertTrue(-1.0 <= float(cs["spearman_rank_ic"]) <= 1.0)
        self.assertTrue(math.isfinite(float(cs["ic_ir"])))
        self.assertAlmostEqual(
            float(cs["top_bottom_spread_pct"]),
            float(cs["top_quintile_return_pct"]) - float(cs["bottom_quintile_return_pct"]),
            delta=0.02,
        )
        by_h = cs["by_horizon"]
        self.assertIsInstance(by_h, dict)
        self.assertGreater(len(by_h), 0)
        self.assertTrue(set(by_h.keys()).issubset(set(REQUIRED_HORIZON_KEYS)))
        for hk, sub in by_h.items():
            if isinstance(sub, dict):
                for ic_k in ("pearson_ic", "spearman_rank_ic"):
                    if sub.get(ic_k) is not None:
                        self.assertTrue(-1.0 <= float(sub[ic_k]) <= 1.0, f"market_view.by_horizon.{hk}.{ic_k}")

    # 3. F1 x F3
    def test_t3_03_f1_x_f3_next_open_costs_and_avoidance_parity_across_engines(self) -> None:
        bt_mod = import_contract_module(self, "backend.services.backtest")
        pb_mod = import_contract_module(self, "backend.services.pattern_backtester")
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")

        bt_fn = require_contract_attr(self, bt_mod, "backtest_strong_buy")
        pb_fn = require_contract_attr(self, pb_mod, "run_pattern_rank_backtest")
        require_callable_params(self, bt_fn, ("execution_mode", "apply_costs"))
        require_callable_params(self, pb_fn, ("apply_costs", "include_weighted", "avoidance_for_bearish"))

        expected_gross = tw_gross_return_pct(102.0, 112.2)
        expected_net = tw_net_long_return_pct(102.0, 112.2)
        expected_avoid = tw_avoidance_return_pct(100.0, 92.0)

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            bt_sig_dt = date.fromisoformat(pit["bt_sig_date"])
            bt_exit_p1_dt = date.fromisoformat(pit["bt_exit_date_plus1"])

            eng, db = _open_session(pit["db_path"])
            try:
                bt_next = bt_fn(
                    db,
                    bt_sig_dt,
                    bt_exit_p1_dt,
                    hold_days=5,
                    min_volume=1000,
                    execution_mode="next_open",
                    apply_costs=True,
                )
                bt_legacy = bt_fn(
                    db,
                    bt_sig_dt,
                    bt_exit_p1_dt,
                    hold_days=5,
                    min_volume=1000,
                    execution_mode="legacy_close",
                    apply_costs=False,
                )
                pb_cost = pb_fn(
                    db,
                    start_date=bt_sig_dt,
                    end_date=bt_sig_dt,
                    hold_days=5,
                    min_score=0.0,
                    rank_limit=20,
                    apply_costs=True,
                    include_weighted=True,
                    avoidance_for_bearish=True,
                )
                pb_raw = pb_fn(
                    db,
                    start_date=bt_sig_dt,
                    end_date=bt_sig_dt,
                    hold_days=5,
                    min_score=0.0,
                    rank_limit=20,
                    apply_costs=False,
                    include_weighted=False,
                    avoidance_for_bearish=False,
                )
            finally:
                db.close()
                eng.dispose()

            # Engine 1: backtest_strong_buy (returns list[dict] with buy_price & return_pct)
            self.assertIsInstance(bt_next, list)
            self.assertIsInstance(bt_legacy, list)
            sids_next = {str(t["stock_id"]) for t in bt_next}
            self.assertIn("8358", sids_next)
            self.assertNotIn("1901", sids_next, "Limit-up locked 1901 must be skipped in next_open backtest")
            t8358_next = next(t for t in bt_next if str(t["stock_id"]) == "8358")
            self.assertAlmostEqual(float(t8358_next["buy_price"]), 102.0, delta=0.02)
            bt_net_ret = float(t8358_next["return_pct"])
            self.assertAlmostEqual(bt_net_ret, expected_net, delta=0.03)

            t8358_leg = next(t for t in bt_legacy if str(t["stock_id"]) == "8358")
            self.assertLess(bt_net_ret, float(t8358_leg["return_pct"]))

            # Engine 2: pattern_backtester parity with backtest_strong_buy & oracle
            bull_cost = next(
                (g for g in (pb_cost.get("groups") or []) if g.get("direction") == "bullish" and g.get("pattern_id") == "bullish_engulfing"),
                None,
            )
            bull_raw = next(
                (g for g in (pb_raw.get("groups") or []) if g.get("direction") == "bullish" and g.get("pattern_id") == "bullish_engulfing"),
                None,
            )
            bear_cost = next(
                (g for g in (pb_cost.get("groups") or []) if g.get("direction") == "bearish" and g.get("pattern_id") == "bearish_engulfing"),
                None,
            )
            self.assertIsNotNone(bull_cost)
            self.assertIsNotNone(bull_raw)
            self.assertIsNotNone(bear_cost)
            self.assertAlmostEqual(float(bull_cost["avg_return_pct"]), bt_net_ret, delta=0.03)
            self.assertAlmostEqual(
                float(bull_raw["avg_return_pct"]) - float(bull_cost["avg_return_pct"]),
                expected_gross - expected_net,
                delta=0.03,
            )
            self.assertAlmostEqual(float(bear_cost["avg_return_pct"]), expected_avoid, delta=0.03)

        # Engine 3: strategy_regression methodology & Strategy Lab public cost constants parity
        report = self._get_cached_core_regression()
        meth = report["methodology"]
        self.assertAlmostEqual(float(meth["buy_commission_pct"]), float(require_contract_attr(self, sl_mod, "BUY_COMMISSION_PCT")), places=4)
        self.assertAlmostEqual(float(meth["sell_commission_pct"]), float(require_contract_attr(self, sl_mod, "SELL_COMMISSION_PCT")), places=4)
        self.assertAlmostEqual(float(meth["sell_tax_pct"]), float(require_contract_attr(self, sl_mod, "SELL_TAX_PCT")), places=4)
        self.assertAlmostEqual(float(meth["slippage_bps_per_side"]), float(require_contract_attr(self, sl_mod, "SLIPPAGE_BPS_PER_SIDE")), places=2)
        self.assertAlmostEqual(float(meth["stress_cost_pct"]), float(require_contract_attr(self, sl_mod, "ADDITIONAL_STRESS_COST_PCT")), places=4)

        checked_long = 0
        checked_avoid = 0
        total_limit_locked = 0
        for sid, entry in report["strategies"].items():
            total_limit_locked += int(entry["skipped_counts"]["limit_locked"])
            if entry["status"] != "ready":
                continue
            h5 = entry["horizons"]["5d"]
            if int(h5.get("sample_count") or 0) <= 0:
                continue
            gross = float(h5["avg_gross_return_pct"])
            net = float(h5["avg_net_return_pct"])
            if entry["direction"] == "long":
                checked_long += 1
                self.assertTrue(0.68 <= (gross - net) <= 0.95, f"{sid} cost drag out of range: {gross - net}")
                self.assertAlmostEqual(float(h5["stress_avg_net_return_pct"]), net - TW_STRESS_COST_PCT, delta=0.02)
            elif entry["direction"] == "avoid":
                checked_avoid += 1
                self.assertAlmostEqual(gross, net, delta=1e-5)
                self.assertIsNone(h5.get("stress_pass"))

        self.assertGreater(checked_long, 0)
        self.assertGreater(checked_avoid, 0)
        self.assertGreaterEqual(total_limit_locked, 1, "Anomaly market fixture should trigger >= 1 limit_locked skip")

    # 4. F4 x F2
    def test_t3_04_f4_x_f2_adjusted_research_ex_dividend_in_regression(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        fx, hashes = self._get_market_fx()

        # Verify 2603 actually has positive dividend rows in kline_adjusted_research
        conn = sqlite3.connect(str(fx.db_path))
        try:
            div_cnt = conn.execute(
                "SELECT COUNT(*) FROM kline_adjusted_research WHERE stock_id = '2603' AND dividend > 0"
            ).fetchone()[0]
            self.assertGreaterEqual(int(div_cnt), 1)
        finally:
            conn.close()

        rep_raw = self._get_cached_exdiv_raw_regression()
        rep_core_adj = self._get_cached_core_regression()

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out_reg_adj"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--strategies",
                    ",".join(EXDIV_SL_STRATEGIES),
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc.returncode, 0, f"CLI --include-adjusted failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, hashes, fx.db_path, context="F4xF2 CLI --include-adjusted")

            cli_adj = load_strict_json(out_dir / "regression_report.json")
            assert_regression_report_schema(self, cli_adj, expected_strategies=EXDIV_SL_STRATEGIES)

            adj_key_candidates = ("ex_dividend_sensitivity", "adjusted_comparison", "adjusted_audit")
            py_adj_block = next((rep_core_adj[k] for k in adj_key_candidates if rep_core_adj.get(k) is not None), None)
            cli_adj_block = next((cli_adj[k] for k in adj_key_candidates if cli_adj.get(k) is not None), None)
            self.assertIsInstance(py_adj_block, dict, "Python regression include_adjusted=True missing adjusted section")
            self.assertIsInstance(cli_adj_block, dict, "CLI regression --include-adjusted missing adjusted section")
            assert_all_finite(self, py_adj_block, path="$.py_adjusted")
            assert_all_finite(self, cli_adj_block, path="$.cli_adjusted")

            for sid in EXDIV_SL_STRATEGIES:
                self.assertEqual(
                    rep_raw["strategies"][sid]["data_window"]["signal_count"],
                    cli_adj["strategies"][sid]["data_window"]["signal_count"],
                    f"{sid}: --include-adjusted must not drop raw signal detections",
                )

            self.assertTrue(
                has_positive_exdiv_impact(cli_adj_block) or has_positive_exdiv_impact(py_adj_block),
                f"Adjusted comparison must quantify positive dividend impact on 2603/2609 cohort; got {cli_adj_block!r}",
            )

            md_text = (out_dir / "regression_report.md").read_text(encoding="utf-8").lower()
            self.assertTrue(
                any(tok in md_text for tok in ("adjust", "ex-div", "ex_div", "除權息", "除息", "還原")),
                "regression_report.md run with --include-adjusted should reference adjusted/ex-dividend comparison",
            )

    # 5. F4 x F5
    def test_t3_05_f4_x_f5_adjusted_research_ex_dividend_in_calibration(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
        require_repo_file(self, "scripts/run_strategy_calibration.py")

        with tempfile.TemporaryDirectory() as td:
            fx_adj = create_market_fixture_db(td, include_adjusted=True, filename="with_adj.db")
            fx_no_adj = create_market_fixture_db(td, include_adjusted=False, filename="no_adj.db")
            before_adj = snapshot_sqlite_hashes(fx_adj.db_path)
            before_noadj = snapshot_sqlite_hashes(fx_no_adj.db_path)

            rep_adj = run_cal(
                fx_adj.db_path,
                families=["annual_high_proximity", "breakout", "ma20_pullback"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            rep_noadj = run_cal(
                fx_no_adj.db_path,
                families=["annual_high_proximity", "breakout", "ma20_pullback"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            assert_sqlite_unchanged(self, before_adj, fx_adj.db_path, context="F4xF5 with_adj API")
            assert_sqlite_unchanged(self, before_noadj, fx_no_adj.db_path, context="F4xF5 no_adj API")
            assert_calibration_report_schema(self, rep_adj)
            assert_calibration_report_schema(self, rep_noadj)

            ex_div_adj = rep_adj["ex_dividend_sensitivity"]
            self.assertIsInstance(ex_div_adj, dict)
            self.assertGreater(len(ex_div_adj), 0)
            assert_all_finite(self, ex_div_adj, path="$.ex_dividend_sensitivity")
            self.assertTrue(
                has_positive_exdiv_impact(ex_div_adj),
                f"Calibration ex_dividend_sensitivity must show positive dividend uplift on 2603/2609; got {ex_div_adj!r}",
            )
            self.assertGreaterEqual(len(rep_adj["before_after"]), 1)

            # Missing kline_adjusted_research degrades cleanly
            ex_div_no = rep_noadj["ex_dividend_sensitivity"]
            if isinstance(ex_div_no, dict) and len(ex_div_no) > 0:
                zero_count = any(
                    isinstance(ex_div_no.get(k), (int, np.integer))
                    and not isinstance(ex_div_no.get(k), (bool, np.bool_))
                    and int(ex_div_no.get(k)) == 0
                    for k in ("event_count", "dividend_events", "matched_rows")
                )
                self.assertTrue(
                    ex_div_no.get("available") is False
                    or str(ex_div_no.get("status") or "").lower() in {"unavailable", "skipped", "not_available", "missing_table"}
                    or zero_count,
                    f"Missing adjusted table must not fabricate ex_dividend_sensitivity: {ex_div_no!r}",
                )
            else:
                self.assertIn(ex_div_no, (None, {}))
            self.assertGreaterEqual(len(rep_noadj["before_after"]), 1)

            # CLI verification with --include-adjusted
            out_dir = Path(td) / "out_cal_adj"
            proc = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database",
                    str(fx_adj.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--families",
                    "annual_high_proximity,breakout,ma20_pullback",
                    "--skip-screeners",
                    "--skip-candidates",
                    "--include-adjusted",
                ],
            )
            self.assertEqual(proc.returncode, 0, f"Calibration CLI --include-adjusted failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, before_adj, fx_adj.db_path, context="F4xF5 CLI")
            cli_cal = load_strict_json(out_dir / "calibration_report.json")
            assert_calibration_report_schema(self, cli_cal)
            self.assertIsInstance(cli_cal["ex_dividend_sensitivity"], dict)
            self.assertGreater(len(cli_cal["ex_dividend_sensitivity"]), 0)
            self.assertGreater(len((out_dir / "calibration_report.md").read_text(encoding="utf-8").strip()), 200)

    # 6. F5 x F6
    def test_t3_06_f5_x_f6_calibration_and_candidate_shared_multiple_testing_budget(self) -> None:
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
        fx, hashes = self._get_market_fx()

        rep_no_cand = run_cal(
            fx.db_path,
            families=["annual_high_proximity", "breakout"],
            include_screeners=False,
            include_candidates=False,
            include_market_view=False,
        )
        rep_with_cand = run_cal(
            fx.db_path,
            families=["annual_high_proximity", "breakout"],
            include_screeners=False,
            include_candidates=True,
            include_market_view=False,
        )
        assert_sqlite_unchanged(self, hashes, fx.db_path, context="F5xF6 shared budget")
        assert_calibration_report_schema(self, rep_no_cand)
        assert_calibration_report_schema(self, rep_with_cand)

        self.assertEqual(len(rep_no_cand["candidate_strategies"]), 0)
        self.assertGreaterEqual(len(rep_with_cand["candidate_strategies"]), 1)

        mt0 = rep_no_cand["multiple_testing"]
        mt1 = rep_with_cand["multiple_testing"]
        raw_m0, raw_m1 = mt0["total_trials"], mt1["total_trials"]
        self.assertTrue(isinstance(raw_m0, (int, np.integer)) and not isinstance(raw_m0, bool))
        self.assertTrue(isinstance(raw_m1, (int, np.integer)) and not isinstance(raw_m1, bool))
        m0, m1 = int(raw_m0), int(raw_m1)
        b0, b1 = float(mt0["bonferroni_t_threshold"]), float(mt1["bonferroni_t_threshold"])

        all_items = list(rep_with_cand["before_after"]) + list(rep_with_cand["candidate_strategies"])
        self.assertGreaterEqual(m1, m0, f"Adding candidates must not shrink total_trials ({m1} < {m0})")
        self.assertGreaterEqual(
            m1,
            len(all_items),
            f"Shared total_trials ({m1}) must cover all calibrated + candidate items ({len(all_items)})",
        )
        self.assertGreaterEqual(
            b1,
            b0 - 1e-4,
            f"Adding candidates must not relax bonferroni_t_threshold ({b1} < {b0})",
        )

        # Joint BH-FDR subset invariants across before_after + candidate_strategies
        obs_p2: list[float] = []
        obs_p1: list[float] = []
        obs_q: list[float] = []
        fdr_alpha = float(mt1["fdr_alpha"])
        for item in all_items:
            _assert_promotion_gates(self, item, fdr_alpha=fdr_alpha)
            q_val = item.get("fdr_q_value")
            t_val = extract_metric(item, "daily_t_stat", "t_stat")
            if q_val is not None and t_val is not None and math.isfinite(float(t_val)):
                tf = float(t_val)
                p2 = two_sided_normal_p_value(tf)
                p1 = 0.5 * p2 if tf > 0.0 else 1.0 - 0.5 * p2
                obs_p2.append(p2)
                obs_p1.append(p1)
                obs_q.append(float(q_val))

        if obs_q:
            self.assertGreaterEqual(m1, len(obs_q))
            ok2, r2 = bh_subset_bounds_ok(obs_p2, obs_q, m1, tol_raw=2e-3)
            ok1, r1 = bh_subset_bounds_ok(obs_p1, obs_q, m1, tol_raw=2e-3)
            self.assertTrue(
                ok2 or ok1,
                f"Joint BH-FDR subset invariants failed (2-sided: {r2}; 1-sided: {r1}; M={m1}, K={len(obs_q)})",
            )

    # 7. F1 x F5
    def test_t3_07_f1_x_f5_pit_screeners_and_short_window_calibration_warnings(self) -> None:
        bulk_mod = import_contract_module(self, "backend.services.screening_bulk")
        opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
        bulk_inst = require_contract_attr(self, bulk_mod, "bulk_institutional_nets")
        bulk_branch = require_contract_attr(self, bulk_mod, "bulk_branch_nets")
        run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
        require_callable_params(self, bulk_inst, ("strict_recency",))
        require_callable_params(self, bulk_branch, ("strict_recency",))

        with tempfile.TemporaryDirectory() as td:
            fx_a = create_market_fixture_db(
                td,
                start_date="2020-01-02",
                end_date="2025-12-31",
                inst_days=65,
                chip_days=55,
                filename="t307_a.db",
            )
            as_of_pin = fx_a.as_of
            as_of_dt = date.fromisoformat(as_of_pin)

            # Confirm live F1 flows exist on fx_a (proves warning is genuinely <250d depth, not empty tables)
            eng, db = _open_session(fx_a.db_path)
            try:
                inst_res = bulk_inst(db, as_of_dt, (1, 5, 10), strict_recency=True)
                branch_res = bulk_branch(db, as_of_dt, (1, 5, 10), strict_recency=True)
                self.assertIn("8358", inst_res)
                self.assertIsNotNone(inst_res["8358"][1])
                self.assertIn("8358", branch_res)
                self.assertIsNotNone(branch_res["8358"][1])
            finally:
                db.close()
                eng.dispose()

            # Clone, poison mutable caches & append 45 extreme future days in 2026
            db_b = Path(td) / "t307_b.db"
            shutil.copy2(fx_a.db_path, db_b)
            conn = sqlite3.connect(str(db_b))
            try:
                conn.execute("UPDATE branch_point_nature SET nature = 'next_day'")
                conn.execute("UPDATE valuation_snapshot SET tier = '瘋狂', forecast_eps = 0.01")
                conn.commit()
            finally:
                conn.close()
            append_future_market_rows(db_b, extra_days=45, seed=777, extreme_reversals=True)

            before_a = snapshot_sqlite_hashes(fx_a.db_path)
            before_b = snapshot_sqlite_hashes(db_b)

            rep_a = run_cal(
                fx_a.db_path,
                as_of=as_of_pin,
                families=["annual_high_proximity"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            rep_b = run_cal(
                db_b,
                as_of=as_of_pin,
                families=["annual_high_proximity"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            assert_sqlite_unchanged(self, before_a, fx_a.db_path, context="F1xF5 clean DB")
            assert_sqlite_unchanged(self, before_b, db_b, context="F1xF5 future/poisoned DB")
            assert_calibration_report_schema(self, rep_a)
            assert_calibration_report_schema(self, rep_b)

            self.assertEqual(
                rep_a["before_after"],
                rep_b["before_after"],
                "F1xF5 before_after leaked future rows or poisoned caches",
            )
            self.assertEqual(
                rep_a["screener_calibration"],
                rep_b["screener_calibration"],
                "F1xF5 screener_calibration leaked future rows or poisoned caches",
            )

            sc = rep_a["screener_calibration"]
            self.assertTrue(isinstance(sc, (dict, list)) and len(sc) > 0)
            items = list(sc.values()) if isinstance(sc, dict) else list(sc)
            warned = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("sample_depth_warning"):
                    warned += 1
                eval_d = item.get("evaluated_dates") or item.get("evaluated_days") or item.get("trading_days")
                if eval_d is not None and int(eval_d) < 250:
                    self.assertTrue(bool(item.get("sample_depth_warning")), f"<250d screener missing warning: {item}")
                    self.assertNotEqual(item.get("promotion_decision"), "promote")
            self.assertGreater(warned, 0, "Expected >= 1 short-window screener to emit sample_depth_warning")

    # 8. F6 x F7
    def test_t3_08_f6_x_f7_empirical_reports_reconciled_with_production_lockstep(self) -> None:
        json_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")
        md_path = require_repo_file(self, "docs/reports/strategy_regression_analysis.md")
        summary = load_strict_json(json_path)
        assert_all_finite(self, summary)
        md_text = md_path.read_text(encoding="utf-8")

        # Full 5-way production lockstep verification
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        oci_mod = import_contract_module(self, "scripts.ops.oci_pipeline")
        shadow_mod = import_contract_module(self, "scripts.ops.oci_shadow_acceptance")

        model_ver = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        strategies_defs = require_contract_attr(self, sl_mod, "STRATEGIES")
        sl_families = tuple(sorted({s.family for s in strategies_defs}))
        exp_families = tuple(sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES")))
        oci_families = tuple(sorted(require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_FAMILY_IDS")))
        oci_ver = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_MODEL_VERSION")
        shadow_families = tuple(sorted(require_contract_attr(self, shadow_mod, "EXPECTED_STRATEGY_FAMILY_IDS")))

        js_src = require_repo_file(self, "frontend/src/models/strategyEvidenceModel.js").read_text(encoding="utf-8")
        js_names = tuple(sorted(extract_js_object_keys(js_src, r"const\s+FAMILY_NAMES\s*=\s*\{")))
        js_hyps = tuple(sorted(extract_js_object_keys(js_src, r"const\s+HYPOTHESES\s*=\s*\{")))
        chart_src = require_repo_file(self, "frontend/src/views/ChartAnalysis.vue").read_text(encoding="utf-8")
        chart_keys = tuple(
            sorted(extract_js_object_keys(chart_src, r"function\s+strategyFamilyLabel\s*\([^)]*\)\s*\{\s*return\s*\(\s*\{"))
        )

        self.assertEqual(model_ver, oci_ver)
        self.assertEqual(sl_families, exp_families)
        self.assertEqual(exp_families, oci_families)
        self.assertEqual(oci_families, shadow_families)
        self.assertEqual(sl_families, js_names)
        self.assertEqual(sl_families, js_hyps)
        self.assertEqual(sl_families, chart_keys)
        self.assertTrue(set(BASELINE_STRATEGY_FAMILIES).issubset(set(sl_families)))

        base_by_fam = {s.family: s for s in strategies_defs if not s.optimized}
        for fam in BASELINE_STRATEGY_FAMILIES:
            self.assertIn(fam, base_by_fam)
            self.assertIs(base_by_fam[fam].optimized, False)

        # Empirical-to-production reconciliation
        sum_strategies = summary.get("strategies") or (summary.get("regression") or {}).get("strategies") or {}
        self.assertIsInstance(sum_strategies, dict)
        for fam in BASELINE_STRATEGY_FAMILIES:
            self.assertTrue(
                f"strategy_lab:{fam}" in sum_strategies or fam in sum_strategies,
                f"Baseline production family '{fam}' missing from empirical summary JSON",
            )
            self.assertIn(fam, md_text, f"Baseline production family '{fam}' missing from empirical Markdown report")

        cal = summary.get("calibration") if isinstance(summary.get("calibration"), dict) else summary
        ba_items = cal.get("before_after") or []
        cand_items = cal.get("candidate_strategies") or []
        fdr_alpha = float((cal.get("multiple_testing") or {}).get("fdr_alpha") or 0.10)
        promoted_entries: list[tuple[set[str], set[str]]] = []
        for item in list(ba_items) + list(cand_items):
            if isinstance(item, dict) and "promotion_decision" in item:
                _assert_promotion_gates(self, item, fdr_alpha=fdr_alpha)
                if item["promotion_decision"] == "promote":
                    ids = {str(item[k]) for k in ("strategy_id", "candidate_id", "id") if item.get(k)}
                    fams = {str(item["family"])} if item.get("family") else set()
                    promoted_entries.append((ids, fams))

        # Any newly added production family beyond the 9 baselines must have empirical promotion evidence
        extra_fams = set(sl_families) - set(BASELINE_STRATEGY_FAMILIES)
        for extra in sorted(extra_fams):
            matched = any(
                extra in fams or any(pid == extra or pid.endswith(f":{extra}") for pid in ids)
                for ids, fams in promoted_entries
            )
            self.assertTrue(
                matched,
                f"Extra production family '{extra}' lacks a matching 'promote' decision in empirical summary",
            )

        as_of_val = summary.get("as_of") or (summary.get("regression") or {}).get("as_of")
        self.assertTrue(as_of_val)
        self.assertIn(str(as_of_val)[:10], md_text)

    # 9. F3 x F7 (PASSES LIVE ON HEAD!)
    def test_t3_09_f3_x_f7_backend_strategy_payload_consumed_by_frontend_evidence_model(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        model_version = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        payload = self._get_cached_sl_payload()

        self.assertEqual(payload.get("status"), "ready")
        self.assertEqual(payload.get("model_version"), model_version)
        assert_all_finite(self, payload, path="$.strategy_lab_payload")

        # Verify anomaly quarantine behavior directly on backend payload
        dec_by_sid = {str(d["stock_id"]): d for d in (payload.get("stock_decisions") or [])}
        for q_sid in ("1903", "1905"):
            self.assertIn(q_sid, dec_by_sid)
            q_dec = dec_by_sid[q_sid]
            self.assertEqual((q_dec.get("research_quality") or {}).get("status"), "quarantined")
            self.assertEqual(q_dec.get("decision"), "wait_for_signal")
            self.assertEqual((q_dec.get("entry") or {}).get("range"), [])
            self.assertIsNone((q_dec.get("exit") or {}).get("stop"))
        # 2603 (-10.20% ex-div < 35%) must NOT be quarantined
        self.assertIn("2603", dec_by_sid)
        self.assertNotEqual((dec_by_sid["2603"].get("research_quality") or {}).get("status"), "quarantined")

        with tempfile.TemporaryDirectory() as td:
            payload_path = Path(td) / "live_strategy_lab.json"
            payload_path.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")

            node_code = f"""
import fs from 'node:fs';
import {{
  buildStrategyEvidence,
  computeCostSummary,
  filterAndSortSignals,
  hasExecutableTradePlan,
  isStressFragile,
  isStressThin,
  strategyFamilyLabel,
}} from './frontend/src/models/strategyEvidenceModel.js';

const payload = JSON.parse(fs.readFileSync({json.dumps(str(payload_path))}, 'utf8'));
const costSummary = computeCostSummary(payload.methodology?.costs);
const allEv = buildStrategyEvidence(payload, {{ evidenceOnly: false, sortBy: 'stress' }});
const actEv = buildStrategyEvidence(payload, {{ evidenceOnly: true, sortBy: 'stress' }});
const signals = Array.isArray(payload.current_signals) ? payload.current_signals : [];
const tradePlanSigs = filterAndSortSignals(signals, {{ bucket: 'trade_plan' }});
const researchOnlySigs = filterAndSortSignals(signals, {{ bucket: 'research_only' }});
const sigPlanFlags = signals.map((s) => ({{
  stock_id: String(s.stock_id || ''),
  family: String(s.family || ''),
  decision: String(s.decision || ''),
  is_active_signal: s.is_active_signal,
  actionable: s.evidence_gate?.actionable === true,
  entry_range: s.entry?.range || [],
  executable: hasExecutableTradePlan(s),
}}));
const decPlanFlags = Object.fromEntries(
  ['1903', '1905', '2603'].map((sid) => {{
    const d = (payload.stock_decisions || []).find((x) => String(x.stock_id) === sid);
    return [sid, d ? hasExecutableTradePlan(d) : null];
  }})
);
const stressFlags = (allEv.long || []).map((r) => ({{
  family: r.family,
  fragile: isStressFragile(r),
  thin: isStressThin(r),
}}));
console.log(JSON.stringify({{
  costSummary,
  allEv: {{
    excludedUnknownDirectionCount: allEv.excludedUnknownDirectionCount,
    long: allEv.long,
    avoid: allEv.avoid,
  }},
  actEv: {{
    longFamilies: (actEv.long || []).map((r) => r.family),
    avoidFamilies: (actEv.avoid || []).map((r) => r.family),
  }},
  tradePlanCount: tradePlanSigs.length,
  researchOnlyActionableCount: researchOnlySigs.filter((s) => s.evidence_gate?.actionable === true).length,
  sigPlanFlags,
  decPlanFlags,
  stressFlags,
  labels: Object.fromEntries((payload.families || []).map((f) => [f.family, strategyFamilyLabel(f.family)])),
}}));
"""
            proc = run_node_eval(node_code, timeout=60)
            self.assertEqual(proc.returncode, 0, f"Node ESM evaluation failed:\n{proc.stderr}")
            out = json.loads(proc.stdout)

        # 1) Exact TW cost summary parity
        cs = out["costSummary"]
        self.assertAlmostEqual(float(cs["buyCommissionPct"]), 0.1425, places=4)
        self.assertAlmostEqual(float(cs["sellCommissionPct"]), 0.1425, places=4)
        self.assertAlmostEqual(float(cs["sellTaxPct"]), 0.30, places=4)
        self.assertAlmostEqual(float(cs["explicitPct"]), 0.585, places=4)
        self.assertAlmostEqual(float(cs["slippageBpsPerSide"]), 10.0, places=2)
        self.assertAlmostEqual(float(cs["roundTripSlippagePct"]), 0.20, places=4)
        self.assertAlmostEqual(float(cs["totalRoundTripPct"]), 0.785, places=4)

        # 2) Family evidence parity & authoritative backend evidence_gate enforcement
        self.assertEqual(out["allEv"]["excludedUnknownDirectionCount"], 0)
        backend_fams = {f["family"]: f for f in (payload.get("families") or [])}
        gates = (payload.get("evidence_policy") or {}).get("family_gates") or {}
        js_rows = list(out["allEv"]["long"]) + list(out["allEv"]["avoid"])
        self.assertEqual({r["family"] for r in js_rows}, set(backend_fams.keys()))

        expected_actionable_long = sorted(
            fid
            for fid, f in backend_fams.items()
            if f.get("direction") == "long" and (gates.get(fid) or {}).get("actionable") is True
        )
        self.assertEqual(sorted(out["actEv"]["longFamilies"]), expected_actionable_long)

        # Actionable long rows MUST sort before non-actionable rows, and descending by stressed.avgReturnPct
        long_rows = out["allEv"]["long"]
        seen_non_actionable = False
        prev_stressed_act: float | None = None
        for r in long_rows:
            if r["actionable"] is True:
                self.assertFalse(seen_non_actionable, "Actionable long family appeared after non-actionable row")
                st_avg = (r.get("stressed") or {}).get("avgReturnPct")
                if st_avg is not None and prev_stressed_act is not None:
                    self.assertLessEqual(float(st_avg), prev_stressed_act + 1e-9)
                if st_avg is not None:
                    prev_stressed_act = float(st_avg)
            else:
                seen_non_actionable = True

        # Exact metric reconciliation on every family
        for r in js_rows:
            fid = r["family"]
            bf = backend_fams[fid]
            bm = bf["metrics"]
            jm = r["metrics"]
            self.assertTrue(r["label"] and r["label"] != fid)
            self.assertTrue(str(r.get("hypothesis") or "").strip())
            self.assertEqual(jm["sampleCount"], int(bm["sample_count"]))
            if bm.get("avg_return_pct") is not None:
                self.assertAlmostEqual(float(jm["avgReturnPct"]), float(bm["avg_return_pct"]), places=4)
            if bm.get("daily_t_stat") is not None:
                self.assertAlmostEqual(float(jm["dailyTStat"]), float(bm["daily_t_stat"]), places=4)
                if abs(float(bm["avg_return_pct"])) > 1e-3:
                    self.assertEqual(
                        math.copysign(1.0, float(jm["dailyTStat"])),
                        math.copysign(1.0, float(bm["avg_return_pct"])),
                    )
            if bm.get("sleeve_max_drawdown_pct") is not None:
                self.assertAlmostEqual(float(jm["sleeveMaxDrawdownPct"]), float(bm["sleeve_max_drawdown_pct"]), places=4)
                self.assertTrue(-100.0 <= float(jm["sleeveMaxDrawdownPct"]) <= 0.0)

            pf_raw = bm.get("profit_factor")
            wr_raw = bm.get("win_rate_pct")
            n_raw = int(bm.get("sample_count") or 0)
            if pf_raw is None and wr_raw is not None and float(wr_raw) == 100.0 and n_raw > 0:
                self.assertEqual(jm["profitFactorLabel"], "∞（無虧損）")
            elif pf_raw is not None and float(pf_raw) >= 0.0:
                self.assertEqual(jm["profitFactorLabel"], f"{float(pf_raw):.2f}")

            if bf.get("direction") == "avoid":
                self.assertIsNone(r["stressed"], f"Avoidance family {fid} must have stressed=None")
            elif (
                bf.get("direction") == "long"
                and (bf.get("robustness") or {}).get("scope") == "selected_walk_forward_test_trades"
                and bm.get("avg_return_pct") is not None
                and r.get("stressed")
                and r["stressed"].get("avgReturnPct") is not None
            ):
                self.assertAlmostEqual(
                    float(r["stressed"]["avgReturnPct"]),
                    float(bm["avg_return_pct"]) - TW_STRESS_COST_PCT,
                    delta=0.02,
                    msg=f"{fid} stressed return mismatch in frontend model",
                )

        # 3) Executable trade plan & quarantine invariant
        expected_exec_cnt = 0
        for s in out["sigPlanFlags"]:
            er = s["entry_range"]
            has_two_bounds = (
                isinstance(er, list)
                and len(er) == 2
                and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in er)
            )
            expected_exec = (
                s["is_active_signal"] is not False
                and s["actionable"] is True
                and s["decision"] in ("buy_on_confirmation", "wait_pullback")
                and has_two_bounds
            )
            self.assertEqual(s["executable"], expected_exec, f"hasExecutableTradePlan mismatch on {s}")
            if expected_exec:
                expected_exec_cnt += 1
            self.assertNotIn(s["stock_id"], {"1903", "1905"}, "Quarantined stock leaked into current_signals")

        self.assertEqual(out["tradePlanCount"], expected_exec_cnt)
        self.assertEqual(out["researchOnlyActionableCount"], 0)
        self.assertIs(out["decPlanFlags"]["1903"], False)
        self.assertIs(out["decPlanFlags"]["1905"], False)

    # 10. F7 x F8
    def test_t3_10_f7_x_f8_readonly_export_lockstep_workflows_and_handover_docs(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        oci_mod = import_contract_module(self, "scripts.ops.oci_pipeline")
        model_ver = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        oci_ver = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_MODEL_VERSION")
        sl_families = tuple(sorted({s.family for s in require_contract_attr(self, sl_mod, "STRATEGIES")}))
        require_repo_file(self, "scripts/export_strategy_research.py")

        fx, hashes = self._get_market_fx()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "research_export"
            proc = run_python_cli(
                "scripts/export_strategy_research.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir), "--min-stock-count", "0"],
            )
            self.assertEqual(proc.returncode, 0, f"export_strategy_research.py failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, hashes, fx.db_path, context="F7xF8 export_strategy_research")
            summary = load_strict_json(out_dir / "strategy-research-summary.json")
            self.assertEqual(summary["status"], "passed")
            self.assertEqual(summary["payload"]["model_version"], model_ver)
            self.assertEqual(model_ver, oci_ver)

        # 3-way trailing-stop agreement: strategy_lab <-> JS strategyExitPolicyDescription <-> handover docs
        node_proc = run_node_eval(
            "import { strategyExitPolicyDescription } from './frontend/src/models/strategyEvidenceModel.js';"
            "console.log(strategyExitPolicyDescription('bracket_trailing'));"
        )
        self.assertEqual(node_proc.returncode, 0, f"Node probe failed:\n{node_proc.stderr}")
        js_desc = node_proc.stdout.strip()
        self.assertIn("+8%", js_desc)
        self.assertIn("7%", js_desc)

        sb_text = require_repo_file(self, "docs/strategy-backtest.md").read_text(encoding="utf-8")
        bm_text = require_repo_file(self, "docs/backend-maintenance.md").read_text(encoding="utf-8")
        drift_patterns = (
            re.compile(r"達\s*(?<!\d)\+?5%\s*(?:浮盈|MFE)"),
            re.compile(r"(?<!\d)\+?5%\s*浮盈後的\s*7%\s*peak\s*trailing"),
            re.compile(r"bracket[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)[^\n。]*(?:trailing|移動停利)"),
            re.compile(r"(?:trailing|移動停利)[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)"),
        )
        for doc_name, text in (("docs/strategy-backtest.md", sb_text), ("docs/backend-maintenance.md", bm_text)):
            for pat in drift_patterns:
                m = pat.search(text)
                self.assertIsNone(
                    m,
                    f"{doc_name} has stale 5% trailing-stop drift matching {pat.pattern!r}: {m.group(0) if m else ''!r}",
                )
        self.assertRegex(
            sb_text,
            r"(\+?8%\s*(MFE|浮盈)|MFE[^。\n]*8%)",
            "docs/strategy-backtest.md must positively document +8% MFE trailing-stop",
        )

        # Every live lockstep family documented in docs/strategy-backtest.md
        for fam in sl_families:
            self.assertIn(fam, sb_text, f"Live lockstep family '{fam}' missing from docs/strategy-backtest.md")

        # Workflow read-only contract + cross-reference in docs/strategy-backtest.md
        wf_text = require_repo_file(self, ".github/workflows/validate-strategy-research.yml").read_text(encoding="utf-8")
        wf = yaml.safe_load(wf_text)
        self.assertEqual(wf.get("permissions"), {"contents": "read", "actions": "read"})
        self.assertIn("actions/cache/restore@", wf_text)
        self.assertNotIn("actions/cache/save", wf_text)
        self.assertNotIn("wrangler", wf_text.lower())
        self.assertIn("export_strategy_research.py", sb_text)
        self.assertIn("validate-strategy-research.yml", sb_text)

        # Handover docs collectively reference new CLIs and empirical report
        all_docs = "\n".join(
            require_repo_file(self, rel).read_text(encoding="utf-8")
            for rel in (
                "docs/strategy-backtest.md",
                "docs/backend-maintenance.md",
                "README.md",
                "AGENTS.md",
                "docs/deployment.md",
            )
        )
        for req_ref in (
            "run_strategy_regression.py",
            "run_strategy_calibration.py",
            "docs/reports/strategy_regression_analysis.md",
        ):
            self.assertIn(req_ref, all_docs, f"Handover docs missing synchronized reference to '{req_ref}'")

        # Every concrete scripts/*.py mentioned in docs/strategy-backtest.md exists and has zero forbidden imports
        script_re = re.compile(r"(?<![A-Za-z0-9_./-])(scripts/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*\.py)\b")
        sb_scripts = sorted(set(script_re.findall(sb_text)))
        self.assertGreaterEqual(len(sb_scripts), 4)
        for rel_script in sb_scripts:
            p = REPO_ROOT / rel_script
            self.assertTrue(p.is_file(), f"docs/strategy-backtest.md references missing script {rel_script}")
            self.assertEqual(find_forbidden_imports(p), [], f"{rel_script} imports forbidden packages")


if __name__ == "__main__":
    unittest.main()
