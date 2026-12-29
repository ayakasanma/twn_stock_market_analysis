"""Tier 1 E2E Feature Tests: F4 (Real Dataset & Ex-Div Audit), F5 (Walk-Forward Calibration), F6 (Candidate Discovery & Reports).

16 opaque-box functional tests (F4=5, F5=6, F6=5) verified strictly offline against
public CLI scripts, Python service contracts, synthetic market fixtures, and delivered
empirical report artifacts.
"""
from __future__ import annotations

import math
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    VALID_PROMOTION_DECISIONS,
    assert_all_finite,
    assert_calibration_report_schema,
    assert_regression_report_schema,
    assert_sqlite_unchanged,
    bh_fdr_qvalues_oracle,
    has_positive_exdiv_impact,
    import_contract_module,
    load_strict_json,
    require_contract_attr,
    require_repo_file,
    run_python_cli,
    snapshot_sqlite_hashes,
    two_sided_normal_p_value,
)
from tests_e2e.helpers.synthetic_db import (
    append_future_market_rows,
    create_market_fixture_db,
)


def _extract_metric(entry: dict[str, Any], *keys: str) -> Any:
    """Resolve a metric from top-level or nested 'metrics'/'oos_metrics'/'calibrated' dict."""
    containers: list[dict[str, Any]] = [entry]
    for sub in ("calibrated", "oos_metrics", "metrics", "oos", "summary"):
        val = entry.get(sub)
        if isinstance(val, dict):
            containers.append(val)
    for container in containers:
        for k in keys:
            if k in container and container[k] is not None:
                return container[k]
    return None


def _bh_subset_bounds_ok(
    p_vals: list[float],
    q_vals: list[float],
    total_trials: int,
    *,
    tol_raw: float = 2e-3,
    tol_mono: float = 1e-4,
    tol_bound: float = 0.05,
) -> tuple[bool, str]:
    """Verify mathematically sound BH-FDR invariants for a K-element subset of M >= K trials.

    Because hidden trials can place any subset item at full-grid rank r_full in
    [r_sub, r_sub + (M - K)], exact full-grid BH q-values MUST satisfy:
      1) raw bounds: p_i - tol_raw <= q_i <= min(1.0, M * p_i)
      2) monotonicity: p_i <= p_j => q_i <= q_j
      3) exact subset upper bound: q_i <= bh_fdr_qvalues_oracle(p_sorted, total_trials=M)[i]
      4) exact subset lower bound: q_i >= backward_cummin(p_sorted[j] * M / (j + 1 + M - K))[i]
      5) exact oracle match when M == K (all trials reported).
    """
    k = len(p_vals)
    if isinstance(total_trials, bool):
        return False, f"total_trials must be an integer, not bool ({total_trials!r})"
    big_m = int(total_trials)
    if big_m < k:
        return False, f"total_trials ({total_trials}) < observed subset size ({k})"
    if k == 0:
        return True, ""
    ordered = sorted(zip(p_vals, q_vals), key=lambda pair: (pair[0], pair[1]))
    p_sorted = [pair[0] for pair in ordered]
    q_sorted = [pair[1] for pair in ordered]

    for i, (p_i, q_i) in enumerate(ordered):
        if q_i + tol_raw < p_i:
            return False, f"idx={i}: q ({q_i}) < raw p ({p_i})"
        if q_i > min(1.0, big_m * p_i) + tol_bound:
            return False, f"idx={i}: q ({q_i}) > min(1, M*p) ({min(1.0, big_m * p_i)})"

    for i in range(k - 1):
        if p_sorted[i] <= p_sorted[i + 1] and q_sorted[i] > q_sorted[i + 1] + tol_mono:
            return (
                False,
                f"non-monotone at i={i}: p={p_sorted[i]}->{p_sorted[i+1]}, q={q_sorted[i]}->{q_sorted[i+1]}",
            )

    q_upper = bh_fdr_qvalues_oracle(p_sorted, total_trials=big_m)
    for i, (q_obs, q_hi) in enumerate(zip(q_sorted, q_upper)):
        if q_obs > min(q_hi, 1.0) + tol_bound:
            return False, f"idx={i}: q ({q_obs}) exceeds subset upper bound ({min(q_hi, 1.0)})"

    q_lower = [0.0] * k
    running = 1.0
    for idx in range(k - 1, -1, -1):
        r_max = (idx + 1) + (big_m - k)
        cand = min(1.0, max(0.0, p_sorted[idx] * big_m / r_max))
        running = min(running, cand)
        q_lower[idx] = running
    for i, (q_obs, q_lo) in enumerate(zip(q_sorted, q_lower)):
        if q_obs + tol_bound < q_lo:
            return False, f"idx={i}: q ({q_obs}) below subset lower bound ({q_lo})"

    if big_m == k:
        for i, (q_obs, q_exact) in enumerate(zip(q_sorted, q_upper)):
            if abs(q_obs - q_exact) > tol_bound:
                return False, f"idx={i}: M==K exact mismatch q={q_obs} vs oracle={q_exact}"

    return True, ""


