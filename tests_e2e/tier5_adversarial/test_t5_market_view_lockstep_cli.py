"""Tier 5 Adversarial E2E Tests: market_view Calibration Parity, Frontend Hostile Payloads, Production/OCI Bool Guards & Fetcher Guard.

Covers C2-G8, C2-G10, C2-G11, C2-G12 exclusively via public interfaces and subprocess CLIs.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.strategy_lab import (
    MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS,
    MARKET_VIEW_CALIBRATION_ID,
    build_strategy_lab_payload,
)
from backend.services.strategy_optimizer import (
    evaluate_promotion_gate,
    run_walk_forward_calibration,
)
from scripts.export_static_api import validate_strategy_lab_payload
from scripts.ops.oci_pipeline import (
    EXPECTED_STRATEGY_FAMILY_IDS,
    EXPECTED_STRATEGY_MODEL_VERSION,
    validate_site_directory,
)
from scripts.ops.oci_shadow_acceptance import GIB, evaluate_session
from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    assert_sqlite_unchanged,
    load_strict_json,
    run_node_eval,
    run_python_cli,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import (
    build_synthetic_large_strategy_lab_payload,
    create_empty_schema_db,
    create_noise_market_db,
)


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _write_minimal_oci_site_dir(
    site_root: Path,
    *,
    session_date: str = "2026-07-21",
    manifest_overrides: dict | None = None,
) -> Path:
    static_dir = site_root / "static-api"
    static_dir.mkdir(parents=True, exist_ok=True)
    stock_ids = ["8358", *(f"T{idx:04d}" for idx in range(1799))]
    global_ids = ["GLOB"]
    urls: list[dict[str, object]] = []

    def add(url: str, payload: dict) -> None:
        fname = f"asset-{len(urls)}.json"
        urls.append({"url": url, "file": fname, "source": "computed"})
        (static_dir / fname).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    bar = {"date": session_date, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100}
    stub_json = "{}"
    for sid in stock_ids:
        for tf, lim in (("D", 360), ("W", 200), ("M", 120)):
            url = f"/api/stocks/{sid}/kline?limit={lim}&tf={tf}"
            if sid == "8358":
                add(url, {"count": 1, "bars": [bar]})
            else:
                fname = f"asset-{len(urls)}.json"
                urls.append({"url": url, "file": fname, "source": "computed"})
                (static_dir / fname).write_text(stub_json, encoding="utf-8")
        a_url = f"/api/stocks/{sid}/analysis"
        if sid == "8358":
            add(a_url, {"stock_id": "8358", "as_of": session_date})
        else:
            fname = f"asset-{len(urls)}.json"
            urls.append({"url": a_url, "file": fname, "source": "computed"})
            (static_dir / fname).write_text(stub_json, encoding="utf-8")
    for gid in global_ids:
        for tf, lim in (("D", 360), ("W", 200), ("M", 120)):
            fname = f"asset-{len(urls)}.json"
            urls.append({"url": f"/api/stocks/{gid}/kline?limit={lim}&tf={tf}", "file": fname, "source": "computed"})
            (static_dir / fname).write_text(stub_json, encoding="utf-8")
    for m_url in (
        "/api/health",
        "/api/dashboard",
        "/api/market/supply-chain-map",
        "/api/market/stock-index",
    ):
        add(m_url, {"status": "ok"})
    add(
        "/api/market/strategy-lab",
        {
            "status": "ready",
            "model_version": EXPECTED_STRATEGY_MODEL_VERSION,
            "families": [{"family": f} for f in EXPECTED_STRATEGY_FAMILY_IDS],
        },
    )
    add("/api/etf/recommendations", {"as_of": session_date, "count": 20, "items": [{} for _ in range(20)]})
    add(
        "/api/etf/toolkit",
        {
            "availability": {
                "performance": "ready",
                "similarity": "ready",
                "dividend_calendar": "ready",
                "retirement_calculator": "ready",
                "performance_current_ratio": 1.0,
                "performance_expected_date": session_date,
                "dividend_covered_etf_count": 20,
                "dividend_tracked_etf_count": 20,
            }
        },
    )
    manifest = {
        "count": len(urls),
        "urls": urls,
        "market_stock_count": len(stock_ids),
        "exported_stock_count": len(stock_ids),
        "exported_global_stock_count": len(global_ids),
        "expected_taiwan_stock_asset_count": len(stock_ids) * 4,
        "expected_global_stock_asset_count": len(global_ids) * 3,
        "required_stock_asset_count": 4,
        "analysis_fallback_count": 0,
        "analysis_fallback_allowed": 5,
        "kline_affected_stock_count": 0,
        "kline_affected_stock_allowed": 5,
        "global_cache_missing_stock_count": 0,
        "global_cache_missing_stock_allowed": 1,
        "global_kline_affected_stock_count": 0,
        "global_kline_affected_stock_allowed": 1,
        "strategy_lab_family_count": len(EXPECTED_STRATEGY_FAMILY_IDS),
        "strategy_lab_family_ids": list(EXPECTED_STRATEGY_FAMILY_IDS),
        "strategy_lab_ready_variants": 12,
        "strategy_lab_actionable_long_family_count": 2,
        "production_freshness": {"ok": True, "target_date": session_date},
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (static_dir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return site_root


class TestTier5MarketViewLockstepAndCliAdversarial(unittest.TestCase):
    def test_t5_c2_g8_market_view_pure_noise_fdr_dsr_boundaries_and_report_weight_parity(self) -> None:
        """C2-G8: Sole promoted surface market_view rejects pure noise, obeys exact q/DSR thresholds, and matches summary.json."""
        # 1. Pure-noise control market must NEVER promote market_view_calibration
        with tempfile.TemporaryDirectory() as tmp:
            noise_db = create_noise_market_db(tmp, seed=99999)
            noise_rep = run_walk_forward_calibration(
                noise_db,
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=True,
            )
        mv_noise = noise_rep["market_view_calibration"]
        self.assertEqual(mv_noise["status"], "ready")
        self.assertNotEqual(mv_noise["promotion_decision"], "promote")
        self.assertTrue(
            (mv_noise["fdr_q_value"] is not None and mv_noise["fdr_q_value"] > 0.10)
            or (mv_noise["deflated_sharpe_prob"] is not None and mv_noise["deflated_sharpe_prob"] < 0.50),
            f"Expected high FDR or low DSR on noise market_view: {mv_noise}",
        )

        # 2. Exact q <= 0.10 and dsr >= 0.50 boundaries on evaluate_promotion_gate
        good_oos = {
            "status": "ready",
            "sample_count": 60,
            "years_tested": 2,
            "positive_years": 2,
            "exit_day_count": 30,
            "avg_net_return_pct": 1.2,
            "avg_return_pct": 1.2,
            "profit_factor": 1.5,
            "win_rate_pct": 60.0,
            "stress_pass": True,
            "excess_return_pct": 0.5,
            "daily_t_stat": 3.0,
        }
        stable_pl = {"is_stable_plateau": True, "neighbor_pass_ratio": 0.75}
        self.assertEqual(
            evaluate_promotion_gate(good_oos, fdr_q_value=0.10, deflated_sharpe_prob=0.50, plateau_stability=stable_pl)[0],
            "promote",
        )
        dec_q, r_q = evaluate_promotion_gate(
            good_oos, fdr_q_value=0.100001, deflated_sharpe_prob=0.50, plateau_stability=stable_pl
        )
        self.assertEqual(dec_q, "retain_baseline")
        self.assertIn("fdr_q_value_above_alpha", r_q)
        dec_d, r_d = evaluate_promotion_gate(
            good_oos, fdr_q_value=0.10, deflated_sharpe_prob=0.499999, plateau_stability=stable_pl
        )
        self.assertEqual(dec_d, "retain_baseline")
        self.assertIn("deflated_sharpe_below_threshold", r_d)

        # 3. Exact parity between docs/reports/strategy_regression_summary.json and strategy_lab production weights
        summary = load_strict_json(REPO_ROOT / "docs" / "reports" / "strategy_regression_summary.json")
        mv_report = summary["market_view_calibration"]
        self.assertEqual(mv_report["promotion_decision"], "promote")
        self.assertEqual(MARKET_VIEW_CALIBRATION_ID, "mv_low_vol_only_v1")
        cal_w = mv_report["calibrated_weights"]
        self.assertAlmostEqual(float(cal_w["annual_high_proximity"]), 0.30, places=6)
        self.assertAlmostEqual(float(cal_w["volatility"]), 0.70, places=6)
        for zero_k in ("trend", "industry_relative_strength", "signed_volume"):
            self.assertAlmostEqual(float(cal_w.get(zero_k, 0.0)), 0.0, places=6)
        self.assertEqual(MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS, {"annual_high_proximity": 0.30, "volatility": 0.70})

        with tempfile.TemporaryDirectory() as tmp:
            db_p = create_empty_schema_db(tmp, filename="c2_g8_mv_prod.db")
            days = _trading_days(date(2024, 1, 2), 270)
            with closing(sqlite3.connect(str(db_p))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                for idx, d_obj in enumerate(days):
                    for s_i, sid in enumerate(("2330", "2317")):
                        px = round(100.0 + s_i * 20.0 + idx * 0.08, 2)
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,1500)",
                            (d_obj.isoformat(), sid, px, px + 0.5, px - 0.5, px),
                        )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_p}")
            try:
                with Session(eng) as db:
                    payload = build_strategy_lab_payload(db)
            finally:
                eng.dispose()
        mv_meta = payload["methodology"]["market_view"]
        self.assertEqual(mv_meta["calibration_id"], "mv_low_vol_only_v1")
        self.assertEqual(mv_meta["ohlcv_weights"], {"annual_high_proximity": 0.30, "volatility": 0.70})
        self.assertEqual(
            mv_meta["total_weights"],
            {"annual_high_proximity": 0.27, "volatility": 0.63, "theme_opportunity": 0.10},
        )

    def test_t5_c2_g10_frontend_strategy_evidence_model_hostile_payloads(self) -> None:
        """C2-G10: Frontend strategyEvidenceModel.js blocks prototype leaks, trims multi_family IDs, and validates entry ranges."""
        js_path = (REPO_ROOT / "frontend" / "src" / "models" / "strategyEvidenceModel.js").as_uri()
        js_script = f"""
