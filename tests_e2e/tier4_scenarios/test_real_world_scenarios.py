"""Tier 4 E2E Real-World Taiwan Market Workload Scenarios (S1–S6, 6 Cases).

End-to-end multi-feature workflows strictly offline & isolated:
  S1: test_t4_s1_multi_regime_six_year_market_regression              (F1 + F2 + F3)
  S2: test_t4_s2_nested_walk_forward_calibration_and_noise_rejection  (F5 + F6)
  S3: test_t4_s3_ex_dividend_season_raw_vs_adjusted_audit             (F4 + F2 + F3 + F5)
  S4: test_t4_s4_short_window_chip_inst_tdcc_etf_pit_replay           (F1 + F2 + F3 + F5)
  S5: test_t4_s5_production_readonly_research_gate_and_lockstep_dry_run (F7 + F8)
  S6: test_t4_s6_empirical_deliverable_integrity_and_cross_artifact_audit (F4 + F6 + F8)
"""
from __future__ import annotations

import ast
import copy
import inspect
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
    CANONICAL_STATIC_API_URLS,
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
    run_python_cli_or_fail,
    run_shell_cmd,
    snapshot_sqlite_hashes,
    two_sided_normal_p_value,
    wilson_ci95_oracle,
)
from tests_e2e.helpers.synthetic_db import (
    append_future_market_rows,
    build_synthetic_large_strategy_lab_payload,
    create_market_fixture_db,
    create_noise_market_db,
)


EXPECTED_SCHEDULED_WORKFLOWS = frozenset(
    {
        "backfill-kline-history.yml",
        "backfill-mainforce.yml",
        "daily-refresh-watchdog.yml",
        "deploy-cloudflare-pages.yml",
        "mirror-oci-caches.yml",
        "refresh-etf-holdings.yml",
        "refresh-mainforce-latest.yml",
        "refresh-market-close.yml",
    }
)

