"""Tier 5 Iteration 3 Adversarial E2E Tests — Domain B Gates, OCI Ops, Export & Frontend (GAP-C2-I3-1..7).

Strictly opaque-box: imports and invokes ONLY documented public interfaces, CLIs, and Node ESM exports.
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
import warnings

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.strategy_lab import build_kline_features
from backend.services.strategy_optimizer import (
    benjamini_hochberg_qvalues,
    build_kline_context,
    compute_equal_weight_benchmark_from_ctx,
    compute_plateau_stability,
    deflated_sharpe_probability,
    run_walk_forward_calibration,
    simulate_grid_trades,
)
from scripts.export_static_api import (
    StaticApiExporter,
    all_market_stock_ids,
    require_current_etf_toolkit_run,
    require_current_mainforce_run,
    validate_strategy_lab_payload,
)
from scripts.ops import oci_bootstrap_contract, oci_pipeline, oci_shadow_acceptance
from tests_e2e.helpers.contracts import REPO_ROOT, assert_all_finite, run_node_eval
from tests_e2e.helpers.synthetic_db import build_synthetic_large_strategy_lab_payload, create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _build_valid_oci_site_dir(root: Path, session: str = "2026-04-15") -> tuple[Path, dict]:
    site = root / "site"
    static_dir = site / "static-api"
    static_dir.mkdir(parents=True, exist_ok=True)

    def _write_asset(filename: str, payload: dict) -> None:
        (static_dir / filename).write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")

    sids = ["8358"] + [f"{1000 + i}" for i in range(1799)]
    urls = []
    for sid in sids:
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

    expected_fams = list(oci_pipeline.EXPECTED_STRATEGY_FAMILY_IDS)
    market_assets = {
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


class TestTier5Iter3DomainBGatesOpsFrontend(unittest.TestCase):
    def test_t5_c2_i3_1_statistical_gates_fail_closed_and_scale_invariant(self) -> None:
        """GAP-C2-I3-1: BH negative/gt-1 p-values, DSR invalid total_trials / object-str arrays / scale invariance, plateau malformed & valid keys."""
        q_neg = benjamini_hochberg_qvalues([-0.5, -1e9, 1.5, 0.02], total_trials=4)
        self.assertEqual(q_neg[0], 1.0)
        self.assertEqual(q_neg[1], 1.0)
        self.assertEqual(q_neg[2], 1.0)
        self.assertAlmostEqual(q_neg[3], 0.08, places=6)

        base_s = np.array([0.02, 0.01, 0.03, -0.005, 0.025, 0.015, 0.02, 0.01, 0.03, 0.005], dtype=np.float64)
        dsr_base = deflated_sharpe_probability(base_s, total_trials=5)
        self.assertGreater(dsr_base, 0.5)

        for bad_trials in (0, -5, True, False, np.bool_(True), "5", float("nan"), float("inf"), 1.5):
            self.assertEqual(deflated_sharpe_probability(base_s, total_trials=bad_trials), 0.0)

        self.assertEqual(
            deflated_sharpe_probability(np.array(["a", "b", "c"], dtype=object), total_trials=5),
            0.0,
        )
        self.assertEqual(
            deflated_sharpe_probability(np.array(["a", "b", "c"], dtype="<U4"), total_trials=5),
            0.0,
        )

        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            dsr_huge = deflated_sharpe_probability(base_s * 1e200, total_trials=5)
            dsr_tiny = deflated_sharpe_probability(base_s * 1e-200, total_trials=5)
        self.assertEqual(len(w_rec), 0)
        self.assertAlmostEqual(dsr_huge, dsr_base, places=6)
        self.assertAlmostEqual(dsr_tiny, dsr_base, places=6)

        # Plateau stability with malformed center/keys must fail closed without AttributeError/TypeError
        res_null_center = compute_plateau_stability({(0,): None}, (0,))
        self.assertFalse(res_null_center["is_stable_plateau"])
        res_mixed = compute_plateau_stability(
            {(0,): {"sample_count": 50, "avg_net_return_pct": 1.0, "profit_factor": 1.5, "stress_pass": True}, "bad": {}},
            (0,),
        )
        self.assertFalse(res_mixed["is_stable_plateau"])

        # Positive control: valid 3-point plateau passes stability check
        valid_cell = {"sample_count": 50, "avg_net_return_pct": 1.2, "profit_factor": 1.6, "stress_pass": True}
        res_valid = compute_plateau_stability({(0,): valid_cell, (1,): valid_cell, (2,): valid_cell}, (1,))
        self.assertTrue(res_valid["is_stable_plateau"])
        self.assertEqual(res_valid["neighbors_passed"], 2)

    def test_t5_c2_i3_2_optimizer_benchmark_grid_and_ex_div_extreme_scale(self) -> None:
        """GAP-C2-I3-2 (HIDDEN-VAC-2): 3-stock benchmark isolation, grid sim, ex-div -5% positive control, and include_screeners=True."""
        days = _trading_days(date(2024, 1, 2), 80)
        rows = []
        for idx, d in enumerate(days):
            rows.append(
                {
                    "stock_id": "2330",
                    "date": d.isoformat(),
                    "open": 1.79e308,
                    "high": 1.79e308,
                    "low": 1.79e308,
                    "close": 1.79e308,
                    "volume": 2000.0,
                }
            )
            rows.append(
                {
                    "stock_id": "2317",
                    "date": d.isoformat(),
                    "open": 1e-8 if idx == 20 else 1e305,
                    "high": 1e305,
                    "low": 1e-8 if idx == 20 else 1e305,
                    "close": 1e305,
                    "volume": 2000.0,
                }
            )
            p_ok = 100.0 + idx * 0.5
            rows.append(
                {
                    "stock_id": "2454",
                    "date": d.isoformat(),
                    "open": p_ok,
                    "high": p_ok + 1.0,
                    "low": p_ok - 1.0,
                    "close": p_ok,
                    "volume": 2000.0,
                }
            )
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", RuntimeWarning)
            feats, _ = build_kline_features(pd.DataFrame(rows))
            ctx = build_kline_context(feats)
            stock_idx_2330 = ctx.unique_stocks.index("2330")
            pos_2330 = int(np.flatnonzero(ctx.stock_codes == stock_idx_2330)[40])
            sig_mask = np.zeros(ctx.n_rows, dtype=bool)
            sig_mask[pos_2330] = True
            bundle = simulate_grid_trades(
                ctx,
                sig_mask,
                config_id="cfg_ext",
                coord=(0,),
                direction="long",
                primary_horizon=5,
                exit_policy="bracket_trailing",
                stop_pct=8.0,
                target_pct=15.0,
                cooldown_days=0,
            )
            bm_summary, bm_daily = compute_equal_weight_benchmark_from_ctx(ctx, horizons=(1, 5))
        self.assertEqual(len(w_rec), 0)
        self.assertEqual(int(bundle.net_returns.size), 0)
        self.assertGreater(bundle.skipped_counts["invalid_entry"], 0)
        avg_5d = bm_summary["horizons"]["5d"]["avg_return_pct"]
        self.assertIsNotNone(avg_5d)
        self.assertTrue(math.isfinite(avg_5d))
        d19 = days[19].isoformat()
        self.assertIn(d19, bm_daily[5])
        self.assertGreater(bm_daily[5][d19], 0.0)
        self.assertLess(bm_daily[5][d19], 10.0)
        assert_all_finite(self, bm_summary, path="bm_summary")
        assert_all_finite(self, bm_daily, path="bm_daily")

        # Full calibration with overflowing + healthy -5% ex-div events and text/Inf fundamentals with include_screeners=True
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="i3_2.db")
            cdays = _trading_days(date(2024, 1, 2), 90)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','TSMC','Semi'),('2317','HonHai','Elec')"
                )
                for idx, d in enumerate(cdays):
                    p1 = 1.0 if idx == 49 else (1e308 if idx == 50 else 100.0 + idx * 0.1)
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2330", p1, p1, p1, p1, 2000),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research(stock_id, date, adj_close, dividend, split_ratio) VALUES (?,?,?,?,?)",
                        ("2330", d.isoformat(), p1, 5.0 if idx == 50 else 0.0, 1.0),
                    )
                    p2 = 100.0 if idx < 50 else 95.0
                    conn.execute(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                        (d.isoformat(), "2317", p2, p2, p2, p2, 2000),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research(stock_id, date, adj_close, dividend, split_ratio) VALUES (?,?,?,?,?)",
                        ("2317", d.isoformat(), 95.0, 5.0 if idx == 50 else 0.0, 1.0),
                    )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot(stock_id, date, issued_common_shares, diluted_shares, source_name, source_url, updated_at) VALUES "
                    "('2330','2024-01-01',1000000,1000000,'test','https://example.test','2024-01-01T00:00:00Z'),"
                    "('2317','2024-01-01',1000000,1000000,'test','https://example.test','2024-01-01T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps(stock_id, date, eps_basic, year, quarter) VALUES "
                    "('2330','2024-03-31','bad_eps',2024,1),"
                    "('2317','2024-03-31',9e999,2024,1)"
                )
                conn.execute(
                    "INSERT INTO monthly_revenue(stock_id, date, revenue, yoy_pct, revenue_year, revenue_month) VALUES "
                    "('2330','2024-03-10','N/A','N/A',2024,2),"
                    "('2317','2024-03-10','N/A','N/A',2024,2)"
                )
                conn.commit()
            with warnings.catch_warnings(record=True) as w_cal:
                warnings.simplefilter("always", RuntimeWarning)
                report = run_walk_forward_calibration(
                    db_path,
                    families=["breakout"],
                    include_candidates=False,
                    include_screeners=True,
                    include_adjusted=True,
                )
            self.assertEqual(len(w_cal), 0)
            ex_sum = report["ex_dividend_sensitivity"]["ex_dividend_gap_summary"]
            self.assertEqual(ex_sum["evaluated_dividend_events"], 1)
            self.assertEqual(ex_sum["avg_raw_overnight_gap_pct"], -5.0)
            val_scr = report["screener_calibration"]["valuation_engine"]
            self.assertEqual(val_scr["status"], "unavailable")
            self.assertEqual(val_scr["evaluated_trading_days"], 0)
            assert_all_finite(self, report, path="calibration_report")
            json.dumps(report, allow_nan=False)

    def test_t5_c2_i3_3_sqlite_type_affinity_across_oci_and_export(self) -> None:
        """GAP-C2-I3-3: oci_shadow_acceptance, oci_bootstrap_contract, and export_static_api reject text/Inf OHLCV."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="i3_3.db")
            session = "2026-04-15"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('8358','Co1','Semi'),('2330','TSMC','Semi'),('2317','HonHai','Elec')")
                # 8358 has valid bar; 2330 has text 'N/A'; 2317 has +Inf
                conn.execute(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES "
                    "(?, '8358', 100.0, 105.0, 99.0, 104.0, 1000),"
                    "(?, '2330', 'N/A', 'N/A', 'N/A', 'N/A', 'N/A'),"
                    "(?, '2317', 1e999, 1e999, 1e999, 1e999, 1e999)",
                    (session, session, session),
                )
                conn.commit()

            counts = oci_shadow_acceptance.load_authority_session_counts(db_path, [session])
            self.assertEqual(counts.get(session), 1)

            engine = create_engine(f"sqlite:///{db_path}")
            with Session(engine) as db:
                self.assertEqual(all_market_stock_ids(db), ["8358"])

            manifest = {"production_freshness": {"ok": True, "target_date": session}}
            # With minimum_stock_count=1, 8358 passes; with minimum_stock_count=2, text/Inf rows must NOT inflate count!
            ok_res = oci_bootstrap_contract.validate_database_manifest_contract(
                db_path, manifest, minimum_stock_count=1, required_stock_id="8358"
            )
            self.assertEqual(ok_res["target_kline_stock_count"], 1)
            with self.assertRaises(RuntimeError):
                oci_bootstrap_contract.validate_database_manifest_contract(
                    db_path, manifest, minimum_stock_count=2, required_stock_id="8358"
                )
            # Required stock check itself must reject text 'N/A' (2330) and +Inf (2317) rows
            for bad_req_sid in ("2330", "2317"):
                with self.assertRaises(RuntimeError):
                    oci_bootstrap_contract.validate_database_manifest_contract(
                        db_path, manifest, minimum_stock_count=1, required_stock_id=bad_req_sid
                    )

    def test_t5_c2_i3_4_oci_pipeline_site_contract_hardening(self) -> None:
        """GAP-C2-I3-4 (VIOL-1): validate_site_directory rejects 0/0 dividend, bad 8358 volume, non-list urls/bars/items, and non-dict availability/freshness."""
        session = "2026-04-15"
        with tempfile.TemporaryDirectory() as tmp:
            site, manifest = _build_valid_oci_site_dir(Path(tmp), session=session)
            # Baseline passes
            res = oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            self.assertEqual(res["exported_stock_count"], 1800)

            # 1) 0/0 dividend coverage must fail
            tk_path = site / "static-api" / "etf_toolkit.json"
            tk_orig = tk_path.read_text(encoding="utf-8")
            tk_bad = json.loads(tk_orig)
            tk_bad["availability"]["dividend_covered_etf_count"] = 0
            tk_bad["availability"]["dividend_tracked_etf_count"] = 0
            tk_path.write_text(json.dumps(tk_bad), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            tk_path.write_text(tk_orig, encoding="utf-8")

            # 2) Zero / negative / missing volume on 8358 daily K-line must fail
            k_path = site / "static-api" / "k_8358_D.json"
            k_orig = k_path.read_text(encoding="utf-8")
            for bad_vol in (0, -100, None, True, "bad"):
                k_bad = json.loads(k_orig)
                k_bad["bars"][-1]["volume"] = bad_vol
                k_path.write_text(json.dumps(k_bad), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            k_path.write_text(k_orig, encoding="utf-8")

            # 3) Non-dict production_freshness must raise RuntimeError (not AttributeError)
            m_path = site / "static-api" / "_manifest.json"
            m_orig = m_path.read_text(encoding="utf-8")
            m_bad = json.loads(m_orig)
            m_bad["production_freshness"] = ["not", "a", "dict"]
            m_path.write_text(json.dumps(m_bad), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            m_path.write_text(m_orig, encoding="utf-8")

            # 4) Non-list manifest urls (VIOL-1) must raise RuntimeError, NOT TypeError
            for bad_urls in (123, True):
                m_bad_urls = json.loads(m_orig)
                m_bad_urls["urls"] = bad_urls
                m_path.write_text(json.dumps(m_bad_urls), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            m_path.write_text(m_orig, encoding="utf-8")

            # 5) Non-list 8358 bars must raise RuntimeError, NOT TypeError
            k_bad_bars = json.loads(k_orig)
            k_bad_bars["bars"] = 123
            k_path.write_text(json.dumps(k_bad_bars), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            k_path.write_text(k_orig, encoding="utf-8")

            # 6) Non-list ETF recommendations items (int, str, dict) must raise RuntimeError, NOT TypeError or pass
            rec_path = site / "static-api" / "etf_recs.json"
            rec_orig = rec_path.read_text(encoding="utf-8")
            for bad_items in (123, "x" * 25, {f"k{i}": i for i in range(20)}):
                rec_bad = json.loads(rec_orig)
                rec_bad["items"] = bad_items
                rec_path.write_text(json.dumps(rec_bad), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            rec_path.write_text(rec_orig, encoding="utf-8")

            # 7) Non-dict ETF toolkit availability must raise RuntimeError, NOT AttributeError
            tk_bad_avail = json.loads(tk_orig)
            tk_bad_avail["availability"] = ["ready"]
            tk_path.write_text(json.dumps(tk_bad_avail), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            tk_path.write_text(tk_orig, encoding="utf-8")

            # 8) Clean restored baseline still PASSES
            res_after = oci_pipeline.validate_site_directory(site, expected_session=session, deployment_kind="full")
            self.assertEqual(res_after["exported_stock_count"], 1800)

    def test_t5_c2_i3_5_shadow_acceptance_strict_json_pipeline_runs(self) -> None:
        """GAP-C2-I3-5: load_pipeline_runs, load_backup_evidence, and audit_writer_health fail closed on NaN/Infinity/bool/malformed types."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_db = root / "pipeline_state.db"
            with closing(sqlite3.connect(state_db)) as conn:
                conn.execute(
                    """
                    CREATE TABLE pipeline_runs (
                        run_id TEXT, stage TEXT, started_at TEXT, finished_at TEXT,
                        status TEXT, database_promoted INTEGER, site_promoted INTEGER,
                        publish_target TEXT, report_json TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO pipeline_runs VALUES "
                    "('r_ok','full','2026-04-15T10:00:00Z','2026-04-15T10:10:00Z','success',1,1,'shadow',?),"
                    "('r_nan','full','2026-04-15T10:15:00Z','2026-04-15T10:25:00Z','success',1,1,'shadow',?),"
                    "('r_inf','full','2026-04-15T10:30:00Z','2026-04-15T10:40:00Z','success',1,1,'shadow',?)",
                    (
                        '{"status":"success","elapsed_seconds":12.5}',
                        '{"status":"success","elapsed_seconds":NaN}',
                        '{"status":"success","elapsed_seconds":Infinity}',
                    ),
                )
                conn.commit()
            records = oci_shadow_acceptance.load_pipeline_runs(state_db)
            by_id = {r["run_id"]: r for r in records}
            self.assertEqual(len(by_id), 3)
            self.assertIsNone(by_id["r_ok"]["malformed"])
            self.assertEqual(by_id["r_ok"]["report"]["elapsed_seconds"], 12.5)
            self.assertIsNotNone(by_id["r_nan"]["malformed"])
            self.assertEqual(by_id["r_nan"]["report"], {})
            self.assertIsNotNone(by_id["r_inf"]["malformed"])
            self.assertEqual(by_id["r_inf"]["report"], {})

            # Public load_backup_evidence: schema_version=1 passes, then schema_version=True raises RuntimeError
            bv_dir = root / "state" / "backup-verifications"
            bv_dir.mkdir(parents=True, exist_ok=True)
            rel = "20260416T013000Z"
            ev_payload = {
                "backup_release": rel,
                "evidence_commit_state": "awaiting_guard",
                "evidence_committed_at": "2026-04-16T01:31:00Z",
            }
            ev_raw = json.dumps(ev_payload).encode("utf-8")
            (bv_dir / f"{rel}.json").write_bytes(ev_raw)
            (root / "state" / "last-backup-verify.json").write_bytes(ev_raw)
            marker = {
                "schema_version": 1,
                "guard_state": "passed",
                "backup_release_name": rel,
                "evidence_sha256": hashlib.sha256(ev_raw).hexdigest(),
                "started_at": "2026-04-16T01:30:00Z",
                "guarded_at": "2026-04-16T01:32:00Z",
                "elapsed_seconds": 120.0,
                "resource_usage": {},
            }
            commit_path = bv_dir / f"{rel}.commit"
            commit_path.write_text(json.dumps(marker), encoding="utf-8")
            reports, latest = oci_shadow_acceptance.load_backup_evidence(root)
            self.assertEqual(len(reports), 1)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["evidence_commit_state"], "committed")

            marker["schema_version"] = True
            commit_path.write_text(json.dumps(marker), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_shadow_acceptance.load_backup_evidence(root)

            # Public audit_writer_health: non-dict/non-list nested fields fail closed with errors, 0 AttributeError/TypeError
            policy = {
                "expected_ocpus": 1,
                "expected_memory_gb": 6,
                "max_memory_peak_ratio": 0.90,
                "max_swap_peak_bytes": 1024**3,
                "minimum_free_gb": 8.0,
                "minimum_stock_count": 1800,
                "max_lock_wait_seconds": 600.0,
                "max_full_seconds": 3600.0,
                "shadow_url": "https://shadow.example",
            }
            malformed_run = {
                "run_id": "full-malformed",
                "stage": "full",
                "target": "2026-04-15",
                "started_at": "2026-04-15T10:00:00Z",
                "finished_at": "2026-04-15T10:10:00Z",
                "status": "success",
                "database_promoted": True,
                "site_promoted": True,
                "publish_target": "shadow",
                "malformed": None,
                "column_mismatches": [],
                "report": {
                    "resource_usage": [1, 2],
                    "storage_before": "bad",
                    "storage_after": 123,
                    "site_contract": [],
                    "smoke": "bad",
                    "browser_smoke": {"ok": True, "checked_routes": 123},
                    "manifest_evidence": {"production_freshness": "bad", "quality": [], "export": 42},
                },
            }
            audit = oci_shadow_acceptance.audit_writer_health(
                [malformed_run],
                sessions=["2026-04-15"],
                observation_start="2026-04-15",
                now=datetime(2026, 4, 15, 15, 0, tzinfo=timezone.utc),
                policy=policy,
            )
            self.assertGreaterEqual(len(audit["errors_by_session"]["2026-04-15"]), 1)

    def test_t5_c2_i3_6_export_static_api_gates_and_quarantine_agreement(self) -> None:
        """GAP-C2-I3-6 (ADV-2): mainforce/etf gates, record(), 3-way quarantine agreement, and non-dict element guards."""
        # Positive controls for require_current_mainforce_run & require_current_etf_toolkit_run
        ok_mf = require_current_mainforce_run(
            {"mainforce": {"latest": {"stocks_requested": 1800}}},
            refresh_mode="daily",
            skip_refresh=False,
        )
        self.assertEqual(ok_mf["stocks_requested"], 1800)

        ok_etf = require_current_etf_toolkit_run(
            {
                "etf": {
                    "status": "success",
                    "tracked_etf_count": 20,
                    "price_history": {"coverage_ok": True},
                    "dividend_calendar": {"status": "success", "covered_etfs": 20},
                }
            },
            refresh_mode="daily",
            skip_refresh=False,
        )
        self.assertEqual(ok_etf["tracked_etf_count"], 20)

        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                {"mainforce": {"latest": {"stocks_requested": True}}},
                refresh_mode="daily",
                skip_refresh=False,
            )
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                {"mainforce": {"latest": {"stocks_requested": "abc"}}},
                refresh_mode="daily",
                skip_refresh=False,
            )
        with self.assertRaises(RuntimeError):
            require_current_etf_toolkit_run(
                {
                    "etf": {
                        "status": "success",
                        "tracked_etf_count": True,
                        "price_history": {"coverage_ok": True},
                        "dividend_calendar": {"status": "success", "covered_etfs": True},
                    }
                },
                refresh_mode="daily",
                skip_refresh=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            exp = StaticApiExporter(Path(tmp))
            exp.record("/api/stocks/2330/kline?limit=360&tf=D", {"count": True, "bars": [{"date": "2026-04-15"}]})
            self.assertTrue(exp.urls[-1].get("empty"))
            exp.record("/api/stocks/2330/kline?limit=200&tf=W", {"count": "bad", "bars": [{"date": "2026-04-15"}]})
            self.assertTrue(exp.urls[-1].get("empty"))
            exp.record("/api/stocks/2330/kline?limit=120&tf=M", {"count": 1, "bars": [{"date": "2026-04-15"}]})
            self.assertFalse(exp.urls[-1].get("empty"))

        # Quarantine mismatch checks
        payload = build_synthetic_large_strategy_lab_payload(stock_count=120)
        stock_ids = [str(item["stock_id"]) for item in payload["stock_decisions"]]
        validate_strategy_lab_payload(payload, len(stock_ids), stock_ids)

        tampered = json.loads(json.dumps(payload))
        tampered["stock_decisions"][0]["research_quality"] = {"status": "quarantined"}
        tampered["stock_decisions"][0]["market_view"]["quality_status"] = "normal"
        tampered["stock_decisions"][0]["decision"] = "buy_on_confirmation"
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(tampered, len(stock_ids), stock_ids)

        # 3-way quarantine contradiction (ADV-2): rq="clean" & view.quality_status="clean" vs market_view.quality="quarantined"
        tampered_3way = json.loads(json.dumps(payload))
        tampered_3way["stock_decisions"][0]["research_quality"] = {"status": "clean"}
        tampered_3way["stock_decisions"][0]["market_view"]["quality_status"] = "clean"
        tampered_3way["stock_decisions"][0]["market_view"]["quality"] = {"status": "quarantined"}
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(tampered_3way, len(stock_ids), stock_ids)

        # Reverse 3-way contradiction: rq="quarantined" & view.quality_status="quarantined" vs market_view.quality="clean"
        tampered_3way_rev = json.loads(json.dumps(payload))
        d0 = tampered_3way_rev["stock_decisions"][0]
        d0["research_quality"] = {"status": "quarantined"}
        d0["market_view"]["quality_status"] = "quarantined"
        d0["market_view"]["quality"] = {"status": "clean"}
        d0["market_view"]["confidence"] = "low"
        d0["decision"] = "wait_for_signal"
        d0["is_active_signal"] = False
        d0["entry"] = {"range": []}
        d0["exit"] = {"stop": None, "targets": []}
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(tampered_3way_rev, len(stock_ids), stock_ids)

        # Non-list / non-dict nested element guards must raise RuntimeError, NOT AttributeError/TypeError
        bad_shape = json.loads(json.dumps(payload))
        bad_shape["variants"] = "not-a-list"
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_shape, len(stock_ids), stock_ids)

        bad_v_elem = json.loads(json.dumps(payload))
        bad_v_elem["variants"] = [None]
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_v_elem, len(stock_ids), stock_ids)

        bad_d_elem = json.loads(json.dumps(payload))
        bad_d_elem["stock_decisions"] = [None]
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_d_elem, len(stock_ids), stock_ids)

        bad_mv = json.loads(json.dumps(payload))
        bad_mv["stock_decisions"][0]["market_view"] = [1]
        with self.assertRaises(RuntimeError):
            validate_strategy_lab_payload(bad_mv, len(stock_ids), stock_ids)

    def test_t5_c2_i3_7_frontend_and_scheduler_hardening_via_node_esm(self) -> None:
        """GAP-C2-I3-7: Verify scheduler calendar/ref & frontend chart/evidence/apiCache/StrategyLab invariants via Node ESM."""
        sched_path = (REPO_ROOT / "ops/cloudflare-scheduler/src/index.js").as_uri()
        chart_path = (REPO_ROOT / "frontend/src/models/chartModel.js").as_uri()
        ev_path = (REPO_ROOT / "frontend/src/models/strategyEvidenceModel.js").as_uri()
        cache_path = (REPO_ROOT / "frontend/src/stores/apiCache.js").as_uri()
        code = f"""
        import {{ parseTwseDateIso, handleScheduled }} from {json.dumps(sched_path)};
        import {{ normalizeChartBars, isStrategyDecisionExecutable }} from {json.dumps(chart_path)};
        import {{ hasExecutableTradePlan }} from {json.dumps(ev_path)};
        import {{ fetchJson }} from {json.dumps(cache_path)};

        let dispatchedRef = null;
        const fakeFetch = async (url, init) => {{
          if (String(url).startsWith("https://api.github.com/")) {{
            dispatchedRef = JSON.parse(init.body).ref;
            return new Response(null, {{ status: 204 }});
          }}
          return new Response(JSON.stringify([]), {{ status: 200, headers: {{ "Content-Type": "application/json" }} }});
        }};
        const schedRes = await handleScheduled(
          {{ cron: "30 1 * * 6" }},
          {{ GITHUB_OWNER: "o", GITHUB_REPO: "r", GITHUB_REF: "   ", GITHUB_TOKEN: "t" }},
          {{ fetchImpl: fakeFetch, now: new Date("2026-08-15T01:30:00Z") }}
        );

        const barsRes = normalizeChartBars([
          {{ date: "2026-08-18", open: -1, high: 2, low: -2, close: 1, volume: 100 }},
          {{ date: "2026-08-19", open: 100, high: 95, low: 105, close: 100, volume: 100 }},
          {{ date: "2026-08-20", open: 100, high: 105, low: 98, close: 102, volume: -50 }},
          {{ date: "2026-08-21", open: 100, high: 99, low: 95, close: 98, volume: 500 }},
          {{ date: "2026-08-22", open: 100, high: 105, low: 98, close: 102, volume: 500 }},
          {{ date: "2026-08-23", open: 100, high: 104, low: 99, close: 102, volume: 0 }},
        ]);

        const vetoedDecision = {{
          is_active_signal: true,
          decision: "buy_on_confirmation",
          final_decision: "wait_integrated_confirmation",
          evidence_gate: {{ actionable: true }},
          entry: {{ range: [100, 105] }},
        }};
        const executableDecision = {{
          is_active_signal: true,
          decision: "buy_on_confirmation",
          final_decision: "buy_on_confirmation",
          evidence_gate: {{ actionable: true }},
          entry: {{ range: [100, 105] }},
        }};

        const origFetch = globalThis.fetch;
        let nullErrMsg = null;
        let nullErrStatus = null;
        let detailErrMsg = null;
        let detailErrStatus = null;
        try {{
          globalThis.fetch = async () => new Response("null", {{ status: 503, headers: {{ "Content-Type": "application/json" }} }});
          try {{
            await fetchJson("/api/test-null-err");
          }} catch (e) {{
            nullErrMsg = e.message;
            nullErrStatus = e.status;
          }}
          globalThis.fetch = async () =>
            new Response(JSON.stringify({{ detail: "backend_oops" }}), {{
              status: 500,
              headers: {{ "Content-Type": "application/json" }},
            }});
          try {{
            await fetchJson("/api/test-detail-err");
          }} catch (e) {{
            detailErrMsg = e.message;
            detailErrStatus = e.status;
          }}
        }} finally {{
          globalThis.fetch = origFetch;
        }}

        console.log(JSON.stringify({{
          badRoc: parseTwseDateIso("1150230"),
          badIso: parseTwseDateIso("2026-13-45"),
          badLeap: parseTwseDateIso("2026-02-29"),
          goodLeap: parseTwseDateIso("2024-02-29"),
          goodRocLeap: parseTwseDateIso("1130229"),
          schedRef: schedRes.ref,
          dispatchedRef,
          validCandleTimes: barsRes.candles.map((c) => c.time),
          validVolumes: barsRes.volumes.map((v) => v.value),
          chartExecVetoed: isStrategyDecisionExecutable(vetoedDecision),
          evExecVetoed: hasExecutableTradePlan(vetoedDecision),
          chartExecOk: isStrategyDecisionExecutable(executableDecision),
          evExecOk: hasExecutableTradePlan(executableDecision),
          nullErrMsg,
          nullErrStatus,
          detailErrMsg,
          detailErrStatus,
        }}));
        """
        proc = run_node_eval(code)
        self.assertEqual(proc.returncode, 0, f"node eval failed: {proc.stderr}")
        out = json.loads(proc.stdout.strip())
        self.assertIsNone(out["badRoc"])
        self.assertIsNone(out["badIso"])
        self.assertIsNone(out["badLeap"])
        self.assertEqual(out["goodLeap"], "2024-02-29")
        self.assertEqual(out["goodRocLeap"], "2024-02-29")
        self.assertEqual(out["schedRef"], "main")
        self.assertEqual(out["dispatchedRef"], "main")
        self.assertEqual(out["validCandleTimes"], ["2026-08-22", "2026-08-23"])
        self.assertEqual(out["validVolumes"], [500, 0])
        self.assertFalse(out["chartExecVetoed"])
        self.assertFalse(out["evExecVetoed"])
        self.assertTrue(out["chartExecOk"])
        self.assertTrue(out["evExecOk"])
        self.assertEqual(out["nullErrMsg"], "HTTP 503")
        self.assertEqual(out["nullErrStatus"], 503)
        self.assertEqual(out["detailErrMsg"], "backend_oops")
        self.assertEqual(out["detailErrStatus"], 500)

        # Verify StrategyLab.vue trims and filters blank stock_id in filteredUniqueStockCount specifically
        sl_lines = (REPO_ROOT / "frontend/src/views/StrategyLab.vue").read_text(encoding="utf-8").splitlines()
        idx_line = next(i for i, ln in enumerate(sl_lines) if "const filteredUniqueStockCount" in ln)
        snippet = "\n".join(sl_lines[idx_line : idx_line + 3])
        self.assertIn('String(s?.stock_id || "").trim()).filter(Boolean)', snippet)


if __name__ == "__main__":
    unittest.main()
