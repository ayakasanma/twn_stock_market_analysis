"""Tier 5 Iteration 2 Adversarial E2E Tests: Optimizer Gates, OCI Validation, Frontend & Scheduler.

Covers C2-I2-G1 through C2-I2-G6 exclusively via public interfaces.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import tempfile
import unittest
import warnings

import numpy as np
import pandas as pd

from backend.services.strategy_lab import build_kline_features
from backend.services.strategy_optimizer import (
    benjamini_hochberg_qvalues,
    bonferroni_t_threshold,
    build_kline_context,
    compute_plateau_stability,
    deflated_sharpe_probability,
    evaluate_promotion_gate,
    regularized_incomplete_beta,
    simulate_grid_trades,
)
from scripts.export_static_api import validate_strategy_lab_payload
from scripts.fetch_research_dataset import sanitize_adjusted_row
from scripts.ops import oci_pipeline, oci_shadow_acceptance
from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    assert_all_finite,
    run_node_eval,
)
from tests_e2e.helpers.synthetic_db import build_synthetic_large_strategy_lab_payload


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _good_oos_metrics(**overrides) -> dict:
    base = {
        "status": "ready",
        "sample_count": 80,
        "years_tested": 3,
        "positive_years": 3,
        "exit_day_count": 40,
        "avg_net_return_pct": 1.8,
        "avg_return_pct": 1.8,
        "profit_factor": 1.65,
        "win_rate_pct": 62.0,
        "stress_pass": True,
        "excess_return_pct": 0.9,
        "daily_t_stat": 3.5,
    }
    base.update(overrides)
    return base


def _build_valid_oci_site_dir(root: Path, session: str = "2026-04-15") -> tuple[Path, dict]:
    """Create a minimal contract-valid static site directory for OCI validation tests."""
    site = root / "site"
    static_dir = site / "static-api"
    static_dir.mkdir(parents=True, exist_ok=True)

    def _write_asset(filename: str, payload: dict) -> None:
        (static_dir / filename).write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")

    # Build 1800 synthetic 4-digit stocks (including 8358)
    sids = ["8358"] + [f"{1000 + i}" for i in range(1799)]
    urls = []
    for idx, sid in enumerate(sids):
        for tf, lim in (("D", "360"), ("W", "200"), ("M", "120")):
            fn = f"k_{sid}_{tf}.json"
            url = f"/api/stocks/{sid}/kline?limit={lim}&tf={tf}"
            urls.append({"url": url, "file": fn, "source": "computed"})
            _write_asset(
                fn,
                {
                    "stock_id": sid,
                    "count": 1,
                    "bars": [{"date": session, "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 1000}],
                },
            )
        afn = f"a_{sid}.json"
        urls.append({"url": f"/api/stocks/{sid}/analysis", "file": afn, "source": "computed"})
        _write_asset(afn, {"stock_id": sid, "as_of": session})

    # Market-wide assets
    expected_fams = list(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS)
    sl_payload = {
        "model_version": oci_pipeline.EXPECTED_STRATEGY_MODEL_VERSION,
        "status": "ready",
        "families": [{"family": f} for f in expected_fams],
    }
    market_assets = {
        "/api/health": ("health.json", {"ok": True}),
        "/api/dashboard": ("dashboard.json", {"ok": True}),
        "/api/market/supply-chain-map": ("supply.json", {"ok": True}),
        "/api/market/stock-index": ("index.json", {"ok": True}),
        "/api/market/strategy-lab": ("strategy_lab.json", sl_payload),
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
    for url, (fn, payload) in market_assets.items():
        urls.append({"url": url, "file": fn, "source": "computed"})
        _write_asset(fn, payload)

    manifest = {
        "count": len(urls),
        "exported_stock_count": len(sids),
        "market_stock_count": len(sids),
        "exported_global_stock_count": 0,
        "expected_taiwan_stock_asset_count": len(sids) * 4,
        "expected_global_stock_asset_count": 0,
        "required_stock_asset_count": 4,
        "analysis_fallback_count": 0,
        "analysis_fallback_allowed": 5,
        "kline_affected_stock_count": 0,
        "kline_affected_stock_allowed": 5,
        "global_cache_missing_stock_count": 0,
        "global_cache_missing_stock_allowed": 0,
        "global_kline_affected_stock_count": 0,
        "global_kline_affected_stock_allowed": 0,
        "strategy_lab_family_count": len(expected_fams),
        "strategy_lab_family_ids": expected_fams,
        "strategy_lab_ready_variants": 12,
        "strategy_lab_actionable_long_family_count": 3,
        "production_freshness": {"ok": True, "target_date": session},
        "urls": urls,
    }
    (static_dir / "_manifest.json").write_text(json.dumps(manifest, allow_nan=False), encoding="utf-8")
    return site, manifest


class TestTier5Iter2GatesOpsFrontend(unittest.TestCase):
    def test_t5_c2_i2_g1_simulate_grid_trades_rejects_sub_5e9_entry_open_zero_warnings(self) -> None:
        """C2-I2-G1: simulate_grid_trades must reject sub-5e-9 entry_open cleanly without Inf/NaN or RuntimeWarning."""
        days = _trading_days(date(2024, 1, 2), 90)
        rows = [
            {
                "stock_id": "2330",
                "date": d.isoformat(),
                "open": 1e-10,
                "high": 1.05e-10,
                "low": 0.95e-10,
                "close": 1e-10,
                "volume": 2000.0,
            }
            for d in days
        ]
        features, _ = build_kline_features(pd.DataFrame(rows))
        ctx = build_kline_context(features)
        sig_mask = np.zeros(ctx.n_rows, dtype=bool)
        sig_mask[50] = True

        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            b_long = simulate_grid_trades(
                ctx,
                sig_mask,
                config_id="test_long",
                coord=(0,),
                direction="long",
                primary_horizon=5,
                exit_policy="bracket_trailing",
                stop_pct=8.0,
                target_pct=15.0,
                cooldown_days=0,
            )
            b_avoid = simulate_grid_trades(
                ctx,
                sig_mask,
                config_id="test_avoid",
                coord=(0,),
                direction="avoid",
                primary_horizon=5,
                exit_policy="avoidance_horizon",
                stop_pct=0.0,
                target_pct=0.0,
                cooldown_days=0,
            )

        self.assertEqual(len(w_rec), 0, f"Unexpected RuntimeWarnings: {[str(w.message) for w in w_rec]}")
        self.assertEqual(b_long.net_returns.size, 0)
        self.assertEqual(b_long.skipped_counts["invalid_entry"], 1)
        self.assertEqual(b_avoid.net_returns.size, 0)
        self.assertEqual(b_avoid.skipped_counts["invalid_entry"], 1)

    def test_t5_c2_i2_g2_np_bool_and_bounds_fail_closed_across_optimizer_export_fetch(self) -> None:
        """C2-I2-G2: numpy.bool_, out-of-range probabilities, positive_years>years_tested, and missing Bonferroni threshold fail closed."""
        good_plateau = {"is_stable_plateau": True, "neighbor_pass_ratio": 1.0}
        base_ok = _good_oos_metrics(avg_net_return_pct=0.4, avg_return_pct=0.4)

        hostile_gate_cases = [
            ("np_bool_sample", _good_oos_metrics(sample_count=np.bool_(True)), {}, "diagnostic_only", "oos_sample_insufficient"),
            ("np_bool_years", _good_oos_metrics(years_tested=np.bool_(True)), {}, "diagnostic_only", "oos_years_insufficient"),
            ("np_bool_exit_days", _good_oos_metrics(exit_day_count=np.bool_(True)), {}, "diagnostic_only", "oos_exit_days_insufficient"),
            ("np_bool_eval_days", _good_oos_metrics(), {"require_250_days": True, "evaluated_trading_days": np.bool_(True)}, "diagnostic_only", "sample_depth_below_250_trading_days"),
            ("np_bool_avg_net", _good_oos_metrics(avg_net_return_pct=np.bool_(True), avg_return_pct=np.bool_(True)), {}, "retain_baseline", "oos_net_expectancy_not_positive"),
            ("np_bool_pf", _good_oos_metrics(profit_factor=np.bool_(True)), {}, "retain_baseline", "oos_profit_factor_not_above_one"),
            ("np_bool_excess", _good_oos_metrics(excess_return_pct=np.bool_(True)), {}, "retain_baseline", "benchmark_alpha_not_positive"),
            ("np_bool_pos_years", _good_oos_metrics(positive_years=np.bool_(True)), {}, "retain_baseline", "multi_year_consistency_failed"),
            ("np_bool_fdr", _good_oos_metrics(), {"fdr_q_value": np.bool_(False)}, "retain_baseline", "fdr_q_value_above_alpha"),
            ("np_bool_dsr", _good_oos_metrics(), {"deflated_sharpe_prob": np.bool_(True)}, "retain_baseline", "deflated_sharpe_below_threshold"),
            ("np_bool_tstat", _good_oos_metrics(daily_t_stat=np.bool_(True)), {"require_bonferroni_t": True, "bonferroni_t_threshold_val": 0.5}, "retain_baseline", "daily_t_stat_below_bonferroni_threshold"),
            ("req_bonf_none", _good_oos_metrics(), {"require_bonferroni_t": True, "bonferroni_t_threshold_val": None}, "retain_baseline", "daily_t_stat_below_bonferroni_threshold"),
            ("fdr_negative", _good_oos_metrics(), {"fdr_q_value": -0.5}, "retain_baseline", "fdr_q_value_above_alpha"),
            ("dsr_above_1", _good_oos_metrics(), {"deflated_sharpe_prob": 1.5}, "retain_baseline", "deflated_sharpe_below_threshold"),
            ("pos_gt_tested", _good_oos_metrics(years_tested=2, positive_years=5), {}, "retain_baseline", "multi_year_consistency_failed"),
        ]
        for label, oos_m, kw_over, exp_dec, exp_reason in hostile_gate_cases:
            with self.subTest(case=label):
                kw = {
                    "baseline_metrics": base_ok,
                    "fdr_q_value": 0.01,
                    "deflated_sharpe_prob": 0.90,
                    "plateau_stability": good_plateau,
                    **kw_over,
                }
                dec, reasons = evaluate_promotion_gate(oos_m, **kw)
                self.assertEqual(dec, exp_dec, f"{label}: got {(dec, reasons)}")
                self.assertIn(exp_reason, reasons, f"{label}: missing {exp_reason} in {reasons}")

        # Stat helper hardening
        with self.assertRaises(ValueError):
            bonferroni_t_threshold(True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            bonferroni_t_threshold(np.bool_(True))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            bonferroni_t_threshold(0)
        with self.assertRaises(ValueError):
            regularized_incomplete_beta(np.bool_(True), 1.0, 0.5)  # type: ignore[arg-type]
        self.assertEqual(benjamini_hochberg_qvalues([np.bool_(False)], total_trials=10), [1.0])
        with self.assertRaises(ValueError):
            benjamini_hochberg_qvalues([0.01], total_trials=True)  # type: ignore[arg-type]
        self.assertEqual(deflated_sharpe_probability(np.array([True, False, True, True]), total_trials=10), 0.0)

        # compute_plateau_stability must not crash on invalid neighbor sample_count or invalid kwargs
        grid = {
            (0,): {"config_id": "c0", "sample_count": 50, "avg_net_return_pct": 1.0, "profit_factor": 1.5, "stress_pass": True},
            (1,): {"config_id": "c1", "sample_count": "bad", "avg_net_return_pct": 1.0, "profit_factor": 1.5, "stress_pass": True},
        }
        pl = compute_plateau_stability(grid, (0,))
        self.assertFalse(pl["is_stable_plateau"])
        self.assertEqual(pl["neighbors"][0]["passed"], False)
        pl_nan = compute_plateau_stability(
            {(0,): grid[(0,)], (1,): {**grid[(0,)], "config_id": "c1"}},
            (0,),
            min_pass_ratio=float("nan"),
        )
        self.assertFalse(pl_nan["is_stable_plateau"])
        assert_all_finite(self, pl_nan, path="plateau_nan_kwarg")

        # export_static_api.validate_strategy_lab_payload must reject np.bool_
        valid_large = build_synthetic_large_strategy_lab_payload(stock_count=200)
        bad_al = json.loads(json.dumps(valid_large))
        bad_al["evidence_policy"]["actionable_long_family_count"] = np.bool_(True)
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_al, 200)

        bad_mv = json.loads(json.dumps(valid_large))
        for dec in bad_mv["stock_decisions"]:
            dec["market_view"]["score"] = np.bool_(True)
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_mv, 200)

        # fetch_research_dataset.sanitize_adjusted_row must reject np.bool_
        self.assertIsNone(sanitize_adjusted_row("2330", "2026-04-15", np.bool_(True)))
        san = sanitize_adjusted_row("2330", "2026-04-15", 100.0, dividend=np.bool_(True), split_ratio=np.bool_(False))
        self.assertIsNotNone(san)
        self.assertEqual(san["dividend"], 0.0)
        self.assertEqual(san["split_ratio"], 1.0)

    def test_t5_c2_i2_g3_oci_pipeline_rejects_nonstandard_json_and_hostile_manifest_types(self) -> None:
        """C2-I2-G3: oci_pipeline must reject non-standard NaN/Infinity JSON and bool/non-numeric manifest & K-line fields."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site, manifest = _build_valid_oci_site_dir(root)
            static_dir = site / "static-api"
            # Positive control passes
            ok = oci_pipeline.validate_site_directory(site, expected_session="2026-04-15", deployment_kind="full")
            self.assertEqual(ok["exported_stock_count"], 1800)

            # 1) Non-standard NaN in an exported JSON asset
            health_path = static_dir / "health.json"
            orig_health = health_path.read_text(encoding="utf-8")
            health_path.write_text('{"ok": true, "bad": NaN}', encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session="2026-04-15", deployment_kind="full")
            health_path.write_text(orig_health, encoding="utf-8")

            # 2) Non-standard Infinity in _manifest.json
            manifest_path = static_dir / "_manifest.json"
            orig_manifest_text = manifest_path.read_text(encoding="utf-8")
            manifest_path.write_text('{"count": Infinity}', encoding="utf-8")
            with self.assertRaises((ValueError, RuntimeError)):
                oci_pipeline.read_json(manifest_path)
            manifest_path.write_text(orig_manifest_text, encoding="utf-8")

            # 3) Bool quality-gate allowed value & bool global count
            for patch in (
                {"analysis_fallback_count": 1, "analysis_fallback_allowed": True},
                {"exported_global_stock_count": True, "expected_global_stock_asset_count": 3},
                {"required_stock_asset_count": "bad"},
            ):
                mut = dict(manifest, **patch)
                manifest_path.write_text(json.dumps(mut), encoding="utf-8")
                with self.assertRaises(RuntimeError, msg=f"Should reject manifest patch {patch}"):
                    oci_pipeline.validate_site_directory(site, expected_session="2026-04-15", deployment_kind="full")
            manifest_path.write_text(orig_manifest_text, encoding="utf-8")

            # 4) Bool/non-finite 8358 K-line bar
            k_path = static_dir / "k_8358_D.json"
            orig_k = k_path.read_text(encoding="utf-8")
            for bad_k in (
                {"stock_id": "8358", "count": True, "bars": [{"date": "2026-04-15", "open": 100, "high": 105, "low": 99, "close": 104}]},
                {"stock_id": "8358", "count": 1, "bars": [{"date": "2026-04-15", "open": True, "high": 105, "low": 99, "close": 104}]},
                {"stock_id": "8358", "count": 1, "bars": [{"date": "2026-04-15", "open": 100, "high": "NaN", "low": 99, "close": 104}]},
            ):
                k_path.write_text(json.dumps(bad_k), encoding="utf-8")
                with self.assertRaises(RuntimeError, msg=f"Should reject bad 8358 kline {bad_k}"):
                    oci_pipeline.validate_site_directory(site, expected_session="2026-04-15", deployment_kind="full")
            k_path.write_text(orig_k, encoding="utf-8")

    def test_t5_c2_i2_g4_oci_shadow_acceptance_rejects_bool_and_non_numeric_backup_evidence(self) -> None:
        """C2-I2-G4: oci_shadow_acceptance public evaluate_session/load_backup_evidence reject bool/non-numeric backup counts without crashing."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "backup" / "20260416T013000Z").mkdir(parents=True)
            (root / "state" / "backup-verifications").mkdir(parents=True)
            sha = "a" * 64
            target = "2026-04-15"
            policy = {
                "required_sessions": 5,
                "minimum_session_stocks": 1800,
                "minimum_stock_count": 1800,
                "minimum_free_gb": 8.0,
                "expected_ocpus": 1,
                "expected_memory_gb": 6.0,
                "max_memory_peak_ratio": 0.90,
                "max_swap_peak_bytes": oci_shadow_acceptance.GIB,
                "max_lock_wait_seconds": 5.0,
                "max_full_seconds": 7500.0,
                "max_backup_seconds": 7200.0,
                "shadow_url": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
                "deadlines_taipei": {},
            }

            def _make_run(stage: str, start_iso: str, finish_iso: str) -> dict:
                kind = {"market-close": "kline", "full": "full", "etf": "etf"}.get(stage)
                report = {
                    "run_id": f"{target}-{stage}",
                    "stage": stage,
                    "started_at": start_iso,
                    "finished_at": finish_iso,
                    "elapsed_seconds": 120.0,
                    "lock_wait_seconds": 0.1,
                    "publish_target": "shadow",
                    "status": "success",
                    "database_promoted": True,
                    "site_promoted": stage != "mainforce",
                    "storage_before": {"free_gb": 20.0, "total_gb": 50.0},
                    "storage_after": {"free_gb": 19.5, "total_gb": 50.0},
                    "resource_usage": {
                        "available": True,
                        "scope": "cgroup-v2",
                        "cgroup_path": f"/system.slice/twn-stock@{stage}.service",
                        "host_cpu_count": 1,
                        "effective_memory_bytes": int(6 * oci_shadow_acceptance.GIB),
                        "memory_peak_bytes": int(2 * oci_shadow_acceptance.GIB),
                        "memory_peak_ratio": 0.3333,
                        "swap_peak_bytes": 0,
                        "oom_count": 0,
                        "oom_kill_count": 0,
                        "cpu_usage_seconds": 25.0,
                        "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
                    },
                }
                if stage != "mainforce":
                    report.update(
                        {
                            "candidate_manifest_sha256": sha,
                            "site_contract": {
                                "expected_session": target,
                                "deployment_kind": kind,
                                "exported_stock_count": 1850,
                                "taiwan_asset_count": 7400,
                            },
                            "smoke": {
                                "ok": True,
                                "base_url": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
                                "expected_session": target,
                                "deployment_kind": kind,
                                "manifest_sha256": sha,
                            },
                            "browser_smoke": {
                                "ok": True,
                                "checked_routes": ["/", "/chart?stock_id=8358&auto=1", "/etf-flow"],
                                "chart_canvas_count": 1,
                            },
                        }
                    )
                if stage in {"market-close", "mainforce"}:
                    report["stage_report"] = {"target_date": target, "validation": {"ok": True}}
                if stage == "etf":
                    report["etf_persistence"] = "publishable"
                    report["stage_report"] = {
                        "target_date": target,
                        "status": "success",
                        "persistence_class": "publishable",
                    }
                if stage == "full":
                    report["manifest_evidence"] = {
                        "production_freshness": {
                            "ok": True,
                            "target_date": target,
                            "market": {"ok": True},
                            "mainforce": {"ok": True},
                        },
                        "quality": {
                            "analysis_fallback_count": 0,
                            "analysis_fallback_allowed": 5,
                            "kline_affected_stock_count": 0,
                            "kline_affected_stock_allowed": 5,
                            "global_cache_missing_stock_count": 0,
                            "global_cache_missing_stock_allowed": 1,
                            "global_kline_affected_stock_count": 0,
                            "global_kline_affected_stock_allowed": 1,
                            "strategy_lab_family_count": len(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS),
                            "strategy_lab_family_ids": list(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS),
                            "strategy_lab_ready_variants": 12,
                            "strategy_lab_actionable_long_family_count": 2,
                        },
                        "export": {
                            "static_export_stock_workers": 1,
                            "static_export_stock_phase_seconds": {
                                "prefetch": 1.0,
                                "klines": 2.0,
                                "analysis": 3.0,
                                "total": 6.0,
                            },
                        },
                    }
                return {
                    "run_id": report["run_id"],
                    "stage": stage,
                    "target": target,
                    "started_at": start_iso,
                    "finished_at": finish_iso,
                    "publish_target": "shadow",
                    "status": "success",
                    "database_promoted": True,
                    "site_promoted": stage != "mainforce",
                    "malformed": False,
                    "column_mismatches": [],
                    "report": report,
                }

            runs = [
                _make_run("market-close", "2026-04-15T14:00:00+08:00", "2026-04-15T14:15:00+08:00"),
                _make_run("mainforce", "2026-04-15T16:15:00+08:00", "2026-04-15T16:30:00+08:00"),
                _make_run("full", "2026-04-15T18:00:00+08:00", "2026-04-15T19:00:00+08:00"),
                _make_run("etf", "2026-04-15T20:00:00+08:00", "2026-04-15T20:30:00+08:00"),
            ]
            now = datetime(2026, 4, 16, 13, 0, tzinfo=timezone(timedelta(hours=8)))
            base_evidence = {
                "status": "success",
                "evidence_commit_state": "committed",
                "backup_release": str(root / "backup" / "20260416T013000Z"),
                "authority_target_date": target,
                "authority_database_release": "db-20260415",
                "authority_site_release": "site-20260415",
                "authority_database_sha256": sha,
                "authority_site_manifest_sha256": sha,
                "database_sha256": sha,
                "site_manifest_sha256": sha,
                "restore_verified_at": "2026-04-16T01:40:00+08:00",
                "verified_at": "2026-04-16T01:45:00+08:00",
                "evidence_committed_at": "2026-04-16T01:45:00+08:00",
                "elapsed_seconds": 120.0,
                "target_kline_stocks": 1850,
                "required_stock_id": "8358",
                "required_stock_kline_count": 1,
                "site_contract": {"exported_stock_count": 1850},
                "resource_usage": {
                    "available": True,
                    "scope": "cgroup-v2",
                    "cgroup_path": "/system.slice/twn-stock-backup.service",
                    "host_cpu_count": 1,
                    "effective_memory_bytes": int(6 * oci_shadow_acceptance.GIB),
                    "memory_peak_bytes": int(2 * oci_shadow_acceptance.GIB),
                    "memory_peak_ratio": 0.3333,
                    "swap_peak_bytes": 0,
                    "oom_count": 0,
                    "oom_kill_count": 0,
                    "cpu_usage_seconds": 12.5,
                    "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
                },
            }

            # Positive control passes evaluate_session cleanly via public API
            ok_sess = oci_shadow_acceptance.evaluate_session(
                target,
                authority_count=1850,
                runs=runs,
                backups=[base_evidence],
                root=root,
                now=now,
                policy=policy,
            )
            self.assertTrue(ok_sess["valid"], f"Positive control failed: {ok_sess}")
            self.assertEqual(ok_sess["backup_status"], "valid")

            for field_name, bad_val in (
                ("required_stock_kline_count", True),
                ("required_stock_kline_count", "bad"),
                ("target_kline_stocks", "bad"),
                ("target_kline_stocks", True),
            ):
                mut = dict(base_evidence)
                mut[field_name] = bad_val
                bad_sess = oci_shadow_acceptance.evaluate_session(
                    target,
                    authority_count=1850,
                    runs=runs,
                    backups=[mut],
                    root=root,
                    now=now,
                    policy=policy,
                )
                self.assertFalse(bad_sess["valid"], f"Expected rejection for {field_name}={bad_val!r}")
                self.assertNotEqual(bad_sess["backup_status"], "valid")
                self.assertTrue(bad_sess.get("backup_errors"), f"Missing backup_errors for {field_name}={bad_val!r}")

            for bad_sc in ({"exported_stock_count": "bad"}, {"exported_stock_count": True}, None):
                mut_sc = dict(base_evidence, site_contract=bad_sc)
                bad_sess_sc = oci_shadow_acceptance.evaluate_session(
                    target,
                    authority_count=1850,
                    runs=runs,
                    backups=[mut_sc],
                    root=root,
                    now=now,
                    policy=policy,
                )
                self.assertFalse(bad_sess_sc["valid"], f"Expected rejection for site_contract={bad_sc!r}")
                self.assertTrue(bad_sess_sc.get("backup_errors"))

            # Non-standard NaN JSON in backup evidence directory must fail closed via public load_backup_evidence
            bad_json = root / "state" / "backup-verifications" / "20260416T013000Z.json"
            bad_json.write_text('{"backup_release": "20260416T013000Z", "elapsed_seconds": NaN}', encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_shadow_acceptance.load_backup_evidence(root)

    def test_t5_c2_i2_g5_frontend_chart_model_and_vue_label_maps(self) -> None:
        """C2-I2-G5: chartModel rejects negative/zero/inverted ranges, stockSignalMeta trims IDs, and Vue label helpers never leak Object.prototype."""
        js = r"""
        import assert from "node:assert/strict";
        import fs from "node:fs";
        import { isStrategyDecisionExecutable, isWatchlistPlanExecutable } from "./frontend/src/models/chartModel.js";
        import { buildStockSignalMap } from "./frontend/src/models/strategyEvidenceModel.js";

        const baseDec = { is_active_signal: true, decision: "buy_on_confirmation", evidence_gate: { actionable: true }, entry: { range: [100, 105] } };
        const baseRow = { suggest_buy_range: [100, 105], strategy_validation: { is_active_signal: true, decision: "wait_pullback", evidence_gate: { actionable: true } } };
        assert.equal(isStrategyDecisionExecutable(baseDec), true);
        assert.equal(isWatchlistPlanExecutable(baseRow), true);
        for (const r of [[-5, -1], [0, 100], [110, 100], [NaN, 100], [100, Infinity], [true, 105]]) {
          assert.equal(isStrategyDecisionExecutable({ ...baseDec, entry: { range: r } }), false);
          assert.equal(isWatchlistPlanExecutable({ ...baseRow, suggest_buy_range: r }), false);
        }

        const chartSrc = fs.readFileSync("./frontend/src/views/ChartAnalysis.vue", "utf8");
        const labSrc = fs.readFileSync("./frontend/src/views/StrategyLab.vue", "utf8");
        const extractScript = (src) => {
          const m = src.match(/<script setup>([\s\S]*?)<\/script>/);
          assert.ok(m, "Expected <script setup> block");
          return m[1];
        };
        const chartScript = extractScript(chartSrc);
        const labScript = extractScript(labSrc);

        for (const [name, script] of [["ChartAnalysis.vue", chartScript], ["StrategyLab.vue", labScript]]) {
          assert.ok(script.includes("Object.hasOwn("), `${name} must use Object.hasOwn for label lookups`);
          // Ensure zero unguarded inline object-literal bracket lookups (`}[...]` / `})[...]`) remain
          // (only ChartAnalysis.vue's lockstep strategyFamilyLabel uses explicit `!(value in Object.prototype)` guard).
          const unguarded = [];
          for (const [idx, line] of script.split("\n").entries()) {
            if (/\}\s*\)?\s*\[/.test(line) && !line.includes("!(value in Object.prototype)")) {
              unguarded.push(`L${idx + 1}: ${line.trim()}`);
            }
          }
          assert.deepEqual(unguarded, [], `${name} has unguarded inline plain-object bracket lookups: ${unguarded.join("; ")}`);
        }

        const extractFn = (script, fnName) => {
          const re = new RegExp(`function\\s+${fnName}\\s*\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`);
          const m = script.match(re);
          assert.ok(m, `Expected function ${fnName}`);
          return m[0];
        };
        const extractInlineFn = (script, fnName) => {
          const re = new RegExp(`function\\s+${fnName}\\s*\\([^)]*\\)\\s*\\{[^\\n]*\\}`);
          const m = script.match(re);
          assert.ok(m, `Expected inline function ${fnName}`);
          return m[0];
        };

        // 1) StrategyLab.vue: stockSignalMeta must trim whitespace-padded stock IDs to match buildStockSignalMap keys
        const stockSignalMetaSrc = extractFn(labScript, "stockSignalMeta");
        const signalMap = buildStockSignalMap([
          { stock_id: " 2330 ", family: "breakout" },
          { stock_id: "2330", family: "distribution_warning" },
        ]);
        const stockSignalMeta = new Function(
          "stockSignalMap",
          `${stockSignalMetaSrc}\nreturn stockSignalMeta;`
        )({ value: signalMap });
        const metaPadded = stockSignalMeta(" 2330 ");
        assert.ok(metaPadded !== null, "stockSignalMeta(' 2330 ') must not return null");
        assert.equal(metaPadded.count, 2);
        assert.equal(metaPadded.hasConflict, true);
        assert.deepEqual(stockSignalMeta("2330"), metaPadded);
        assert.equal(stockSignalMeta("   "), null);

        // 1b) StrategyLab.vue: signalCountsByFamily uses null-prototype map (no Object.prototype collision)
        const countsByFamilyMatch = labScript.match(/const\s+signalCountsByFamily\s*=\s*computed\([\s\S]*?\n\}\);/);
        assert.ok(countsByFamilyMatch, "Expected signalCountsByFamily in StrategyLab.vue");
        const signalCountsByFamilyFn = new Function(
          "computed",
          "allSignals",
          `${countsByFamilyMatch[0]}\nreturn signalCountsByFamily;`
        )((fn) => fn, { value: [{ family: "breakout" }, { family: "toString" }] });
        const famCounts = signalCountsByFamilyFn();
        assert.equal(famCounts.breakout, 1);
        assert.equal(famCounts.toString, 1);
        assert.equal(famCounts.constructor || 0, 0);

        // 2) StrategyLab.vue: evaluate all guarded label helpers on prototype keys
        const labOwnLookup = extractFn(labScript, "ownLookup");
        const labFnNames = [
          "decisionLabel",
          "chaseLabel",
          "marketThemeStatusLabel",
          "strategyWatchCondition",
          "decisionTone",
          "foldReasonLabel",
          "sourceRole",
        ];
        const labInlineNames = ["marketConfidenceLabel"];
        const labCode = [
          labOwnLookup,
          ...labFnNames.map((n) => extractFn(labScript, n)),
          ...labInlineNames.map((n) => extractInlineFn(labScript, n)),
          `return { ${[...labFnNames, ...labInlineNames].join(", ")} };`,
        ].join("\n");
        const labEval = new Function(labCode)();

        // 3) ChartAnalysis.vue: evaluate ALL guarded labelers + forecastMethodText + colorOf + activeSupplyView on prototype keys
        const chartOwnLookup = extractFn(chartScript, "ownLookup");
        const chartFnNames = [
          "catLabel",
          "strategyDecisionLabel",
          "strategyChaseLabel",
          "strategyMarketConfidenceLabel",
          "strategyThemeStatusLabel",
          "strategyWatchCondition",
          "strategyFamilyLabel",
          "strategyRegimeLabel",
          "strategyDecisionClass",
          "profileSourceLabel",
          "themeStatusLabel",
          "etfSignalLabel",
          "warrantSignalLabel",
          "branchNatureLabel",
          "cbSignalLabel",
          "trendLabel",
          "transmissionTypeLabel",
          "transmissionDirectionLabel",
          "supplyEventLabel",
        ];
        const dirColorMatch = chartScript.match(/const\s+DIR_COLOR\s*=\s*\{[^\n]*\};/);
        const colorOfSrc = extractInlineFn(chartScript, "colorOf");
        const forecastMatch = chartScript.match(/const\s+forecastMethodText\s*=\s*computed\([\s\S]*?\)\);/);
        const activeSupplyMatch = chartScript.match(/const\s+activeSupplyView\s*=\s*computed\([\s\S]*?\n\}\);/);
        assert.ok(dirColorMatch && forecastMatch && activeSupplyMatch, "Expected DIR_COLOR, forecastMethodText, and activeSupplyView in ChartAnalysis.vue");

        const chartCode = [
          chartOwnLookup,
          ...chartFnNames.map((n) => extractFn(chartScript, n)),
          dirColorMatch[0],
          colorOfSrc,
          `const computed = (fn) => fn;`,
          `const valuationSnapshot = { value: { forecast_method: null } };`,
          forecastMatch[0],
          `function evalForecastMethod(key) { valuationSnapshot.value = { forecast_method: key }; return forecastMethodText(); }`,
          `const supplyChain = { value: { stage: "upstream", views: { seg1: { stage: "seg1_stage" } } } };`,
          `const selectedSegmentId = { value: "" };`,
          activeSupplyMatch[0],
          `function evalSupplyView(sid) { selectedSegmentId.value = sid; return activeSupplyView(); }`,
          `return { ${chartFnNames.join(", ")}, colorOf, evalForecastMethod, evalSupplyView };`,
        ].join("\n");
        const chartEval = new Function(chartCode)();

        const protoKeys = ["toString", "constructor", "__proto__", "valueOf", "hasOwnProperty"];
        for (const key of protoKeys) {
          for (const [fnName, fn] of Object.entries(chartEval)) {
            if (fnName === "evalSupplyView") {
              const viewObj = fn(key);
              assert.equal(typeof viewObj, "object", `activeSupplyView(${key}) must return an object, not ${typeof viewObj}`);
              assert.equal(viewObj.stage, "upstream");
              continue;
            }
            const arg =
              fnName === "colorOf" ? { direction: key }
              : fnName === "strategyWatchCondition" ? { decision: key }
              : key;
            const out = fn(arg);
            assert.equal(typeof out, "string", `ChartAnalysis.${fnName}(${key}) leaked non-string ${typeof out}`);
            assert.ok(!out.includes("function ") && !out.includes("[native code]"), `ChartAnalysis.${fnName}(${key}) leaked prototype function`);
          }
          for (const [fnName, fn] of Object.entries(labEval)) {
            const arg = fnName === "strategyWatchCondition" ? { decision: key } : key;
            const out = fn(arg);
            assert.equal(typeof out, "string", `StrategyLab.${fnName}(${key}) leaked non-string ${typeof out}`);
            assert.ok(!out.includes("function ") && !out.includes("[native code]"), `StrategyLab.${fnName}(${key}) leaked prototype function`);
          }
        }

        // Positive controls on ChartAnalysis.vue & StrategyLab.vue labelers
        assert.equal(chartEval.strategyFamilyLabel("breakout"), "量價突破");
        assert.equal(chartEval.strategyRegimeLabel("bull_normal_vol"), "多頭／常態波動");
        assert.equal(chartEval.themeStatusLabel("company_disclosed"), "公司已揭露");
        assert.equal(chartEval.themeStatusLabel("toString"), "題材待覆核");
        assert.equal(chartEval.etfSignalLabel("mixed"), "ETF 加減碼方向分歧。");
        assert.equal(chartEval.etfSignalLabel("toString"), "ETF 進出資料待更新。");
        assert.equal(chartEval.warrantSignalLabel("normal"), "權證活動在近期一般範圍");
        assert.equal(chartEval.branchNatureLabel("foreign"), "外資券商通道");
        assert.equal(chartEval.cbSignalLabel("watch"), "接近轉換區");
        assert.equal(chartEval.trendLabel("strong_up"), "強勢多頭");
        assert.equal(chartEval.transmissionTypeLabel("demand_pull"), "需求拉動");
        assert.equal(chartEval.transmissionDirectionLabel("upstream_rising"), "上游偏強");
        assert.equal(chartEval.supplyEventLabel("shortage"), "缺貨");
        assert.equal(chartEval.evalForecastMethod("ttm"), "近四季 TTM");
        assert.equal(chartEval.evalForecastMethod("toString"), "前瞻 EPS 模型");
        assert.equal(chartEval.evalSupplyView("seg1").stage, "seg1_stage");
        assert.equal(chartEval.colorOf({ direction: "bullish" }), "#34c759");
        assert.equal(chartEval.colorOf({ direction: "toString" }), "#0071e3");
        assert.equal(chartEval.colorOf({}), "#0071e3");
        assert.equal(labEval.decisionLabel("buy_on_confirmation"), "確認後買進");
        assert.equal(labEval.sourceRole("pocket"), "基礎籌碼條件");
        assert.equal(labEval.decisionTone("toString"), "");
        console.log("OK_G5");
        """
        proc = run_node_eval(js)
        self.assertEqual(proc.returncode, 0, f"Node eval failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("OK_G5", proc.stdout)

    def test_t5_c2_i2_g6_cloudflare_scheduler_rejects_prototype_cron_keys(self) -> None:
        """C2-I2-G6: Cloudflare scheduler handleScheduled must reject prototype keys without dispatching."""
        js = r"""
        import assert from "node:assert/strict";
        import { handleScheduled } from "./ops/cloudflare-scheduler/src/index.js";

        let calls = 0;
        const fetchImpl = async () => { calls += 1; throw new Error("unexpected fetch"); };
        const env = { GITHUB_OWNER: "o", GITHUB_REPO: "r", GITHUB_TOKEN: "t" };
        for (const key of ["constructor", "toString", "__proto__", "valueOf", "hasOwnProperty"]) {
          const res = await handleScheduled({ cron: key }, env, { fetchImpl, now: new Date("2026-12-24T09:15:00Z") });
          assert.equal(res.dispatched, false);
          assert.equal(res.reason, `unmapped_cron:${key}`);
        }
        assert.equal(calls, 0);
        console.log("OK_G6");
        """
        proc = run_node_eval(js)
        self.assertEqual(proc.returncode, 0, f"Node eval failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("OK_G6", proc.stdout)


if __name__ == "__main__":
    unittest.main()
