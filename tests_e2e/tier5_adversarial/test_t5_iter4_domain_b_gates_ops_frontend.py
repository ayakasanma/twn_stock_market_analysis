"""Tier 5 Iteration 4 Adversarial E2E Tests — Domain B Gates, Ops, Optimizer & Frontend (GAP-C4-B01..B05).

Strictly opaque-box: imports and invokes ONLY documented public interfaces, CLIs, and Node ESM exports.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.etf_holdings_loader import stock_etf_exposure
from backend.services.strategy_optimizer import (
    benjamini_hochberg_qvalues,
    bonferroni_t_threshold,
    build_kline_context,
    compute_industry_relative_strength,
    compute_plateau_stability,
    deflated_sharpe_probability,
    evaluate_promotion_gate,
    run_walk_forward_calibration,
)
from scripts.export_static_api import (
    preload_etf_exposure_by_stock,
    require_current_etf_toolkit_run,
    require_current_mainforce_run,
)
from scripts.fetch_research_dataset import sanitize_adjusted_row
from scripts.ops import oci_bootstrap_contract, oci_pipeline, oci_shadow_acceptance
from scripts.ops.restore_authority_bundle import (
    BundleError,
    restore_bundle,
    safe_extract_site,
    validate_authority_metadata,
    validate_site_skeleton,
)
from tests_e2e.helpers.contracts import REPO_ROOT, assert_all_finite, run_node_eval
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


class TestTier5Iter4DomainBGatesOpsFrontend(unittest.TestCase):
    def test_t5_c4_b01_static_preload_etf_exposure_parity_on_corrupt_and_extreme_rows(self) -> None:
        """GAP-C4-B01: preload_etf_exposure_by_stock matches stock_etf_exposure 1-to-1 on text, Inf, and 1e308 sum overflow."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_b01_etf.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO etf_basic(etf_id,name,issuer,is_active,is_domestic) VALUES (?,?,?,1,1)",
                    [
                        ("0050", "TW50", "Yuanta"),
                        ("0056", "HighDiv", "Yuanta"),
                        ("00878", "ESG", "Cathay"),
                    ],
                )
                conn.executemany(
                    "INSERT INTO etf_holdings(date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,?,?,?,?,?)",
                    [
                        # Stock 2330: corrupt text prev/cur
                        ("2026-04-09", "0050", "2330", "TSMC", 5.0, "bad_prev"),
                        ("2026-04-10", "0050", "2330", "TSMC", "bad_wt", "bad_cur"),
                        # Stock 2317: Inf cur & weight with valid prev
                        ("2026-04-09", "0050", "2317", "HonHai", 4.0, 1000.0),
                        ("2026-04-10", "0050", "2317", "HonHai", 9e999, 9e999),
                        # Stock 2454: two ETFs each +1e308 change -> sum overflows to inf -> net_change_shares=None
                        ("2026-04-09", "0050", "2454", "MTK", 5.0, 0.0),
                        ("2026-04-10", "0050", "2454", "MTK", 5.0, 1e308),
                        ("2026-04-09", "0056", "2454", "MTK", 5.0, 0.0),
                        ("2026-04-10", "0056", "2454", "MTK", 5.0, 1e308),
                        # Positive control stock 2881: clean normal data with equal weights across 00878/0056
                        ("2026-04-09", "00878", "2881", "Fubon", 3.0, 1000.0),
                        ("2026-04-10", "00878", "2881", "Fubon", 3.0, 1500.0),
                        ("2026-04-09", "0056", "2881", "Fubon", 3.0, 2000.0),
                        ("2026-04-10", "0056", "2881", "Fubon", 3.0, 2200.0),
                    ],
                )
                conn.commit()
            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    preloaded = preload_etf_exposure_by_stock(db)
                    self.assertIsNotNone(preloaded)
                    _assert_strict_json(self, preloaded, "preload_etf_exposure_by_stock")
                    for sid in ("2330", "2317", "2454", "2881"):
                        live = stock_etf_exposure(db, sid)
                        self.assertEqual(preloaded[sid], live, f"parity mismatch for {sid}")
                    self.assertEqual(preloaded["2330"]["net_change_shares"], 0)
                    self.assertEqual(preloaded["2317"]["net_change_shares"], -1000)
                    self.assertIsNone(preloaded["2454"]["net_change_shares"])
                    self.assertEqual(preloaded["2454"]["total_weight_pct"], 10.0)
                    # Deterministic (-weight_pct, etf_id) ordering on 2881
                    self.assertEqual([it["etf_id"] for it in preloaded["2881"]["items"]], ["0056", "00878"])
                    self.assertEqual(preloaded["2881"]["net_change_shares"], 700)
            finally:
                eng.dispose()

    def test_t5_c4_b02_restore_authority_bundle_strict_json_counts_tar_and_missing_dir(self) -> None:
        """GAP-C4-B02: restore_authority_bundle rejects NaN JSON, bool/null/float/empty manifest counts, corrupt tar, and missing bundle with BundleError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Missing bundle -> BundleError (never FileNotFoundError)
            with self.assertRaises(BundleError):
                restore_bundle(root / "missing-bundle", root / "db.sqlite", root / "site")

            # 2) authority.json with NaN -> BundleError
            auth_bad = root / "authority_nan.json"
            auth_bad.write_text(
                '{"created_at":"2026-04-15T00:00:00Z","git_sha":"'
                + "a" * 40
                + '","run_id":"1","run_attempt":"1","database_cache_key":"static-market-db-1","site_cache_key":"static-pages-dist-1","extra":NaN}',
                encoding="utf-8",
            )
            with self.assertRaises(BundleError):
                validate_authority_metadata(auth_bad)
            # Positive control: valid authority.json
            auth_ok = root / "authority_ok.json"
            auth_ok.write_text(
                json.dumps(
                    {
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "git_sha": "a" * 40,
                        "run_id": "123",
                        "run_attempt": "1",
                        "database_cache_key": "static-market-db-1",
                        "site_cache_key": "static-pages-dist-1",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(validate_authority_metadata(auth_ok)["run_id"], "123")

            # 3) validate_site_skeleton rejects bool, null, float, empty urls, non-dict, NaN
            site = root / "site_skel"
            (site / "static-api").mkdir(parents=True)
            (site / "index.html").write_text("ok", encoding="utf-8")
            bad_manifests = [
                json.dumps({"exported_stock_count": 1800, "count": False, "urls": []}),
                json.dumps({"exported_stock_count": 1800, "count": None, "urls": []}),
                json.dumps({"exported_stock_count": 1800, "count": True, "urls": [{}]}),
                json.dumps({"exported_stock_count": 1800.9, "count": 1.9, "urls": [{}]}),
                json.dumps({"exported_stock_count": 1800, "count": 0, "urls": []}),
                "[]",
                "null",
                "123",
                '{"exported_stock_count": 1800, "count": 1, "urls": [{}], "extra": NaN}',
            ]
            for raw_m in bad_manifests:
                (site / "static-api" / "_manifest.json").write_text(raw_m, encoding="utf-8")
                with self.assertRaises(BundleError):
                    validate_site_skeleton(site)
            # Positive control
            (site / "static-api" / "_manifest.json").write_text(
                json.dumps({"exported_stock_count": 1800, "count": 1, "urls": [{}]}),
                encoding="utf-8",
            )
            self.assertEqual(validate_site_skeleton(site)["manifest_url_count"], 1)

            # 4) safe_extract_site: corrupt tar -> BundleError; child-before-parent dir -> clean extraction
            bad_tar = root / "corrupt.tar"
            bad_tar.write_bytes(b"not-a-valid-tar-header" * 100)
            with self.assertRaises(BundleError):
                safe_extract_site(bad_tar, root / "out_corrupt")

            child_first_tar = root / "child_first.tar"
            with tarfile.open(child_first_tar, "w") as handle:
                content = b'{"ok":true}'
                f_info = tarfile.TarInfo("static-api/_manifest.json")
                f_info.size = len(content)
                handle.addfile(f_info, io.BytesIO(content))
                d_info = tarfile.TarInfo("static-api")
                d_info.type = tarfile.DIRTYPE
                handle.addfile(d_info)
            cnt, total_b = safe_extract_site(child_first_tar, root / "out_child_first")
            self.assertEqual(cnt, 1)
            self.assertEqual(total_b, len(content))

    def test_t5_c4_b03_ops_and_export_gates_reject_truthy_strings_text_bools_week_dates_and_symlinks(self) -> None:
        """GAP-C4-B03: export_static_api, oci_bootstrap_contract, oci_pipeline, and oci_shadow_acceptance public APIs reject truthy strings, week dates, and symlinks."""
        # 1) export_static_api.require_current_mainforce_run rejects "false" strings
        good_fresh = {
            "ok": True,
            "target_date": "2026-04-15",
            "market": {"ok": True},
            "mainforce": {"ok": True},
        }
        good_refresh = {
            "mainforce": {"latest": {"reused_verified_snapshot": True, "verified_target_date": "2026-04-15"}},
            "production_preflight": good_fresh,
            "mainforce_reuse_check": good_fresh,
        }
        self.assertIsNotNone(
            require_current_mainforce_run(good_refresh, refresh_mode="daily", skip_refresh=False, final_freshness=good_fresh)
        )
        bad_refresh_reuse = {
            **good_refresh,
            "mainforce": {"latest": {"reused_verified_snapshot": "false", "verified_target_date": "2026-04-15"}},
        }
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(bad_refresh_reuse, refresh_mode="daily", skip_refresh=False, final_freshness=good_fresh)
        bad_fresh_ok = {**good_fresh, "ok": "false"}
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(good_refresh, refresh_mode="daily", skip_refresh=False, final_freshness=bad_fresh_ok)

        # 2) export_static_api.require_current_etf_toolkit_run rejects coverage_ok="false"
        good_etf = {
            "etf": {
                "status": "success",
                "tracked_etf_count": 20,
                "price_history": {"coverage_ok": True},
                "dividend_calendar": {"status": "success", "covered_etfs": 20},
            }
        }
        self.assertIsNotNone(require_current_etf_toolkit_run(good_etf, refresh_mode="daily", skip_refresh=False))
        bad_etf = {
            "etf": {
                **good_etf["etf"],
                "price_history": {"coverage_ok": "false"},
            }
        }
        with self.assertRaises(RuntimeError):
            require_current_etf_toolkit_run(bad_etf, refresh_mode="daily", skip_refresh=False)

        # 3) oci_bootstrap_contract.site_authority_target rejects week/compact dates, accepts strict YYYY-MM-DD
        self.assertEqual(
            oci_bootstrap_contract.site_authority_target({"production_freshness": {"target_date": "2026-04-15"}}),
            "2026-04-15",
        )
        for bad_t in ("2026-W16-3", "20260415"):
            with self.assertRaises(RuntimeError):
                oci_bootstrap_contract.site_authority_target({"production_freshness": {"target_date": bad_t}})

        # 4) oci_shadow_acceptance.load_pipeline_runs rejects SQLite TEXT "false"
        with tempfile.TemporaryDirectory() as tmp:
            ops_db = Path(tmp) / "ops.db"
            with closing(sqlite3.connect(ops_db)) as conn:
                conn.execute(
                    "CREATE TABLE pipeline_runs (run_id TEXT, stage TEXT, started_at TEXT, finished_at TEXT, "
                    "status TEXT, database_promoted INTEGER, site_promoted INTEGER, publish_target TEXT, report_json TEXT)"
                )
                conn.execute(
                    "INSERT INTO pipeline_runs VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        "r-bad",
                        "mainforce",
                        "2026-04-15T10:00:00+00:00",
                        "2026-04-15T10:05:00+00:00",
                        "success",
                        "false",
                        "false",
                        "shadow",
                        json.dumps(
                            {
                                "database_promoted": "false",
                                "site_promoted": "false",
                                "expected_session": "2026-W16-3",
                            }
                        ),
                    ),
                )
                conn.execute(
                    "INSERT INTO pipeline_runs VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        "r-ok",
                        "mainforce",
                        "2026-04-15T11:00:00+00:00",
                        "2026-04-15T11:05:00+00:00",
                        "success",
                        1,
                        0,
                        "shadow",
                        json.dumps(
                            {
                                "database_promoted": True,
                                "site_promoted": False,
                                "expected_session": "2026-04-15",
                            }
                        ),
                    ),
                )
                conn.commit()
            loaded = {r["run_id"]: r for r in oci_shadow_acceptance.load_pipeline_runs(ops_db)}
            self.assertIs(loaded["r-bad"]["database_promoted"], False)
            self.assertIn("database_promoted", loaded["r-bad"]["column_mismatches"])
            self.assertTrue(loaded["r-bad"]["target_malformed"])
            # Positive control
            self.assertIs(loaded["r-ok"]["database_promoted"], True)
            self.assertEqual(loaded["r-ok"]["column_mismatches"], [])
            self.assertEqual(loaded["r-ok"]["target"], "2026-04-15")

            # 5) oci_pipeline.validate_site_directory rejects symlinked manifest asset inside static-api/
            site = Path(tmp) / "site_sym"
            sdir = site / "static-api"
            sdir.mkdir(parents=True)
            real_a = sdir / "health.json"
            real_a.write_text('{"ok":true}', encoding="utf-8")
            link_a = sdir / "link.json"
            link_a.symlink_to(real_a)
            manifest = {
                "exported_stock_count": 1800,
                "taiwan_asset_count": 7200,
                "global_asset_count": 0,
                "count": 1,
                "urls": [{"url": "/api/health", "file": "link.json", "source": "computed"}],
            }
            (sdir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                oci_pipeline.validate_site_directory(site, expected_session="2026-04-15", deployment_kind="full")

    def test_t5_c4_b04_strategy_optimizer_and_fetch_research_extreme_scale_gates_and_capital_sql(self) -> None:
        """GAP-C4-B04: strategy_optimizer extreme-scale gates/IRS/plateau/calibration & valuation_engine capital SQL affinity."""
        # 1) BH, Bonferroni, DSR, plateau, IRS, promotion gate via public APIs
        self.assertEqual(benjamini_hochberg_qvalues([10**400]), [1.0])
        self.assertEqual(benjamini_hochberg_qvalues([0.01], total_trials=10**400), [1.0])
        bonf = bonferroni_t_threshold(10**400)
        self.assertTrue(math.isfinite(bonf) and bonf > 40.0)
        dsr = deflated_sharpe_probability([0.5, 1.2, 0.3, 0.9, 0.4], total_trials=10**308)
        self.assertTrue(0.0 <= dsr <= 1.0 and math.isfinite(dsr))

        plat = compute_plateau_stability(
            {
                (0, 0): {"config_id": "c0", "sample_count": 40, "avg_net_return_pct": 1e308, "profit_factor": 2.0, "win_rate_pct": 100.0, "stress_pass": True},
                (1, 0): {"config_id": "c1", "sample_count": 40, "avg_net_return_pct": 1e308, "profit_factor": 2.0, "win_rate_pct": 100.0, "stress_pass": True},
                (0, 1): {"config_id": "c2", "sample_count": 40, "avg_net_return_pct": 1e308, "profit_factor": 2.0, "win_rate_pct": 100.0, "stress_pass": True},
            },
            (0, 0),
        )
        self.assertTrue(plat["is_stable_plateau"])
        self.assertAlmostEqual(plat["neighbor_avg_net_return_pct"], 1e308, delta=1e300)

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
        ctx_irs = build_kline_context(feat_irs)
        irs, _, _ = compute_industry_relative_strength(
            feat_irs, ctx_irs, {"2330": "Semi", "2317": "Semi", "2454": "Semi"}
        )
        self.assertEqual(float(irs[0]), 100.0)
        self.assertEqual(float(irs[1]), 100.0)
        self.assertEqual(float(irs[2]), -100.0)

        good_oos = {
            "status": "ready",
            "sample_count": 80,
            "years_tested": 3,
            "positive_years": 3,
            "exit_day_count": 40,
            "avg_net_return_pct": 1.0,
            "profit_factor": 1.5,
            "stress_pass": True,
            "excess_return_pct": 0.4,
        }
        dec_bad, reasons_bad = evaluate_promotion_gate(
            good_oos,
            baseline_metrics={"sample_count": "corrupt", "avg_net_return_pct": 10.0},
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.99,
            plateau_stability={"is_stable_plateau": True},
        )
        self.assertEqual(dec_bad, "retain_baseline")
        self.assertIn("does_not_beat_baseline", reasons_bad)

        # 2) fetch_research_dataset.sanitize_adjusted_row handles 10**400 without OverflowError
        self.assertIsNone(sanitize_adjusted_row("2330", "2025-05-05", 10**400))
        ok_adj = sanitize_adjusted_row("2330", "2025-05-05", 100.0, dividend=10**400, split_ratio=1.0)
        self.assertIsNotNone(ok_adj)
        self.assertEqual(ok_adj["dividend"], 0.0)

        # 3) run_walk_forward_calibration: valuation_engine screener rejects text/Inf stock_capital_snapshot -> unavailable
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c4_b04_opt.db")
            days = _trading_days(date(2024, 6, 3), 130)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,'Semi','twse')",
                    [("2330", "TSMC"), ("2317", "HonHai")],
                )
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    o_val = 1e-8 if idx == 120 else 1e305
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,1e305,1e305,1e305,2000)",
                        (di, o_val),
                    )
                    conn.execute(
                        "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES (?,'2317',100,101,99,100,2000)",
                        (di,),
                    )
                for m_idx in range(12):
                    conn.execute(
                        "INSERT INTO monthly_revenue(stock_id,date,revenue,yoy_pct,revenue_year,revenue_month) VALUES ('2330',?,500000,10.0,2024,?)",
                        (f"2024-{1 + m_idx:02d}-10", 1 + m_idx),
                    )
                conn.execute(
                    "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) "
                    "VALUES ('2330','2024-06-03','bad_shares',9e999,'mops','https://mops.test','2024-06-03')"
                )
                conn.commit()
            rep = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_market_view=True,
                include_screeners=True,
                include_candidates=False,
                include_adjusted=False,
            )
            _assert_strict_json(self, rep, "run_walk_forward_calibration")
            val_sc = rep["screener_calibration"]["valuation_engine"]
            self.assertEqual(val_sc["status"], "unavailable")
            self.assertEqual(val_sc["evaluated_trading_days"], 0)

    def test_t5_c4_b05_frontend_utils_and_valuation_model_gate_overflow_date_and_null_hardening(self) -> None:
        """GAP-C4-B05: Frontend ESM exports reject bool confidence, Infinity PE/bounds, NaN/impossible shiftIsoDate, and null stock entries."""
        script = f"""