import assert from "node:assert/strict";
import {{
  buildStrategyEvidence,
  exitReasonLabel,
  filterAndSortSignals,
  formatGateReason,
  formatProfitFactor,
  hasExecutableTradePlan,
  strategyExitPolicyDescription,
  strategyExitPolicyLabel,
  strategyFamilyLabel,
  strategyRegimeLabel,
}} from {json.dumps(js_path)};

for (const k of ["toString", "constructor", "__proto__", "valueOf"]) {{
  assert.equal(typeof strategyFamilyLabel(k), "string");
  assert.equal(strategyFamilyLabel(k), k);
  assert.equal(strategyRegimeLabel(k), k);
  assert.equal(strategyExitPolicyLabel(k), "出場規則未標示");
  assert.equal(strategyExitPolicyDescription(k, "raw"), "raw");
  assert.equal(formatGateReason(k), k);
  assert.equal(exitReasonLabel(k), k);
}}

const ev = buildStrategyEvidence({{
  families: [
    {{
      family: "constructor",
      direction: "long",
      metrics: {{ sample_count: true, avg_return_pct: Number.NaN, profit_factor: Number.POSITIVE_INFINITY, win_rate_pct: -5 }},
    }},
  ],
  evidence_policy: {{ family_gates: {{}} }},
}}, {{ evidenceOnly: false }});
assert.equal(ev.long.length, 1);
assert.equal(ev.long[0].hypothesis, null);
assert.equal(ev.long[0].metrics.sampleCount, null);
assert.equal(ev.long[0].metrics.avgReturnPct, null);
assert.equal(ev.long[0].metrics.profitFactor, null);
assert.equal(ev.long[0].metrics.profitFactorLabel, "未知");