class TestF4DatasetAndExDividendAudit(unittest.TestCase):
    """F4: Real historical Taiwan dataset acquisition safety & ex-dividend sensitivity audit."""

    def test_f4_01_fetch_script_cli_help_and_required_flags(self) -> None:
        require_repo_file(self, "scripts/fetch_research_dataset.py")
        proc = run_python_cli("scripts/fetch_research_dataset.py", ["--help"], timeout=60)
        self.assertEqual(
            proc.returncode,
            0,
            f"fetch_research_dataset.py --help failed (rc={proc.returncode}):\n{proc.stderr}",
        )
        help_text = proc.stdout + "\n" + proc.stderr
        for flag in ("--output-db", "--max-stocks", "--years", "--inst-days", "--resume", "--allow-repo-db"):
            self.assertIn(
                flag,
                help_text,
                f"fetch_research_dataset.py --help missing contract flag '{flag}'",
            )

    def test_f4_02_fetch_script_refuses_repo_db_by_default(self) -> None:
        require_repo_file(self, "scripts/fetch_research_dataset.py")
        repo_db = REPO_ROOT / "chip_strategy.db"
        before = snapshot_sqlite_hashes(repo_db)

        proc = run_python_cli(
            "scripts/fetch_research_dataset.py",
            ["--output-db", "chip_strategy.db", "--max-stocks", "1"],
            timeout=60,
        )
        self.assertNotEqual(
            proc.returncode,
            0,
            "fetch_research_dataset.py MUST exit nonzero when targeting repo chip_strategy.db without --allow-repo-db",
        )
        combined = (proc.stdout + "\n" + proc.stderr).lower()
        self.assertTrue(
            "allow-repo-db" in combined or "chip_strategy.db" in combined or "refus" in combined,
            f"Expected explicit safety refusal message mentioning --allow-repo-db; got:\n{combined}",
        )
        assert_sqlite_unchanged(self, before, repo_db, context="fetch_research_dataset repo-db guard")

    def test_f4_03_adjusted_research_table_contract_and_regression_flag(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True)
            before = snapshot_sqlite_hashes(fx.db_path)

            py_report = run_fn(fx.db_path, include_adjusted=True)
            assert_regression_report_schema(self, py_report)
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_full_strategy_regression(include_adjusted=True)")

            out_dir = Path(td) / "out_adj"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir), "--include-adjusted"],
            )
            self.assertEqual(proc.returncode, 0, f"CLI --include-adjusted failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_strategy_regression.py --include-adjusted")

            cli_report = load_strict_json(out_dir / "regression_report.json")
            assert_regression_report_schema(self, cli_report)
            has_adj_section = any(
                k in cli_report and cli_report[k] is not None
                for k in ("ex_dividend_sensitivity", "adjusted_comparison", "adjusted_audit")
            )
            self.assertTrue(
                has_adj_section,
                "Report run with --include-adjusted must expose non-null adjusted/ex-dividend comparison data",
            )

    def test_f4_04_ex_dividend_sensitivity_quantifies_2603_style_gap(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, include_adjusted=True)
            self.assertIn("2603", fx.special_dates["ex_div_dates"])
            before = snapshot_sqlite_hashes(fx.db_path)

            report = cal_fn(
                fx.db_path,
                include_adjusted=True,
                include_screeners=False,
                include_candidates=False,
            )
            assert_sqlite_unchanged(self, before, fx.db_path, context="calibration include_adjusted=True")
            assert_calibration_report_schema(self, report)

            ex_div = report["ex_dividend_sensitivity"]
            self.assertIsInstance(
                ex_div,
                dict,
                "ex_dividend_sensitivity must be a populated dict when kline_adjusted_research is present",
            )
            self.assertGreater(len(ex_div), 0)
            assert_all_finite(self, ex_div, path="$.ex_dividend_sensitivity")

            # Verify raw vs adjusted delta (or stop-out distortion) is quantified on dividend cohort
            self.assertTrue(
                has_positive_exdiv_impact(ex_div),
                f"ex_dividend_sensitivity must report positive dividend uplift or stop-out impact on 2603/2609 cohort; "
                f"got {ex_div!r}",
            )

    def test_f4_05_real_dataset_provenance_recorded_in_summary_report(self) -> None:
        summary_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")
        summary = load_strict_json(summary_path)
        assert_all_finite(self, summary)
        self.assertIsInstance(summary, dict)

        # Locate coverage/dataset provenance block
        coverage = (
            summary.get("coverage")
            or (summary.get("regression") or {}).get("coverage")
            or summary.get("dataset_coverage")
            or summary.get("dataset")
        )
        self.assertIsInstance(
            coverage,
            dict,
            "docs/reports/strategy_regression_summary.json must include dataset coverage/provenance metadata",
        )
        kline_cov = coverage.get("kline_technical") or coverage
        rows = int(kline_cov.get("rows") or kline_cov.get("kline_rows") or 0)
        distinct_stocks = int(kline_cov.get("distinct_stocks") or kline_cov.get("stock_count") or 0)
        self.assertGreater(rows, 0, "Empirical report kline_technical rows must be > 0")
        self.assertGreaterEqual(
            distinct_stocks,
            100,
            f"Empirical report must reflect a broad real Taiwan universe (>= 100 stocks); got {distinct_stocks}",
        )

        # Must also record ex-dividend sensitivity summary
        ex_div = (
            summary.get("ex_dividend_sensitivity")
            or (summary.get("calibration") or {}).get("ex_dividend_sensitivity")
        )
        self.assertIsNotNone(
            ex_div,
            "Empirical summary JSON must include non-null ex_dividend_sensitivity audit",
        )