AVOID_STRATEGY_IDS = frozenset(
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


def _strip_volatile_ts(obj: Any) -> Any:
    """Recursively strip volatile timestamp fields when comparing PIT read-only dicts."""
    if isinstance(obj, dict):
        return {
            k: _strip_volatile_ts(v)
            for k, v in obj.items()
            if k not in ("updated_at", "generated_at", "computed_at", "timestamp")
        }
    if isinstance(obj, list):
        return [_strip_volatile_ts(x) for x in obj]
    return obj


def _assert_promotion_gates(test_case: unittest.TestCase, item: dict[str, Any], *, fdr_alpha: float | None = None) -> None:
    test_case.assertIn(item["promotion_decision"], VALID_PROMOTION_DECISIONS)
    if item["promotion_decision"] != "promote":
        return

    n = int(extract_metric(item, "sample_count") or 0)
    net_raw = extract_metric(item, "avg_net_return_pct", "avg_return_pct")
    test_case.assertIsNotNone(net_raw)
    net = float(net_raw)
    pf = extract_metric(item, "profit_factor")
    wr = float(extract_metric(item, "win_rate_pct") or 0.0)
    excess_raw = extract_metric(item, "excess_return_pct", "benchmark_alpha_pct", "alpha_pct")
    test_case.assertIsNotNone(excess_raw)
    excess = float(excess_raw)
    stress_pass = extract_metric(item, "stress_pass", "cost_stress_pass")
    pos_y = int(extract_metric(item, "positive_years") or 0)
    tot_y = int(extract_metric(item, "years_tested") or 0)

    sid = str(item.get("strategy_id") or item.get("candidate_id") or item.get("id") or "")
    direction = str(extract_metric(item, "direction") or "").lower()
    is_avoid = direction == "avoid" or sid in AVOID_STRATEGY_IDS

    test_case.assertGreaterEqual(n, 30)
    test_case.assertGreater(net, 0.0)
    test_case.assertTrue((pf is not None and float(pf) > 1.0) or (pf is None and wr >= 100.0))
    test_case.assertGreater(excess, 0.0)
    if is_avoid:
        test_case.assertIn(stress_pass, (None, True))
    else:
        test_case.assertIs(stress_pass, True)
    if tot_y >= 2:
        test_case.assertGreaterEqual(pos_y / tot_y, 0.5)
    q_val = item.get("fdr_q_value")
    if q_val is not None and fdr_alpha is not None:
        test_case.assertLessEqual(float(q_val), max(float(fdr_alpha), 0.25) + 1e-4)


class TestTier4RealWorldTaiwanScenarios(unittest.TestCase):
    """Tier 4: 6 end-to-end real-world Taiwan market workflows (S1–S6)."""

    # S1: Multi-Regime Six-Year Market Regression (F1 + F2 + F3)
    def test_t4_s1_multi_regime_six_year_market_regression(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        repo_db = REPO_ROOT / "chip_strategy.db"
        repo_before = snapshot_sqlite_hashes(repo_db)

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(
                td,
                include_adjusted=True,
                include_anomalies=True,
                leave_active_wal=False,
                filename="s1_market.db",
            )
            fx_before = snapshot_sqlite_hashes(fx.db_path)
            self.assertIsNone(fx_before["wal"])
            self.assertIsNone(fx_before["shm"])

            out_dir = Path(td) / "s1_out"
            proc = run_python_cli_or_fail(
                self,
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_dir),
                    "--min-stock-count",
                    "20",
                ],
                timeout=300,
                context="S1 full 22-strategy regression CLI on 25-stock 6.5y synthetic DB",
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"S1 full regression CLI failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            assert_sqlite_unchanged(self, fx_before, fx.db_path, context="S1 fixture DB")
            assert_sqlite_unchanged(self, repo_before, repo_db, context="S1 repo DB")

            json_path = out_dir / "regression_report.json"
            md_path = out_dir / "regression_report.md"
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())

            report = load_strict_json(json_path)
            assert_regression_report_schema(self, report, expected_strategies=CANONICAL_STRATEGY_IDS)

            # At least 7 of 10 strategy_lab:* ready, >= 28 variants, multi-year & multi-regime coverage
            ready_sl = [
                sid
                for sid in CANONICAL_STRATEGY_IDS
                if sid.startswith("strategy_lab:") and report["strategies"][sid]["status"] == "ready"
            ]
            self.assertGreaterEqual(len(ready_sl), 7, f"Expected >= 7 ready Strategy Lab entries; got {ready_sl}")
            self.assertGreaterEqual(len(report["strategy_lab_variants"]), 28)

            for sid in ready_sl:
                entry = report["strategies"][sid]
                if sid != "strategy_lab:market_view":
                    self.assertGreaterEqual(int(entry["years_tested"]), 4, f"{sid} expected >= 4 years_tested")
                    self.assertGreaterEqual(len(entry["by_regime"]), 2, f"{sid} expected >= 2 regimes")
                    self.assertIsInstance(entry["managed_metrics"], dict)

            # Benchmark T+1 compounding
            b1 = report["benchmark"]["horizons"]["1d"]
            b_comp = ((1.0 + float(b1["overnight_gap_pct"]) / 100.0) * (1.0 + float(b1["open_to_close_pct"]) / 100.0) - 1.0) * 100.0
            self.assertAlmostEqual(float(b1["close_to_close_pct"]), b_comp, delta=0.35)

            # Quantitative diagnostics across all ready strategies & all 5 horizons
            checked_long = 0
            checked_avoid = 0
            for sid, entry in report["strategies"].items():
                if entry["status"] != "ready":
                    continue
                h1 = entry["horizons"]["1d"]
                if entry["direction"] == "long" and int(h1.get("sample_count") or 0) > 0:
                    comp = (
                        (1.0 + float(h1["overnight_gap_avg_pct"]) / 100.0)
                        * (1.0 + float(h1["open_to_close_gross_avg_pct"]) / 100.0)
                        - 1.0
                    ) * 100.0
                    self.assertAlmostEqual(float(h1["close_to_close_avg_pct"]), comp, delta=0.50, msg=sid)

                for hk in REQUIRED_HORIZON_KEYS:
                    hm = entry["horizons"][hk]
                    n = int(hm.get("sample_count") or 0)
                    if n <= 0:
                        continue
                    gross = float(hm["avg_gross_return_pct"])
                    net = float(hm["avg_net_return_pct"])
                    if entry["direction"] == "long":
                        checked_long += 1
                        self.assertTrue(0.68 <= (gross - net) <= 0.95, f"{sid}.{hk} cost drag={gross - net}")
                        self.assertAlmostEqual(float(hm["stress_avg_net_return_pct"]), net - TW_STRESS_COST_PCT, delta=0.02)
                        self.assertAlmostEqual(
                            float(hm["excess_return_pct"]),
                            net - float(hm["benchmark_return_pct"]),
                            delta=0.02,
                        )
                    elif entry["direction"] == "avoid":
                        checked_avoid += 1
                        self.assertAlmostEqual(gross, net, delta=1e-5)
                        self.assertIsNone(hm.get("stress_pass"))

                    wr = float(hm["win_rate_pct"])
                    o_lo, o_hi = wilson_ci95_oracle(int(round(wr * n / 100.0)), n)
                    self.assertAlmostEqual(float(hm["win_rate_ci95"][0]), float(o_lo), delta=0.25)
                    self.assertAlmostEqual(float(hm["win_rate_ci95"][1]), float(o_hi), delta=0.25)

                    if int(hm.get("exit_day_count") or 0) >= 2:
                        t_val = hm.get("daily_t_stat")
                        self.assertIsNotNone(t_val)
                        if abs(net) > 1e-3:
                            self.assertEqual(math.copysign(1.0, float(t_val)), math.copysign(1.0, net))
                    mdd = hm.get("sleeve_max_drawdown_pct")
                    if mdd is not None:
                        self.assertTrue(-100.0 <= float(mdd) <= 0.0)

            self.assertGreater(checked_long, 0)
            self.assertGreater(checked_avoid, 0)

            # market_view cross-sectional IC
            mv_cs = report["strategies"]["strategy_lab:market_view"]["cross_sectional"]
            self.assertIsInstance(mv_cs, dict)
            self.assertTrue(-1.0 <= float(mv_cs["pearson_ic"]) <= 1.0)
            self.assertTrue(-1.0 <= float(mv_cs["spearman_rank_ic"]) <= 1.0)
            self.assertTrue(math.isfinite(float(mv_cs["ic_ir"])))
            self.assertAlmostEqual(
                float(mv_cs["top_bottom_spread_pct"]),
                float(mv_cs["top_quintile_return_pct"]) - float(mv_cs["bottom_quintile_return_pct"]),
                delta=0.02,
            )

            # Anomaly tracking
            anomaly_skips = sum(
                int(e["skipped_counts"]["limit_locked"]) + int(e["skipped_counts"]["discontinuity_quarantine"])
                for e in report["strategies"].values()
            )
            self.assertGreaterEqual(anomaly_skips, 1, "Expected >= 1 limit-locked or discontinuity skip on anomaly DB")

            # Markdown deliverable check
            md_text = md_path.read_text(encoding="utf-8")
            self.assertGreaterEqual(len(md_text), 500)
            self.assertIn(str(report["as_of"])[:10], md_text)
            for tok in ("annual_high_proximity", "market_view", "distribution_warning"):
                self.assertIn(tok, md_text)
            self.assertTrue(any(h in md_text for h in ("1d", "5d", "20d", "T+1")))

    # S2: Nested Walk-Forward Calibration & Noise Rejection (F5 + F6)
    def test_t4_s2_nested_walk_forward_calibration_and_noise_rejection(self) -> None:
        require_repo_file(self, "scripts/run_strategy_calibration.py")
        repo_db = REPO_ROOT / "chip_strategy.db"
        repo_before = snapshot_sqlite_hashes(repo_db)

        with tempfile.TemporaryDirectory() as td:
            # 1) Structured multi-regime Taiwan market DB
            fx = create_market_fixture_db(td, include_adjusted=True, filename="s2_struct.db")
            before_fx = snapshot_sqlite_hashes(fx.db_path)
            out_struct = Path(td) / "out_struct"

            proc_s = run_python_cli_or_fail(
                self,
                "scripts/run_strategy_calibration.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_struct)],
                timeout=300,
                context="S2 structured calibration CLI",
            )
            self.assertEqual(proc_s.returncode, 0, f"S2 structured calibration CLI failed:\n{proc_s.stderr}")
            assert_sqlite_unchanged(self, before_fx, fx.db_path, context="S2 structured DB")

            rep_s = load_strict_json(out_struct / "calibration_report.json")
            assert_calibration_report_schema(self, rep_s)
            md_s = (out_struct / "calibration_report.md").read_text(encoding="utf-8")
            self.assertGreaterEqual(len(md_s.strip()), 400)

            self.assertGreater(len(rep_s["before_after"]), 0)
            self.assertGreater(len(rep_s["candidate_strategies"]), 0)

            # market_view_calibration factor weights & OOS IC
            mv = rep_s["market_view_calibration"]
            self.assertIsInstance(mv, dict)
            weights = mv.get("calibrated_weights") or (mv.get("calibrated") or {}).get("weights") or mv.get("weights")
            self.assertIsInstance(weights, dict)
            for factor in ("trend", "industry_relative_strength", "signed_volume"):
                self.assertIn(factor, weights)
                self.assertGreaterEqual(float(weights[factor]), 0.0)
            rank_ic = extract_metric(mv, "spearman_rank_ic", "rank_ic", "oos_rank_ic")
            ic_ir = extract_metric(mv, "ic_ir", "oos_ic_ir")
            self.assertIsNotNone(rank_ic)
            self.assertTrue(-1.0 <= float(rank_ic) <= 1.0)
            self.assertIsNotNone(ic_ir)
            self.assertTrue(math.isfinite(float(ic_ir)))

            # Shared multiple testing budget + joint BH-FDR + OOS promotion gate parity
            mt = rep_s["multiple_testing"]
            raw_m = mt["total_trials"]
            self.assertTrue(isinstance(raw_m, (int, np.integer)) and not isinstance(raw_m, bool))
            big_m = int(raw_m)
            fdr_alpha = float(mt["fdr_alpha"])
            all_items = list(rep_s["before_after"]) + list(rep_s["candidate_strategies"])
            self.assertGreaterEqual(big_m, len(all_items))

            obs_p2: list[float] = []
            obs_p1: list[float] = []
            obs_q: list[float] = []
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
                ok2, r2 = bh_subset_bounds_ok(obs_p2, obs_q, big_m, tol_raw=2e-3)
                ok1, r1 = bh_subset_bounds_ok(obs_p1, obs_q, big_m, tol_raw=2e-3)
                self.assertTrue(ok2 or ok1, f"S2 joint BH-FDR violated (2-sided={r2}; 1-sided={r1})")

            # 2) Pure-noise zero-drift Gaussian control market DB -> ZERO false promotions!
            noise_db = create_noise_market_db(td, seed=99999, filename="s2_noise.db")
            before_noise = snapshot_sqlite_hashes(noise_db)
            out_noise = Path(td) / "out_noise"

            proc_n = run_python_cli_or_fail(
                self,
                "scripts/run_strategy_calibration.py",
                ["--database", str(noise_db), "--output-dir", str(out_noise), "--skip-screeners"],
                timeout=300,
                context="S2 noise calibration CLI",
            )
            self.assertEqual(proc_n.returncode, 0, f"S2 noise calibration CLI failed:\n{proc_n.stderr}")
            assert_sqlite_unchanged(self, before_noise, noise_db, context="S2 noise DB")

            rep_n = load_strict_json(out_noise / "calibration_report.json")
            assert_calibration_report_schema(self, rep_n)
            for item in list(rep_n["before_after"]) + list(rep_n["candidate_strategies"]):
                self.assertNotEqual(
                    item["promotion_decision"],
                    "promote",
                    f"Pure Gaussian noise market MUST NEVER promote any strategy/candidate: {item}",
                )

        assert_sqlite_unchanged(self, repo_before, repo_db, context="S2 repo DB")

    # S3: Ex-Dividend Season Raw vs Adjusted Audit (F4 + F2 + F3 + F5)
    def test_t4_s3_ex_dividend_season_raw_vs_adjusted_audit(self) -> None:
        require_repo_file(self, "scripts/fetch_research_dataset.py")
        require_repo_file(self, "scripts/run_strategy_regression.py")
        require_repo_file(self, "scripts/run_strategy_calibration.py")
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        build_payload = require_contract_attr(self, sl_mod, "build_strategy_lab_payload")

        repo_db = REPO_ROOT / "chip_strategy.db"
        repo_before = snapshot_sqlite_hashes(repo_db)

        # 1) Dataset script CLI help & repo-DB safety refusal
        help_proc = run_python_cli("scripts/fetch_research_dataset.py", ["--help"], timeout=60)
        self.assertEqual(help_proc.returncode, 0, f"fetch_research_dataset.py --help failed:\n{help_proc.stderr}")
        help_text = help_proc.stdout + "\n" + help_proc.stderr
        for flag in ("--output-db", "--max-stocks", "--years", "--inst-days", "--resume", "--allow-repo-db"):
            self.assertIn(flag, help_text)

        refuse_proc = run_python_cli(
            "scripts/fetch_research_dataset.py",
            ["--output-db", "chip_strategy.db", "--max-stocks", "1"],
            timeout=60,
        )
        self.assertNotEqual(refuse_proc.returncode, 0)
        assert_sqlite_unchanged(self, repo_before, repo_db, context="S3 repo DB guard")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True, include_anomalies=True, filename="s3_exdiv.db")
            before_fx = snapshot_sqlite_hashes(fx.db_path)

            # 2) Confirm 2603 ex-div rows have dividend > 0 in kline_adjusted_research
            ex_dates_2603 = fx.special_dates["ex_div_dates"]["2603"]
            self.assertGreater(len(ex_dates_2603), 0)
            conn = sqlite3.connect(str(fx.db_path))
            try:
                for ex_d in ex_dates_2603:
                    row = conn.execute(
                        "SELECT dividend FROM kline_adjusted_research WHERE stock_id='2603' AND date=?",
                        (ex_d,),
                    ).fetchone()
                    self.assertIsNotNone(row)
                    self.assertGreater(float(row[0]), 0.0)
            finally:
                conn.close()

            # 3) Regression CLI with --include-adjusted
            out_reg = Path(td) / "out_reg"
            scoped = "strategy_lab:annual_high_proximity,strategy_lab:breakout,strategy_lab:ma20_pullback,strategy_lab:persistent_momentum,strategy_lab:distribution_warning"
            proc_reg = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_reg),
                    "--strategies",
                    scoped,
                    "--include-adjusted",
                ],
                timeout=180,
            )
            self.assertEqual(proc_reg.returncode, 0, f"S3 regression CLI failed:\n{proc_reg.stderr}")
            assert_sqlite_unchanged(self, before_fx, fx.db_path, context="S3 regression CLI")
            reg_rep = load_strict_json(out_reg / "regression_report.json")
            assert_regression_report_schema(self, reg_rep, expected_strategies=tuple(scoped.split(",")))
            reg_adj = next(
                (reg_rep[k] for k in ("ex_dividend_sensitivity", "adjusted_comparison", "adjusted_audit") if reg_rep.get(k) is not None),
                None,
            )
            self.assertIsInstance(reg_adj, dict)
            assert_all_finite(self, reg_adj, path="$.s3_reg_adjusted")
            self.assertTrue(
                has_positive_exdiv_impact(reg_adj),
                f"S3 regression adjusted comparison must quantify positive dividend uplift; got {reg_adj!r}",
            )

            # 4) Calibration CLI with --include-adjusted
            out_cal = Path(td) / "out_cal"
            proc_cal = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database",
                    str(fx.db_path),
                    "--output-dir",
                    str(out_cal),
                    "--families",
                    "annual_high_proximity,breakout,ma20_pullback",
                    "--skip-screeners",
                    "--skip-candidates",
                    "--include-adjusted",
                ],
                timeout=180,
            )
            self.assertEqual(proc_cal.returncode, 0, f"S3 calibration CLI failed:\n{proc_cal.stderr}")
            assert_sqlite_unchanged(self, before_fx, fx.db_path, context="S3 calibration CLI")
            cal_rep = load_strict_json(out_cal / "calibration_report.json")
            assert_calibration_report_schema(self, cal_rep)
            ex_div = cal_rep["ex_dividend_sensitivity"]
            self.assertIsInstance(ex_div, dict)
            self.assertGreater(len(ex_div), 0)
            self.assertTrue(
                has_positive_exdiv_impact(ex_div),
                f"S3 calibration ex_dividend_sensitivity must quantify positive dividend uplift or stop-out impact; got {ex_div!r}",
            )
            cal_md = (out_cal / "calibration_report.md").read_text(encoding="utf-8").lower()
            self.assertTrue(any(tok in cal_md for tok in ("ex-div", "ex_div", "adjust", "除權息", "除息", "還原")))

            # 5) Strategy Lab quarantine contrast: 2603 (-10.20% < 35%) NOT quarantined, 1903 (+42% > 35%) quarantined
            eng, db = _open_session(fx.db_path)
            try:
                sl_payload = build_payload(db)
            finally:
                db.close()
                eng.dispose()
            dec_map = {str(d["stock_id"]): d for d in (sl_payload.get("stock_decisions") or [])}
            self.assertNotEqual((dec_map["2603"].get("research_quality") or {}).get("status"), "quarantined")
            self.assertEqual((dec_map["1903"].get("research_quality") or {}).get("status"), "quarantined")

    # S4: Short-Window Chip / Institutional / TDCC / ETF PIT Replay (F1 + F2 + F3 + F5)
    def test_t4_s4_short_window_chip_inst_tdcc_etf_pit_replay(self) -> None:
        bulk_mod = import_contract_module(self, "backend.services.screening_bulk")
        val_mod = import_contract_module(self, "backend.services.valuation_engine")
        pr_mod = import_contract_module(self, "backend.services.pattern_ranker")
        bc_mod = import_contract_module(self, "backend.services.branch_classifier")
        etf_mod = import_contract_module(self, "backend.services.etf_holdings_loader")
        es_mod = import_contract_module(self, "backend.services.entry_signal")
        reg_mod = import_contract_module(self, "backend.services.strategy_regression")

        bulk_inst = require_contract_attr(self, bulk_mod, "bulk_institutional_nets")
        bulk_branch = require_contract_attr(self, bulk_mod, "bulk_branch_nets")
        eval_val_pit = require_contract_attr(self, val_mod, "evaluate_valuation_pit")
        compute_pat_pit = require_contract_attr(self, pr_mod, "compute_pattern_rankings_pit")
        key_branch_fn = require_contract_attr(self, bc_mod, "key_branch_stocks")
        etf_rec_fn = require_contract_attr(self, etf_mod, "etf_recommendations")
        build_es_fn = require_contract_attr(self, es_mod, "build_entry_signals")
        run_reg = require_contract_attr(self, reg_mod, "run_full_strategy_regression")

        require_callable_params(self, bulk_inst, ("strict_recency",))
        require_callable_params(self, bulk_branch, ("strict_recency",))
        require_callable_params(self, key_branch_fn, ("use_nature_cache",))
        require_callable_params(self, etf_rec_fn, ("as_of",))
        require_callable_params(self, build_es_fn, ("valuation_map", "use_nature_cache"))

        with tempfile.TemporaryDirectory() as td:
            fx_a = create_market_fixture_db(
                td,
                start_date="2020-01-02",
                end_date="2025-12-31",
                inst_days=65,
                chip_days=55,
                filename="s4_a.db",
            )
            as_of_str = fx_a.as_of
            as_of_dt = date.fromisoformat(as_of_str)

            db_b = Path(td) / "s4_b.db"
            shutil.copy2(fx_a.db_path, db_b)
            conn_b = sqlite3.connect(str(db_b))
            try:
                conn_b.execute("UPDATE branch_point_nature SET nature = 'next_day'")
                conn_b.execute("UPDATE valuation_snapshot SET tier = '瘋狂', forecast_eps = 0.01")
                conn_b.commit()
            finally:
                conn_b.close()
            append_future_market_rows(db_b, extra_days=40, seed=777, extreme_reversals=True)

            before_a = snapshot_sqlite_hashes(fx_a.db_path)
            before_b = snapshot_sqlite_hashes(db_b)

            # Raw SQL ground-truth 1000x unit checks for 8358 on as_of
            conn_a = sqlite3.connect(str(fx_a.db_path))
            try:
                raw_inst_shares = conn_a.execute(
                    "SELECT COALESCE(SUM(buy - sell), 0) FROM institutional_daily "
                    "WHERE stock_id='8358' AND date=? AND name IN ('Foreign_Investor', 'Investment_Trust')",
                    (as_of_str,),
                ).fetchone()[0]
                raw_branch_lots = conn_a.execute(
                    "SELECT COALESCE(SUM(buy - sell), 0) FROM daily_chip WHERE stock_id='8358' AND date=?",
                    (as_of_str,),
                ).fetchone()[0]
            finally:
                conn_a.close()

            def _run_f1_bundle(path: Path) -> dict[str, Any]:
                eng, db = _open_session(path)
                try:
                    inst_m = bulk_inst(db, as_of_dt, (1, 5, 10), strict_recency=True)
                    br_m = bulk_branch(db, as_of_dt, (1, 5, 10), strict_recency=True)
                    val_m = eval_val_pit(db, as_of_dt)
                    pat_m = compute_pat_pit(db, as_of_dt, top_n=50)
                    kb_m = key_branch_fn(db, as_of_dt, use_nature_cache=False)
                    etf_m = etf_rec_fn(db, as_of=as_of_dt)
                    es_m = build_es_fn(
                        db,
                        stock_ids=["8358"],
                        as_of=as_of_dt,
                        valuation_map=val_m,
                        use_nature_cache=False,
                    )
                    return {
                        "inst_8358_1": float(inst_m["8358"][1]),
                        "br_8358_1": float(br_m["8358"][1]),
                        "val_8358": _strip_volatile_ts(val_m.get("8358")),
                        "pat": _strip_volatile_ts(pat_m),
                        "kb": _strip_volatile_ts(kb_m),
                        "etf": _strip_volatile_ts(etf_m),
                        "es": _strip_volatile_ts(es_m),
                    }
                finally:
                    db.close()
                    eng.dispose()

            bundle_a = _run_f1_bundle(fx_a.db_path)
            assert_sqlite_unchanged(self, before_a, fx_a.db_path, context="S4 F1 bundle read-only")
            bundle_b = _run_f1_bundle(db_b)

            # Exact 1000x unit rules
            self.assertAlmostEqual(bundle_a["inst_8358_1"], float(raw_inst_shares) / 1000.0, delta=1e-4)
            self.assertAlmostEqual(bundle_a["br_8358_1"], float(raw_branch_lots), delta=1e-4)

            # Complete F1 PIT invariance across poisoned caches + 40 extreme future days
            self.assertEqual(bundle_a, bundle_b, "S4 F1 PIT replay drifted after future append & cache poisoning")

            # F2 + F3 Short-Window Regression Replay
            short_strats = (
                "rising_storm",
                "high_risk",
                "triple_confirmation",
                "key_branch",
                "entry_signal",
                "valuation_engine",
                "etf_recommendations",
            )
            reg_a = run_reg(
                fx_a.db_path,
                as_of=as_of_str,
                start_date="2025-10-01",
                end_date=as_of_str,
                strategies=list(short_strats),
            )
            reg_b = run_reg(
                db_b,
                as_of=as_of_str,
                start_date="2025-10-01",
                end_date=as_of_str,
                strategies=list(short_strats),
            )
            assert_sqlite_unchanged(self, before_a, fx_a.db_path, context="S4 regression A")
            assert_sqlite_unchanged(self, before_b, db_b, context="S4 regression B")
            assert_regression_report_schema(self, reg_a, expected_strategies=short_strats)
            assert_regression_report_schema(self, reg_b, expected_strategies=short_strats)

            # Asymmetric coverage disclosure verified
            self.assertLessEqual(int(reg_a["coverage"]["daily_chip"]["date_count"]), 60)
            self.assertLessEqual(int(reg_a["coverage"]["institutional_daily"]["date_count"]), 70)
            self.assertGreaterEqual(int(reg_a["coverage"]["kline_technical"]["date_count"]), 1000)

            caveated = 0
            for sid in short_strats:
                sa, sb = reg_a["strategies"][sid], reg_b["strategies"][sid]
                self.assertEqual(sa["status"], sb["status"], sid)
                self.assertEqual(sa["data_window"]["signal_count"], sb["data_window"]["signal_count"], sid)
                self.assertEqual(
                    sa["horizons"]["5d"]["avg_net_return_pct"],
                    sb["horizons"]["5d"]["avg_net_return_pct"],
                    f"{sid}: 5d net return leaked future rows",
                )
                if len(sa["data_window"]["pit_caveats"]) > 0:
                    caveated += 1
                ps = sa["data_window"].get("proxy_share_pct")
                if ps is not None:
                    self.assertTrue(0.0 <= float(ps) <= 100.0)
            self.assertGreaterEqual(caveated, 1, "Short-window strategies must emit pit_caveats")

            # F5 Short-Window Calibration Depth Warning
            opt_mod = import_contract_module(self, "backend.services.strategy_optimizer")
            run_cal = require_contract_attr(self, opt_mod, "run_walk_forward_calibration")
            cal_a = run_cal(
                fx_a.db_path,
                as_of=as_of_str,
                families=["annual_high_proximity"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            assert_calibration_report_schema(self, cal_a)
            assert_sqlite_unchanged(self, before_a, fx_a.db_path, context="S4 calibration A")
            sc = cal_a["screener_calibration"]
            self.assertTrue(isinstance(sc, (dict, list)) and len(sc) > 0)
            sc_items = list(sc.values()) if isinstance(sc, dict) else list(sc)
            warned = 0
            for item in sc_items:
                if not isinstance(item, dict):
                    continue
                if item.get("sample_depth_warning"):
                    warned += 1
                eval_d = item.get("evaluated_dates") or item.get("evaluated_days") or item.get("trading_days")
                if eval_d is not None and int(eval_d) < 250:
                    self.assertTrue(bool(item.get("sample_depth_warning")))
                    self.assertNotEqual(item.get("promotion_decision"), "promote")
            self.assertGreater(warned, 0)

    # S5: Production Read-Only Research Gate & 5-Way Lockstep Dry Run (F7 + F8 — LIVE PASS ON HEAD!)
    def test_t4_s5_production_readonly_research_gate_and_lockstep_dry_run(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        oci_mod = import_contract_module(self, "scripts.ops.oci_pipeline")
        shadow_mod = import_contract_module(self, "scripts.ops.oci_shadow_acceptance")

        model_ver = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        strategies_defs = require_contract_attr(self, sl_mod, "STRATEGIES")
        export_fn = require_contract_attr(self, exp_mod, "export_static_api")
        slug_strict_fn = require_contract_attr(self, exp_mod, "api_slug_strict")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        exp_fams = tuple(sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES")))
        oci_fams = tuple(sorted(require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_FAMILY_IDS")))
        oci_ver = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_MODEL_VERSION")
        legacy_ver = require_contract_attr(self, oci_mod, "LEGACY_STRATEGY_MODEL_VERSION")
        legacy_fams = require_contract_attr(self, oci_mod, "LEGACY_STRATEGY_FAMILY_IDS")
        shadow_fams = tuple(sorted(require_contract_attr(self, shadow_mod, "EXPECTED_STRATEGY_FAMILY_IDS")))
        require_repo_file(self, "scripts/export_strategy_research.py")

        repo_db = REPO_ROOT / "chip_strategy.db"
        repo_before = snapshot_sqlite_hashes(repo_db)

        # 1) Read-Only Research Export + Frontend ESM consumption
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, leave_active_wal=False, filename="s5_gate.db")
            fx_before = snapshot_sqlite_hashes(fx.db_path)
            self.assertIsNone(fx_before["wal"])
            self.assertIsNone(fx_before["shm"])

            out_dir = Path(td) / "s5_research"
            proc = run_python_cli(
                "scripts/export_strategy_research.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir), "--min-stock-count", "0"],
            )
            self.assertEqual(proc.returncode, 0, f"export_strategy_research.py failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, fx_before, fx.db_path, context="S5 export_strategy_research")

            summary = load_strict_json(out_dir / "strategy-research-summary.json")
            full_path = out_dir / "strategy-research-full.json"
            full_payload = load_strict_json(full_path)
            self.assertEqual(summary["status"], "passed")
            self.assertIs(summary["database"]["unchanged"], True)
            self.assertEqual(summary["payload"]["model_version"], model_ver)
            self.assertEqual(full_payload["status"], "ready")

            node_check = run_node_eval(
                f"""
import fs from 'node:fs';
import {{ buildStrategyEvidence }} from './frontend/src/models/strategyEvidenceModel.js';
const payload = JSON.parse(fs.readFileSync({json.dumps(str(full_path))}, 'utf8'));
const built = buildStrategyEvidence(payload, {{ evidenceOnly: false }});
const fams = [...(built.long || []), ...(built.avoid || [])].map((r) => r.family).sort();
console.log(JSON.stringify({{ excluded: built.excludedUnknownDirectionCount, fams }}));
"""
            )
            self.assertEqual(node_check.returncode, 0, f"S5 Node evidence check failed:\n{node_check.stderr}")
            ev_res = json.loads(node_check.stdout)
            self.assertEqual(ev_res["excluded"], 0)
            self.assertEqual(tuple(ev_res["fams"]), exp_fams)

        # 2) 5-Way Lockstep & OCI legacy v7 compatibility
        sl_fams = tuple(sorted({s.family for s in strategies_defs}))
        js_src = require_repo_file(self, "frontend/src/models/strategyEvidenceModel.js").read_text(encoding="utf-8")
        js_names = tuple(sorted(extract_js_object_keys(js_src, r"const\s+FAMILY_NAMES\s*=\s*\{")))
        js_hyps = tuple(sorted(extract_js_object_keys(js_src, r"const\s+HYPOTHESES\s*=\s*\{")))
        chart_src = require_repo_file(self, "frontend/src/views/ChartAnalysis.vue").read_text(encoding="utf-8")
        chart_keys = tuple(
            sorted(extract_js_object_keys(chart_src, r"function\s+strategyFamilyLabel\s*\([^)]*\)\s*\{\s*return\s*\(\s*\{"))
        )
        self.assertEqual(model_ver, oci_ver)
        self.assertEqual(sl_fams, exp_fams)
        self.assertEqual(exp_fams, oci_fams)
        self.assertEqual(oci_fams, shadow_fams)
        self.assertEqual(sl_fams, js_names)
        self.assertEqual(sl_fams, js_hyps)
        self.assertEqual(sl_fams, chart_keys)
        self.assertEqual(legacy_ver, "warrant-brother-open-data-v7")
        self.assertEqual(len(legacy_fams), 7)

        # 3) Large-universe gate + serial stock_workers=1 + static API slug parity
        self.assertEqual(inspect.signature(export_fn).parameters["stock_workers"].default, 1)
        valid_large = build_synthetic_large_strategy_lab_payload(stock_count=200, family_ids=list(exp_fams))
        self.assertEqual(validate_fn(valid_large, 200)["strategy_lab_status"], "ready")
        bad_large = copy.deepcopy(valid_large)
        rogue = copy.deepcopy(bad_large["families"][0])
        rogue["family"] = "unapproved_s5_family"
        bad_large["families"].append(rogue)
        with self.assertRaises(RuntimeError):
            validate_fn(bad_large, 200)

        slug_proc = run_node_eval(
            f"""
import {{ staticApiSlug }} from './frontend/src/stores/apiCache.js';
const urls = {json.dumps(list(CANONICAL_STATIC_API_URLS))};
console.log(JSON.stringify(Object.fromEntries(urls.map((u) => [u, staticApiSlug(u)]))));
"""
        )
        self.assertEqual(slug_proc.returncode, 0, f"S5 slug parity check failed:\n{slug_proc.stderr}")
        js_slugs = json.loads(slug_proc.stdout)
        for u in CANONICAL_STATIC_API_URLS:
            self.assertEqual(slug_strict_fn(u), js_slugs[u], f"Slug parity failed for {u}")

        # 4) Frontend & Cloudflare scheduler unit suites
        fe_proc = run_shell_cmd(["npm", "test", "--prefix", "frontend"], timeout=120)
        self.assertEqual(fe_proc.returncode, 0, f"Frontend unit tests failed:\n{fe_proc.stdout}\n{fe_proc.stderr}")
        fe_out = fe_proc.stdout + "\n" + fe_proc.stderr
        self.assertRegex(fe_out, r"# fail 0\b")
        self.assertRegex(fe_out, r"# pass [1-9]\d*\b")

        cf_proc = run_shell_cmd(["node", "--test", "ops/cloudflare-scheduler/test/scheduler.test.js"], timeout=60)
        self.assertEqual(cf_proc.returncode, 0, f"Scheduler tests failed:\n{cf_proc.stdout}\n{cf_proc.stderr}")

        # 5) Workflow security & exact 8 scheduled workflows audit
        wf_text = require_repo_file(self, ".github/workflows/validate-strategy-research.yml").read_text(encoding="utf-8")
        wf = yaml.safe_load(wf_text)
        self.assertEqual(wf.get("permissions"), {"contents": "read", "actions": "read"})
        self.assertIn("actions/cache/restore@", wf_text)
        self.assertNotIn("actions/cache/save", wf_text)
        self.assertNotIn("wrangler", wf_text.lower())
        self.assertIsNone(re.search(r"TZ=Asia/Taipei[^\n]*\bdate\b[^\n]*-u\b", wf_text))

        actual_scheduled: set[str] = set()
        for yml in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
            parsed = yaml.safe_load(yml.read_text(encoding="utf-8"))
            ob = parsed.get("on") if "on" in parsed else parsed.get(True)
            if isinstance(ob, dict) and ob.get("schedule"):
                actual_scheduled.add(yml.name)
        self.assertEqual(actual_scheduled, EXPECTED_SCHEDULED_WORKFLOWS)

        assert_sqlite_unchanged(self, repo_before, repo_db, context="S5 repo DB")

    # S6: Empirical Deliverable Integrity & Cross-Artifact Audit (F4 + F6 + F8)
    def test_t4_s6_empirical_deliverable_integrity_and_cross_artifact_audit(self) -> None:
        json_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")
        md_path = require_repo_file(self, "docs/reports/strategy_regression_analysis.md")

        # 1) Strict JSON summary audit
        summary = load_strict_json(json_path)
        assert_all_finite(self, summary)
        self.assertIsInstance(summary, dict)

        coverage = (
            summary.get("coverage")
            or (summary.get("regression") or {}).get("coverage")
            or summary.get("dataset_coverage")
            or summary.get("dataset")
        )
        self.assertIsInstance(coverage, dict)
        kline_cov = coverage.get("kline_technical") or coverage
        rows = int(kline_cov.get("rows") or kline_cov.get("kline_rows") or 0)
        distinct_stocks = int(kline_cov.get("distinct_stocks") or kline_cov.get("stock_count") or 0)
        self.assertGreater(rows, 0)
        self.assertGreaterEqual(distinct_stocks, 100)

        ex_div = summary.get("ex_dividend_sensitivity") or (summary.get("calibration") or {}).get("ex_dividend_sensitivity")
        self.assertIsNotNone(ex_div)

        strategies = summary.get("strategies") or (summary.get("regression") or {}).get("strategies")
        self.assertIsInstance(strategies, dict)
        self.assertIn("strategy_lab:annual_high_proximity", strategies)
        self.assertIn("strategy_lab:market_view", strategies)
        non_sl = [sid for sid in strategies if not sid.startswith("strategy_lab:")]
        self.assertGreaterEqual(len(non_sl), 5)

        cal = summary.get("calibration") if isinstance(summary.get("calibration"), dict) else summary
        for sec in ("before_after", "candidate_strategies", "multiple_testing"):
            self.assertIn(sec, cal, f"Empirical summary missing calibration section '{sec}'")
        mt = cal["multiple_testing"]
        fdr_alpha = float(mt.get("fdr_alpha") or 0.10)
        for item in list(cal.get("before_after") or []) + list(cal.get("candidate_strategies") or []):
            if isinstance(item, dict) and "promotion_decision" in item:
                _assert_promotion_gates(self, item, fdr_alpha=fdr_alpha)
                for prob_k in ("fdr_q_value", "deflated_sharpe_prob"):
                    val = item.get(prob_k)
                    if val is not None:
                        self.assertTrue(0.0 <= float(val) <= 1.0)

        # 2) Cross-artifact Markdown audit
        md_text = md_path.read_text(encoding="utf-8")
        self.assertGreaterEqual(len(md_text), 2000)
        as_of_val = summary.get("as_of") or (summary.get("regression") or {}).get("as_of")
        self.assertTrue(as_of_val)
        self.assertIn(str(as_of_val)[:10], md_text)
        for key_id in ("annual_high_proximity", "market_view", "distribution_warning"):
            self.assertIn(key_id, md_text)
        matched_screeners = [sid for sid in non_sl if sid in md_text]
        self.assertGreaterEqual(len(matched_screeners), 3, f"Expected >= 3 non-SL screeners in Markdown; found {matched_screeners}")

        lower_md = md_text.lower()
        self.assertTrue(any(tok in lower_md for tok in ("ex-div", "除權息", "除息", "adjusted")))
        self.assertTrue(any(tok in lower_md for tok in ("survivorship", "存活者", "下市")))
        self.assertTrue(any(tok in lower_md for tok in ("60", "250", "短視窗", "window", "coverage")))

        # Cross-match at least one headline provenance integer (distinct_stocks or total_trials)
        headline_tokens = {str(distinct_stocks), f"{distinct_stocks:,}"}
        if mt.get("total_trials") is not None:
            t_int = int(mt["total_trials"])
            headline_tokens.update({str(t_int), f"{t_int:,}"})
        self.assertTrue(
            any(tok in md_text for tok in headline_tokens),
            f"Markdown report must cross-match headline JSON numbers {sorted(headline_tokens)}",
        )

        # 3) Synchronized handover docs audit
        doc_rels = (
            "docs/strategy-backtest.md",
            "docs/backend-maintenance.md",
            "AGENTS.md",
            "README.md",
            "docs/deployment.md",
        )
        doc_texts = {rel: require_repo_file(self, rel).read_text(encoding="utf-8") for rel in doc_rels}
        drift_patterns = (
            re.compile(r"達\s*(?<!\d)\+?5%\s*(?:浮盈|MFE)"),
            re.compile(r"(?<!\d)\+?5%\s*浮盈後的\s*7%\s*peak\s*trailing"),
            re.compile(r"bracket[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)[^\n。]*(?:trailing|移動停利)"),
            re.compile(r"(?:trailing|移動停利)[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)"),
        )
        for doc_name in ("docs/strategy-backtest.md", "docs/backend-maintenance.md"):
            for pat in drift_patterns:
                m = pat.search(doc_texts[doc_name])
                self.assertIsNone(
                    m,
                    f"{doc_name} has stale 5% trailing-stop drift matching {pat.pattern!r}: {m.group(0) if m else ''!r}",
                )
        self.assertRegex(doc_texts["docs/strategy-backtest.md"], r"(\+?8%\s*(MFE|浮盈)|MFE[^。\n]*8%)")

        combined_docs = "\n".join(doc_texts.values())
        for req_ref in (
            "run_strategy_regression.py",
            "run_strategy_calibration.py",
            "docs/reports/strategy_regression_analysis.md",
        ):
            self.assertIn(req_ref, combined_docs)

        script_re = re.compile(r"(?<![A-Za-z0-9_./-])(scripts/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*\.py)\b")
        for rel_script in sorted(set(script_re.findall(doc_texts["docs/strategy-backtest.md"]))):
            self.assertTrue((REPO_ROOT / rel_script).is_file(), f"Missing script referenced in strategy-backtest.md: {rel_script}")

        # 4) Pure numpy/pandas/stdlib AST hygiene across all 5 new research modules
        new_modules = (
            "backend/services/strategy_regression.py",
            "backend/services/strategy_optimizer.py",
            "scripts/run_strategy_regression.py",
            "scripts/run_strategy_calibration.py",
            "scripts/fetch_research_dataset.py",
        )
        for rel_mod in new_modules:
            p = require_repo_file(self, rel_mod)
            ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            self.assertEqual(find_forbidden_imports(p), [], f"{rel_mod} imports forbidden ML/stat/test packages")


if __name__ == "__main__":
    unittest.main()