const multi = filterAndSortSignals([
  {{ stock_id: " 2330 ", family: "breakout", decision: "toString", evidence_gate: {{ actionable: true }} }},
  {{ stock_id: "2330", family: "annual_high_proximity", decision: "buy_on_confirmation", evidence_gate: {{ actionable: true }} }},
  {{ stock_id: "2317", family: "breakout", decision: "buy_on_confirmation", evidence_gate: {{ actionable: true }} }},
], {{ bucket: "multi_family", sortBy: "priority" }});
assert.equal(multi.length, 2);
assert.equal(multi[0].decision, "buy_on_confirmation");

const base = {{ is_active_signal: true, decision: "buy_on_confirmation", evidence_gate: {{ actionable: true }} }};
assert.equal(hasExecutableTradePlan({{ ...base, entry: {{ range: [100, 105] }} }}), true);
for (const bad of [[-10, -5], [0, 0], [0, 10], [200, 100], [Number.NaN, 100], [true, 100], [100, Number.POSITIVE_INFINITY]]) {{
  assert.equal(hasExecutableTradePlan({{ ...base, entry: {{ range: bad }} }}), false);
}}
assert.equal(formatProfitFactor({{ profit_factor: null, win_rate_pct: 99.99, sample_count: 10 }}), "未知");
assert.equal(formatProfitFactor({{ profit_factor: null, win_rate_pct: 100, sample_count: 10 }}), "∞（無虧損）");
console.log("JS_HOSTILE_OK");
"""
        proc = run_node_eval(js_script)
        self.assertEqual(proc.returncode, 0, msg=f"Node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("JS_HOSTILE_OK", proc.stdout)

    def test_t5_c2_g11_production_and_oci_strategy_validators_reject_bool_as_numeric(self) -> None:
        """C2-G11: Production static validator, OCI site-directory contract, and shadow acceptance reject bool as numeric."""
        # 1. validate_strategy_lab_payload
        stock_ids = [f"{2000 + i:04d}" for i in range(200)]
        valid_payload = build_synthetic_large_strategy_lab_payload(stock_count=200)
        valid_out = validate_strategy_lab_payload(valid_payload, 200, stock_ids)
        self.assertEqual(valid_out["strategy_lab_status"], "ready")

        bad_actionable = json.loads(json.dumps(valid_payload))
        bad_actionable["evidence_policy"]["actionable_long_family_count"] = True
        with self.assertRaisesRegex(RuntimeError, "strategy lab coverage failed"):
            validate_strategy_lab_payload(bad_actionable, 200, stock_ids)

        bad_mv_score = json.loads(json.dumps(valid_payload))
        for dec in bad_mv_score["stock_decisions"]:
            dec["market_view"]["score"] = True
            dec["market_view"]["coverage_ratio"] = True
        with self.assertRaisesRegex(RuntimeError, "strategy lab coverage failed"):
            validate_strategy_lab_payload(bad_mv_score, 200, stock_ids)

        # 2. OCI validate_site_directory (public API)
        with tempfile.TemporaryDirectory() as tmp:
            site_ok = _write_minimal_oci_site_dir(Path(tmp) / "site_ok")
            res_ok = validate_site_directory(
                site_ok, expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358"
            )
            self.assertEqual(res_ok["deployment_kind"], "full")

            site_bad = _write_minimal_oci_site_dir(
                Path(tmp) / "site_bad",
                manifest_overrides={"strategy_lab_actionable_long_family_count": True},
            )
            with self.assertRaisesRegex(RuntimeError, "actionable-long"):
                validate_site_directory(
                    site_bad, expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358"
                )

        # 3. OCI shadow acceptance evaluate_session (public API) rejects bool in full manifest quality/export fields
        target = "2026-07-21"
        sha = hashlib.sha256(b'{"fixture":"t5"}\n').hexdigest()

        def _make_run(stage: str, start_u: str, finish_u: str, *, full_mut=None) -> dict:
            kind = {"market-close": "kline", "full": "full", "etf": "etf"}.get(stage)
            report = {
                "run_id": f"{target}-{stage}",
                "stage": stage,
                "started_at": start_u,
                "finished_at": finish_u,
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
                    "effective_memory_bytes": int(6 * GIB),
                    "memory_peak_bytes": int(3 * GIB),
                    "memory_peak_ratio": 0.5,
                    "swap_peak_bytes": 0,
                    "oom_count": 0,
                    "oom_kill_count": 0,
                    "cpu_usage_seconds": 30.0,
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
                            "exported_stock_count": 1800,
                            "taiwan_asset_count": 7200,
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
                report["stage_report"] = {
                    "target_date": target,
                    "validation": {"ok": True},
                }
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
                        "strategy_lab_family_count": len(EXPECTED_STRATEGY_FAMILY_IDS),
                        "strategy_lab_family_ids": list(EXPECTED_STRATEGY_FAMILY_IDS),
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
                if full_mut is not None:
                    full_mut(report["manifest_evidence"])
            return {
                "run_id": report["run_id"],
                "stage": stage,
                "target": target,
                "started_at": start_u,
                "finished_at": finish_u,
                "publish_target": "shadow",
                "status": "success",
                "database_promoted": True,
                "site_promoted": stage != "mainforce",
                "malformed": False,
                "column_mismatches": [],
                "report": report,
            }

        pol = {
            "required_sessions": 5,
            "minimum_session_stocks": 1800,
            "minimum_stock_count": 1800,
            "minimum_free_gb": 8.0,
            "expected_ocpus": 1,
            "expected_memory_gb": 6.0,
            "max_memory_peak_ratio": 0.90,
            "max_swap_peak_bytes": GIB,
            "max_lock_wait_seconds": 5.0,
            "max_full_seconds": 7500.0,
            "max_backup_seconds": 7200.0,
            "shadow_url": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
            "deadlines_taipei": {},
        }
        now_dt = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root_p = Path(tmp)
            # Clean session passes core_valid
            clean_runs = [
                _make_run("market-close", f"{target}T05:45:00Z", f"{target}T06:00:00Z"),
                _make_run("mainforce", f"{target}T08:20:00Z", f"{target}T08:40:00Z"),
                _make_run("full", f"{target}T09:10:00Z", f"{target}T10:30:00Z"),
                _make_run("etf", f"{target}T14:40:00Z", f"{target}T14:50:00Z"),
            ]
            clean_sess = evaluate_session(
                target, authority_count=1800, runs=clean_runs, backups=[], root=root_p, now=now_dt, policy=pol
            )
            self.assertTrue(clean_sess["core_valid"], f"Unexpected clean session errors: {clean_sess['errors']}")

            for label, mutator in (
                ("actionable_bool", lambda ev: ev["quality"].__setitem__("strategy_lab_actionable_long_family_count", True)),
                ("workers_bool", lambda ev: ev["export"].__setitem__("static_export_stock_workers", True)),
                ("phase_bool", lambda ev: ev["export"]["static_export_stock_phase_seconds"].__setitem__("prefetch", True)),
            ):
                with self.subTest(case=label):
                    bad_runs = [
                        _make_run("market-close", f"{target}T05:45:00Z", f"{target}T06:00:00Z"),
                        _make_run("mainforce", f"{target}T08:20:00Z", f"{target}T08:40:00Z"),
                        _make_run("full", f"{target}T09:10:00Z", f"{target}T10:30:00Z", full_mut=mutator),
                        _make_run("etf", f"{target}T14:40:00Z", f"{target}T14:50:00Z"),
                    ]
                    bad_sess = evaluate_session(
                        target, authority_count=1800, runs=bad_runs, backups=[], root=root_p, now=now_dt, policy=pol
                    )
                    self.assertFalse(bad_sess["core_valid"], f"Expected core_valid=False for {label}")
                    self.assertTrue(bad_sess["errors"])

    def test_t5_c2_g12_fetch_research_dataset_blocks_repo_sidecars_symlinks_and_directories(self) -> None:
        """C2-G12: fetch_research_dataset.py refuses repo SQLite sidecars, symlinks to sidecars, and directories with exit 2."""
        repo_db = REPO_ROOT / "chip_strategy.db"
        before_hashes = snapshot_sqlite_hashes(repo_db)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            sym_wal = tmp_p / "link_to_repo_wal"
            sym_wal.symlink_to(REPO_ROOT / "chip_strategy.db-wal")
            target_dir = tmp_p / "existing_dir"
            target_dir.mkdir()

            blocked_args = [
                "chip_strategy.db-wal",
                "chip_strategy.db-shm",
                "chip_strategy.db-journal",
                str(sym_wal),
                str(target_dir),
            ]
            for arg_val in blocked_args:
                with self.subTest(output_db=arg_val):
                    proc = run_python_cli("scripts/fetch_research_dataset.py", ["--output-db", arg_val])
                    self.assertEqual(proc.returncode, 2, msg=f"Expected rc=2 for {arg_val}, got {proc.returncode}: {proc.stderr}")
                    self.assertIn("Error:", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)

        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse((REPO_ROOT / f"chip_strategy.db{suffix}").exists())
        assert_sqlite_unchanged(self, before_hashes, repo_db, context="C2-G12 repo DB immutability")


if __name__ == "__main__":
    unittest.main()