class TestF5WalkForwardCalibration(unittest.TestCase):
    """F5: Nested expanding-window walk-forward calibration & anti-overfitting engine."""

    def test_f5_01_calibration_python_api_and_schema_contract(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)

            report = cal_fn(fx.db_path)
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_walk_forward_calibration")
            assert_calibration_report_schema(self, report)
            self.assertEqual(report["database_sha256_before"], before["db"])
            self.assertGreater(len(report["before_after"]), 0)

    def test_f5_02_calibration_cli_writes_json_and_md_readonly(self) -> None:
        require_repo_file(self, "scripts/run_strategy_calibration.py")
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, leave_active_wal=False)
            before = snapshot_sqlite_hashes(fx.db_path)
            out_dir = Path(td) / "out_cal"

            proc = run_python_cli(
                "scripts/run_strategy_calibration.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir)],
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"run_strategy_calibration.py failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_strategy_calibration.py CLI")

            json_path = out_dir / "calibration_report.json"
            md_path = out_dir / "calibration_report.md"
            self.assertTrue(json_path.is_file(), "CLI did not create calibration_report.json")
            self.assertTrue(md_path.is_file(), "CLI did not create calibration_report.md")

            report = load_strict_json(json_path)
            assert_calibration_report_schema(self, report)
            self.assertGreater(len(md_path.read_text(encoding="utf-8").strip()), 300)

    def test_f5_03_before_after_preserves_base_and_valid_promotion_enum(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = cal_fn(fx.db_path, include_screeners=False)
            assert_calibration_report_schema(self, report)

            before_after = report["before_after"]
            self.assertGreater(len(before_after), 0)

            big_m = int(report["multiple_testing"]["total_trials"])
            self.assertGreaterEqual(
                big_m,
                len(before_after),
                f"multiple_testing.total_trials ({big_m}) must be >= len(before_after) ({len(before_after)})",
            )
            observed_q: list[float] = []
            observed_p2: list[float] = []
            observed_p1: list[float] = []
            for row in before_after:
                self.assertIn(row["promotion_decision"], VALID_PROMOTION_DECISIONS)
                self.assertIsInstance(row["baseline"], dict)
                self.assertGreater(
                    len(row["baseline"]),
                    0,
                    f"{row['strategy_id']}: before_after row must report a populated baseline dict",
                )
                self.assertIsInstance(row["calibrated"], dict)
                self.assertGreater(
                    len(row["calibrated"]),
                    0,
                    f"{row['strategy_id']}: before_after row must report a populated calibrated dict",
                )
                self.assertIsInstance(row["calibrated_params"], dict)
                self.assertIsInstance(row["delta"], dict)
                q_val = row["fdr_q_value"]
                if q_val is not None:
                    qf = float(q_val)
                    self.assertTrue(0.0 <= qf <= 1.0, f"fdr_q_value out of [0,1]: {qf}")
                    t_val = _extract_metric(row["calibrated"], "daily_t_stat", "t_stat")
                    if t_val is not None and math.isfinite(float(t_val)):
                        tf = float(t_val)
                        p_2sided = two_sided_normal_p_value(tf)
                        p_1sided = 0.5 * p_2sided if tf > 0.0 else 1.0 - 0.5 * p_2sided
                        # Compatible with both 1-sided and 2-sided p-value conventions (2e-3 covers 3dp t_stat + 4dp q rounding)
                        self.assertGreaterEqual(
                            qf + 2e-3,
                            min(p_1sided, p_2sided),
                            f"{row['strategy_id']}: BH-FDR q-value ({qf}) cannot be below raw p-value "
                            f"(p_1sided={p_1sided}, p_2sided={p_2sided})",
                        )
                        self.assertLessEqual(
                            qf,
                            min(1.0, max(1, big_m) * max(p_1sided, p_2sided)) + 0.05,
                            f"{row['strategy_id']}: BH-FDR q-value ({qf}) exceeds M * p upper bound",
                        )
                        observed_p2.append(p_2sided)
                        observed_p1.append(p_1sided)
                        observed_q.append(qf)
                dsr = row["deflated_sharpe_prob"]
                if dsr is not None:
                    self.assertTrue(0.0 <= float(dsr) <= 1.0, f"deflated_sharpe_prob out of [0,1]: {dsr}")

            # Verify mathematically sound subset BH-FDR invariants (monotonicity, exact upper/lower bounds,
            # and exact oracle agreement when total_trials == len(observed_q)) under 2-sided or 1-sided p-values.
            if observed_q:
                self.assertGreaterEqual(
                    big_m,
                    len(observed_q),
                    f"multiple_testing.total_trials ({big_m}) must be >= len(observed_q) ({len(observed_q)})",
                )
                ok2, reason2 = _bh_subset_bounds_ok(observed_p2, observed_q, big_m)
                ok1, reason1 = _bh_subset_bounds_ok(observed_p1, observed_q, big_m)
                self.assertTrue(
                    ok2 or ok1,
                    f"Reported BH-FDR q-values violate subset BH invariants under both 2-sided ({reason2}) "
                    f"and 1-sided ({reason1}) p-values (M={big_m}, K={len(observed_q)})",
                )

    def test_f5_04_nested_walk_forward_anti_leakage_invariance(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx_trunc = create_market_fixture_db(
                td,
                start_date="2020-01-02",
                end_date="2024-12-31",
                filename="cal_trunc.db",
            )
            as_of_pin = fx_trunc.as_of
            db_future = Path(td) / "cal_future.db"
            shutil.copy2(fx_trunc.db_path, db_future)
            append_future_market_rows(db_future, extra_days=120, seed=777, extreme_reversals=True)

            rep_a = cal_fn(
                fx_trunc.db_path,
                as_of=as_of_pin,
                families=["annual_high_proximity", "breakout"],
                include_screeners=False,
                include_candidates=False,
            )
            rep_b = cal_fn(
                db_future,
                as_of=as_of_pin,
                families=["annual_high_proximity", "breakout"],
                include_screeners=False,
                include_candidates=False,
            )

            self.assertEqual(
                rep_a["before_after"],
                rep_b["before_after"],
                f"Walk-forward calibration leaked future 2025+ rows beyond as_of={as_of_pin}",
            )

    def test_f5_05_market_view_calibration_includes_industry_rs_and_metrics(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = cal_fn(
                fx.db_path,
                include_market_view=True,
                include_screeners=False,
                include_candidates=False,
            )
            mv = report["market_view_calibration"]
            self.assertIsInstance(mv, dict, "market_view_calibration must be a dict")
            assert_all_finite(self, mv, path="$.market_view_calibration")

            # Must compare baseline vs calibrated factor weights including trend, industry_relative_strength, signed_volume
            weights_block = (
                mv.get("calibrated_weights")
                or (mv.get("calibrated") or {}).get("weights")
                or mv.get("weights")
            )
            self.assertIsInstance(
                weights_block,
                dict,
                f"market_view_calibration must expose calibrated factor weights; got keys={sorted(mv.keys())}",
            )
            for factor in ("trend", "industry_relative_strength", "signed_volume"):
                self.assertIn(factor, weights_block, f"calibrated weights missing '{factor}'")
                self.assertGreaterEqual(float(weights_block[factor]), 0.0)
            self.assertGreater(sum(float(v) for v in weights_block.values()), 0.0)

            rank_ic = _extract_metric(mv, "spearman_rank_ic", "rank_ic", "oos_rank_ic")
            self.assertIsNotNone(rank_ic, "market_view_calibration must report OOS spearman_rank_ic")
            self.assertTrue(-1.0 <= float(rank_ic) <= 1.0)
            ic_ir = _extract_metric(mv, "ic_ir", "oos_ic_ir")
            self.assertIsNotNone(ic_ir, "market_view_calibration must report OOS ic_ir")
            self.assertTrue(math.isfinite(float(ic_ir)))

    def test_f5_06_screener_calibration_emits_sample_depth_warning(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            # Realistic short chip (55d) & institutional (65d) windows (< 250 trading days)
            fx = create_market_fixture_db(td, inst_days=65, chip_days=55)
            report = cal_fn(
                fx.db_path,
                include_screeners=True,
                include_candidates=False,
            )
            sc = report["screener_calibration"]
            self.assertTrue(
                isinstance(sc, (dict, list)) and len(sc) > 0,
                "screener_calibration must be non-empty when include_screeners=True",
            )
            entries = list(sc.values()) if isinstance(sc, dict) else list(sc)
            warned_count = 0
            for item in entries:
                if not isinstance(item, dict):
                    continue
                eval_days = item.get("evaluated_dates") or item.get("evaluated_days") or item.get("trading_days")
                warning = item.get("sample_depth_warning")
                if warning:
                    warned_count += 1
                if eval_days is not None and int(eval_days) < 250:
                    self.assertTrue(
                        bool(warning),
                        f"Screener with {eval_days} < 250 trading days MUST emit truthy sample_depth_warning: {item}",
                    )
                    self.assertNotEqual(
                        item.get("promotion_decision"),
                        "promote",
                        f"Short-window (<250d) screener must NOT be promoted as multi-year proven: {item}",
                    )
            self.assertGreater(
                warned_count,
                0,
                "Expected at least one short-window chip/inst screener to emit sample_depth_warning",
            )


class TestF6CandidateDiscoveryAndReports(unittest.TestCase):
    """F6: Economically grounded candidate strategy discovery & empirical research reports."""

    def test_f6_01_candidate_strategies_evaluated_with_full_oos_gates(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = cal_fn(fx.db_path, include_candidates=True, include_screeners=False)
            cands = report["candidate_strategies"]
            self.assertIsInstance(cands, list)
            self.assertGreater(len(cands), 0, "candidate_strategies must evaluate at least one predeclared candidate")

            for cand in cands:
                self.assertIn(cand["promotion_decision"], VALID_PROMOTION_DECISIONS)
                self.assertTrue(
                    bool(cand.get("candidate_id") or cand.get("strategy_id") or cand.get("id")),
                    f"Candidate missing identifier: {cand}",
                )
                for req_metric in (
                    ("avg_net_return_pct", "avg_return_pct"),
                    ("excess_return_pct", "benchmark_alpha_pct", "alpha_pct"),
                    ("stress_avg_net_return_pct", "stress_pass", "cost_stress_pass"),
                    ("fdr_q_value",),
                    ("deflated_sharpe_prob",),
                    ("plateau_stability",),
                    ("positive_years",),
                    ("years_tested",),
                ):
                    self.assertTrue(
                        any(
                            k in cand
                            or (isinstance(cand.get("oos_metrics"), dict) and k in cand["oos_metrics"])
                            or (isinstance(cand.get("metrics"), dict) and k in cand["metrics"])
                            for k in req_metric
                        ),
                        f"Candidate missing required OOS gate field from {req_metric}; keys={sorted(cand.keys())}",
                    )

    def test_f6_02_promotion_gate_consistency_on_candidates(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_optimizer")
        cal_fn = require_contract_attr(self, mod, "run_walk_forward_calibration")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = cal_fn(fx.db_path, include_candidates=True)
            all_items = list(report["before_after"]) + list(report["candidate_strategies"])
            self.assertGreater(len(all_items), 0)

            avoid_strategy_ids = {
                "strategy_lab:distribution_warning",
                "distribution_warning",
                "high_risk",
                "next_day_pressure",
            }
            for item in all_items:
                self.assertIn(item["promotion_decision"], VALID_PROMOTION_DECISIONS)
                if item["promotion_decision"] != "promote":
                    continue
                n = int(_extract_metric(item, "sample_count") or 0)
                net_raw = _extract_metric(item, "avg_net_return_pct", "avg_return_pct")
                self.assertIsNotNone(net_raw, f"Promoted strategy missing net return metric: {item}")
                net = float(net_raw)
                pf = _extract_metric(item, "profit_factor")
                wr = float(_extract_metric(item, "win_rate_pct") or 0.0)
                excess_raw = _extract_metric(item, "excess_return_pct", "benchmark_alpha_pct", "alpha_pct")
                self.assertIsNotNone(excess_raw, f"Promoted strategy missing excess/alpha metric: {item}")
                excess = float(excess_raw)
                stress_pass = _extract_metric(item, "stress_pass", "cost_stress_pass")
                pos_y = int(_extract_metric(item, "positive_years") or 0)
                tot_y = int(_extract_metric(item, "years_tested") or 0)

                sid = str(item.get("strategy_id") or item.get("candidate_id") or item.get("id") or "")
                direction = str(
                    item.get("direction")
                    or (item.get("calibrated") if isinstance(item.get("calibrated"), dict) else {}).get("direction")
                    or (item.get("oos_metrics") if isinstance(item.get("oos_metrics"), dict) else {}).get("direction")
                    or (item.get("metrics") if isinstance(item.get("metrics"), dict) else {}).get("direction")
                    or ""
                ).lower()
                is_avoid = direction == "avoid" or sid in avoid_strategy_ids

                self.assertGreaterEqual(n, 30, f"Promoted strategy has n={n} < 30: {item}")
                self.assertGreater(net, 0.0, f"Promoted strategy has non-positive net return: {item}")
                self.assertTrue(
                    (pf is not None and float(pf) > 1.0) or (pf is None and wr >= 100.0),
                    f"Promoted strategy failed PF > 1.0 gate (pf={pf}, wr={wr}): {item}",
                )
                self.assertGreater(excess, 0.0, f"Promoted strategy failed benchmark alpha > 0: {item}")
                if is_avoid:
                    self.assertIn(
                        stress_pass,
                        (None, True),
                        f"Promoted avoidance strategy must have stress_pass None or True: {item}",
                    )
                else:
                    self.assertIs(stress_pass, True, f"Promoted strategy failed +0.20% cost stress gate: {item}")
                if tot_y >= 2:
                    self.assertGreaterEqual(
                        pos_y / tot_y,
                        0.5,
                        f"Promoted strategy failed multi-year consistency ({pos_y}/{tot_y}): {item}",
                    )

    def test_f6_03_empirical_summary_json_artifact_exists_and_valid(self) -> None:
        summary_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")
        summary = load_strict_json(summary_path)
        assert_all_finite(self, summary)
        self.assertIsInstance(summary, dict)

        strategies = summary.get("strategies") or (summary.get("regression") or {}).get("strategies")
        self.assertIsInstance(strategies, dict, "Empirical summary JSON must contain strategies results")
        self.assertIn("strategy_lab:annual_high_proximity", strategies)
        self.assertIn("strategy_lab:market_view", strategies)
        # Must cover non-Strategy-Lab screeners as well
        non_sl = [sid for sid in strategies if not sid.startswith("strategy_lab:")]
        self.assertGreaterEqual(
            len(non_sl),
            5,
            f"Empirical summary JSON must cover non-Strategy-Lab screeners; found {non_sl}",
        )

        cal = summary.get("calibration") if isinstance(summary.get("calibration"), dict) else summary
        for req in ("before_after", "candidate_strategies", "multiple_testing", "ex_dividend_sensitivity"):
            self.assertIn(req, cal, f"Empirical summary JSON missing calibration section '{req}'")

    def test_f6_04_empirical_markdown_report_exists_and_cross_matches_json(self) -> None:
        md_path = require_repo_file(self, "docs/reports/strategy_regression_analysis.md")
        json_path = require_repo_file(self, "docs/reports/strategy_regression_summary.json")

        md_text = md_path.read_text(encoding="utf-8")
        summary = load_strict_json(json_path)

        self.assertGreaterEqual(
            len(md_text),
            2000,
            f"Empirical analysis Markdown report is too short ({len(md_text)} chars < 2000)",
        )
        # Must cover core methodology/horizon stratification, before/after calibration, candidates, and caveats
        lower_md = md_text.lower()
        for expected_concept in ("annual_high_proximity", "market_view"):
            self.assertIn(
                expected_concept,
                md_text,
                f"Empirical Markdown report missing key strategy identifier '{expected_concept}'",
            )
        self.assertTrue(
            any(tok in lower_md for tok in ("ex-div", "除權息", "除息", "adjusted")),
            "Empirical Markdown report must disclose ex-dividend / adjusted sensitivity",
        )
        self.assertTrue(
            any(tok in lower_md for tok in ("survivorship", "存活者", "下市")),
            "Empirical Markdown report must disclose survivorship bias caveat",
        )

        # Cross-match as_of date from JSON inside Markdown report
        as_of_val = summary.get("as_of") or (summary.get("regression") or {}).get("as_of")
        self.assertTrue(as_of_val, "Summary JSON missing as_of date")
        self.assertIn(
            str(as_of_val)[:10],
            md_text,
            f"Markdown report does not match summary JSON as_of date '{str(as_of_val)[:10]}'",
        )

    def test_f6_05_skip_candidates_and_skip_screeners_cli_flags(self) -> None:
        require_repo_file(self, "scripts/run_strategy_calibration.py")
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            before = snapshot_sqlite_hashes(fx.db_path)
            out_dir = Path(td) / "out_scoped"

            proc = run_python_cli(
                "scripts/run_strategy_calibration.py",
                [
                    "--database", str(fx.db_path),
                    "--output-dir", str(out_dir),
                    "--families", "annual_high_proximity",
                    "--skip-screeners",
                    "--skip-candidates",
                ],
            )
            self.assertEqual(proc.returncode, 0, f"Scoped calibration CLI failed:\n{proc.stderr}")
            assert_sqlite_unchanged(self, before, fx.db_path, context="scoped calibration CLI")

            report = load_strict_json(out_dir / "calibration_report.json")
            assert_calibration_report_schema(self, report)
            self.assertGreater(len(report["before_after"]), 0)
            for row in report["before_after"]:
                self.assertIn(
                    "annual_high_proximity",
                    str(row["strategy_id"]),
                    f"Unexpected non-scoped family in before_after: {row['strategy_id']}",
                )
            self.assertEqual(len(report["candidate_strategies"]), 0, "--skip-candidates must skip candidate discovery")
            sc = report["screener_calibration"]
            self.assertTrue(
                sc in (None, {}, []) or (isinstance(sc, dict) and sc.get("skipped") is True),
                f"--skip-screeners must leave screener_calibration empty/skipped; got {sc!r}",
            )


if __name__ == "__main__":
    unittest.main()