import {{ isVerifiedMapStock }} from "file://{REPO_ROOT}/frontend/src/utils/industryMapFilter.js";
import {{ computeRowPe, computeTtmBounds }} from "file://{REPO_ROOT}/frontend/src/models/valuationModel.js";
import {{ shiftIsoDate }} from "file://{REPO_ROOT}/frontend/src/utils/intradayBoard.js";
import {{ searchStocks, resolveStock }} from "file://{REPO_ROOT}/frontend/src/utils/stockSearch.js";

const baseStock = {{
  source: "curated",
  review_status: "verified",
  sources: [{{ url: "https://example.com" }}],
}};
const result = {{
  boolConf: isVerifiedMapStock({{ ...baseStock, confidence: true }}),
  infConf: isVerifiedMapStock({{ ...baseStock, confidence: Infinity }}),
  validConf: isVerifiedMapStock({{ ...baseStock, confidence: 0.8 }}),
  infPe: computeRowPe({{ current_close: 1e308, annual_eps_est: 1e-10 }}),
  okPe: computeRowPe({{ current_close: 1000, annual_eps_est: 50 }}),
  infBounds: computeTtmBounds(1e308, [10, 12, 14, 16, 18]),
  okBounds: computeTtmBounds(5, [10, 12, 14, 16, 18]),
  shiftNaN: shiftIsoDate("2026-04-15", NaN),
  shiftBadCal: shiftIsoDate("2026-02-30", 1),
  shiftOk: shiftIsoDate("2026-04-15", 1),
  searchDirty: searchStocks([null, {{ stock_id: "2330", name: "台積電" }}], "2330").map((x) => x.stock_id),
  resolveDirty: resolveStock([null, {{ stock_id: "2330", name: "台積電" }}], "2330").item?.stock_id ?? null,
}};
console.log(JSON.stringify(result));
"""
        proc = run_node_eval(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip())
        self.assertIs(data["boolConf"], False)
        self.assertIs(data["infConf"], False)
        self.assertIs(data["validConf"], True)
        self.assertIsNone(data["infPe"])
        self.assertEqual(data["okPe"], 20)
        self.assertEqual(data["infBounds"], [])
        self.assertEqual(data["okBounds"], [50, 60, 70, 80, 90])
        self.assertEqual(data["shiftNaN"], "")
        self.assertEqual(data["shiftBadCal"], "")
        self.assertEqual(data["shiftOk"], "2026-04-16")
        self.assertEqual(data["searchDirty"], ["2330"])
        self.assertEqual(data["resolveDirty"], "2330")


if __name__ == "__main__":
    unittest.main()
