"""Tier 3 Cross-Feature Pairwise Combinations — Valuation Domain & PIT/Export Parity.

Verifies triple parity (`/api/valuation` vs `/api/valuation/{sid}` vs `/api/stocks/{sid}/analysis`),
zero-write immutable PIT vs live snapshot parity with future-row leakage probes across ALL tables
(including `daily_market_valuation`), split quarantine × peer fallback × quality audit,
OpenAPI cumulative × precedence × `build_monthly_pe`, curated sync prune × pending RSS preservation,
and static valuation export × zero-new-`/api/stocks/*`-URL compliance.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    DAILY_MARKET_VALUATION_COLS,
    VALUATION_AS_OF,
    build_combined_export_db,
    build_valuation_universe_db,
    finalize_sqlite_file,
    has_table_columns,
    initialize_db_file,
    open_db_session,
    open_readonly_session,
    patch_taipei_today,
    seed_daily_market_valuation_if_present,
)
from tests_e2e.helpers.contracts import (
    asgi_request_json,
    assert_all_finite,
    assert_sqlite_unchanged,
    load_strict_json,
    require_contract_attr,
    run_python_cli_or_fail,
    snapshot_sqlite_hashes,
)


class _FakeResponse:
    def __init__(self, json_data: Any) -> None:
        self.status_code = 200
        self._json = json_data

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        return None


class TestT3ValuationPairwise(unittest.TestCase):
    """Pairwise cross-feature interaction tests for the Valuation domain."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t3_val_pair_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "val_pair.db"
        self.meta = build_valuation_universe_db(self.db_path, as_of=VALUATION_AS_OF)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Triple parity: GET /api/valuation vs GET /api/valuation/{sid} vs GET /api/stocks/{sid}/analysis#.valuation
    def test_triple_parity_list_detail_and_stock_analysis_across_archetypes(self) -> None:
        import backend.main as main_mod
        from backend.services.valuation_engine import build_monthly_pe, rebuild_valuation_snapshot

        target_sids = ("2330", "8358", "7101", "7201", "3363", "2881")
        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            def _override_db():
                yield db

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                st_l, list_payload = asgi_request_json(
                    main_mod.app,
                    "GET",
                    "/api/valuation",
                    query_string=f"stock_ids={','.join(target_sids)}&limit=50",
                )
                self.assertEqual(st_l, 200)
                assert_all_finite(self, list_payload)
                list_map = {x["stock_id"]: x for x in list_payload["items"]}

                for sid in target_sids:
                    st_d, det_payload = asgi_request_json(main_mod.app, "GET", f"/api/valuation/{sid}")
                    st_a, ana_payload = asgi_request_json(main_mod.app, "GET", f"/api/stocks/{sid}/analysis")
                    self.assertEqual(st_d, 200, f"/api/valuation/{sid} failed: {st_d}")
                    self.assertEqual(st_a, 200, f"/api/stocks/{sid}/analysis failed: {st_a}")
                    assert_all_finite(self, det_payload)
                    assert_all_finite(self, ana_payload)

                    row_list = list_map[sid]
                    row_det = det_payload["snapshot"]
                    row_ana = ana_payload["valuation"]["snapshot"]

                    for field in (
                        "status",
                        "tier",
                        "forecast_eps",
                        "forecast_method",
                        "price_b1",
                        "price_b2",
                        "price_b3",
                        "price_b4",
                        "price_b5",
                        "current_pe",
                        "current_ps",
                        "fair_price",
                        "upside_to_fair_pct",
                        "pb_ratio",
                        "dividend_yield",
                        "official_pe",
                        "market_cap_billion",
                        "quality_flags",
                    ):
                        self.assertIn(field, row_list, f"{sid} list missing {field}")
                        self.assertIn(field, row_det, f"{sid} detail missing {field}")
                        self.assertIn(field, row_ana, f"{sid} analysis.valuation missing {field}")
                        self.assertEqual(
                            row_list[field],
                            row_det[field],
                            f"Triple parity mismatch ({sid}.{field}): list={row_list[field]!r} vs detail={row_det[field]!r}",
                        )
                        self.assertEqual(
                            row_det[field],
                            row_ana[field],
                            f"Triple parity mismatch ({sid}.{field}): detail={row_det[field]!r} vs analysis={row_ana[field]!r}",
                        )
            finally:
                main_mod.app.dependency_overrides.clear()

    # 2. PIT zero-write proof (?mode=ro&immutable=1 + SHA-256 unchanged) x future-row leakage probe x live parity
    def test_pit_zero_write_no_future_leakage_and_live_parity(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            evaluate_valuation_pit,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        # First compute baseline live snapshot at VALUATION_AS_OF (2026-07-15)
        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            live_rows = {r["stock_id"]: r for r in list_valuations(db, stock_ids="8358,7201,3363,2881", limit=20)}

            # Now inject dramatic FUTURE rows AFTER 2026-07-15 into kline, quarterly_eps, monthly_revenue, and daily_market_valuation!
            db.execute(
                text(
                    "INSERT OR REPLACE INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-08-20', '8358', 999.0, 999.0, 999.0, 999.0, 9000)"
                )
            )
            db.execute(
                text(
                    "INSERT OR REPLACE INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at) "
                    "VALUES ('2026-06-30', '8358', 50.0, 'mops', 2026, 2, '2026-08-14')"
                )
            )
            db.execute(
                text(
                    "INSERT OR REPLACE INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) "
                    "VALUES ('2026-07-01', '8358', 9999999.0, 2026, 7, 500.0, '2026-08-10')"
                )
            )
            dmv_seeded = seed_daily_market_valuation_if_present(
                db,
                [
                    {
                        "date": "2026-08-20",
                        "stock_id": "2881",
                        "official_pe": 99.9,
                        "pb_ratio": 9.99,
                        "dividend_yield": 0.01,
                        "dividend_year": 2025,
                        "fiscal_yq": "2026Q2",
                        "source": "twse_bwibbu",
                        "updated_at": "2026-08-20T18:00:00",
                    }
                ],
            )
            self.assertTrue(
                dmv_seeded,
                "V-ACC-05: daily_market_valuation table must exist for PIT future-leakage probe",
            )
            db.commit()
        finalize_sqlite_file(self.db_path)

        before_hashes = snapshot_sqlite_hashes(self.db_path)
        with open_readonly_session(self.db_path) as ro_db:
            pit_full = evaluate_valuation_pit(ro_db, as_of=VALUATION_AS_OF)
            pit_sub = evaluate_valuation_pit(ro_db, as_of=VALUATION_AS_OF, stock_ids=["8358", "7201", "3363", "2881"])
        assert_sqlite_unchanged(self, before_hashes, self.db_path, context="evaluate_valuation_pit")

        for sid in ("8358", "7201", "3363", "2881"):
            # Subset vs full peer-pool invariance
            self.assertEqual(pit_sub[sid], pit_full[sid], f"PIT subset invariance failed for {sid}")
            # Wall-clock independence
            self.assertEqual(pit_full[sid]["updated_at"], VALUATION_AS_OF.isoformat())
            # Zero future leakage: 8358 close stays 150.0 (not 999.0!), TTM stays 10.0 (not 57.5!)
            if sid == "8358":
                self.assertAlmostEqual(float(pit_full[sid]["current_close"]), 150.0, places=2)
                self.assertAlmostEqual(float(pit_full[sid]["ttm_eps"]), 10.0, places=2)
            # Parity with pre-future-injection live snapshot on core outputs
            live = live_rows[sid]
            pit = pit_full[sid]
            self.assertEqual(pit["status"], live["status"], f"PIT vs live status mismatch for {sid}")
            self.assertEqual(pit["tier"], live["tier"], f"PIT vs live tier mismatch for {sid}")
            self.assertEqual(pit["band_source"], live["band_source"], f"PIT vs live band_source mismatch for {sid}")
            self.assertEqual(pit["current_pe"], live["current_pe"], f"PIT vs live current_pe mismatch for {sid}")
            if sid == "2881":
                self.assertIsNotNone(
                    live.get("pb_ratio"),
                    "V-ACC-05: live valuation row for 2881 must expose pb_ratio",
                )
                self.assertIsNotNone(
                    pit.get("pb_ratio"),
                    "V-ACC-05: PIT valuation row for 2881 must expose pb_ratio",
                )
                # Future 2026-08-20 pb_ratio=9.99 must NOT leak into 2026-07-15 PIT evaluation!
                self.assertAlmostEqual(float(pit["pb_ratio"]), 1.25, places=2)

    # 3. Split quarantine (7407) x normalized peer fallback x quality_flags x audit_valuation_data
    def test_split_quarantine_triggers_peer_fallback_flags_and_quality_audit(self) -> None:
        import backend.services.data_quality as dq_mod
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        audit_fn = require_contract_attr(self, dq_mod, "audit_valuation_data")

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7407 = get_valuation(db, "7407", as_of=VALUATION_AS_OF)
            audit_res = audit_fn(db)

        snap = v_7407["snapshot"]
        self.assertEqual(snap["status"], "ok_peer_pe")
        self.assertEqual(snap["band_source"], "industry")
        self.assertGreaterEqual(int(snap["peer_count"]), 65)
        flags = snap.get("quality_flags") or []
        self.assertIn("split_discontinuity_quarantined", flags)
        self.assertIn("short_history_peer_fallback", flags)
        self.assertIsInstance(audit_res, dict)
        assert_all_finite(self, audit_res)

    # 4. OpenAPI cumulative Q2 x source precedence (mops preserved) x strict 4Q build_monthly_pe
    def test_openapi_cumulative_q2_precedence_and_strict_4q_monthly_pe(self) -> None:
        from backend.services.eps_loader import load_latest_eps_openapi
        from backend.services.valuation_engine import build_monthly_pe

        fresh = self.tmp_dir / "openapi_pair.db"
        initialize_db_file(fresh)
        with open_db_session(fresh) as db:
            db.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('8358', '金居', '電子零組件業', '2015-01-01', 'tpex', '2026-08-20')"
                )
            )
            # Seed 3 verified mops quarters: 2025Q3, 2025Q4, 2026Q1 = 2.50 each
            for d_iso, y, q in (("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)):
                db.execute(
                    text(
                        "INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at) "
                        "VALUES (:d, '8358', 2.50, 'mops', :y, :q, '2026-05-15')"
                    ),
                    {"d": d_iso, "y": y, "q": q},
                )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-08-20', '8358', 150.0, 152.0, 148.0, 150.0, 3000)"
                )
            )
            db.commit()

            # OpenAPI reports 2026Q2 cumulative YTD = 5.00 -> single Q2 = 5.00 - 2.50 = 2.50 -> 4Q TTM = 10.0 -> PE = 15.0!
            def fake_oa(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                if url.endswith("t187ap06_O_ci"):
                    return _FakeResponse(
                        [{"公司代號": "8358", "年度": "115", "季別": "2", "基本每股盈餘（元）": "5.00"}]
                    )
                return _FakeResponse([])

            with (
                patch_taipei_today(date(2026, 8, 20)),
                patch("requests.sessions.Session.request", fake_oa),
            ):
                load_latest_eps_openapi(db)
                build_monthly_pe(db, years=5, as_of=date(2026, 8, 20))

            pe_val = db.execute(
                text("SELECT pe FROM monthly_pe WHERE stock_id='8358' AND ym='2026-08'")
            ).scalar()
            self.assertIsNotNone(pe_val, "OpenAPI Q2 cumulative subtraction should complete 4Q TTM and emit 2026-08 PE")
            self.assertAlmostEqual(
                float(pe_val),
                15.0,
                places=2,
                msg=f"Expected un-inflated PE=15.0 (TTM=10.0), not cumulative-corrupted PE (got {pe_val})",
            )

    # 5. Curated consensus x sync prune x pending RSS preservation x valuation_review_queue
    def test_curated_sync_prune_preserves_pending_review_queue_and_consensus_integrity(self) -> None:
        from backend.services.valuation_inputs import (
            approved_consensus,
            sync_curated_valuation_inputs,
            valuation_review_queue,
        )

        with open_db_session(self.db_path) as db:
            # Add a phantom approved row not in valuation_estimates.json
            db.execute(
                text(
                    "INSERT INTO forward_eps_estimate("
                    "estimate_id, stock_id, target_year, eps, institution, source_url, source_title, "
                    "published_at, discovered_at, review_status, reviewed_at, notes, updated_at"
                    ") VALUES ("
                    "'phantom-approved-2330', '2330', 2027, 500.0, '幻影機構', 'https://example.test/x', '幻影', "
                    "'2026-06-01', '2026-06-01', 'approved', '2026-06-01', '', '2026-06-01'"
                    ")"
                )
            )
            db.commit()

            sync_curated_valuation_inputs(db)
            cons = approved_consensus(db, "2330", as_of=VALUATION_AS_OF)
            rq = valuation_review_queue(db)

        self.assertIsNotNone(cons)
        self.assertEqual(cons["source_count"], 3, "Removed phantom approved row must be pruned so only 3 JSON rows remain")
        self.assertAlmostEqual(float(cons["median_eps"]), 130.72, places=2)
        self.assertIn("7404", {item["stock_id"] for item in rq["items"]})

    # 6. Valuation static export x zero-new-/api/stocks/*-URL & zero standalone /api/valuation/{sid} & strict finite JSON
    def test_valuation_static_export_zero_bloat_and_strict_finiteness(self) -> None:
        combined_db = self.tmp_dir / "combined_val.db"
        build_combined_export_db(combined_db)
        out_dir = self.tmp_dir / "site" / "static-api"

        proc = run_python_cli_or_fail(
            self,
            "scripts/export_static_api.py",
            [
                "--out", str(out_dir),
                "--refresh-mode", "none",
                "--skip-refresh",
                "--min-stock-count", "0",
                "--required-stock-id", "8358",
                "--stock-workers", "1",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{combined_db}"},
            context="export_static_api valuation pairwise",
        )
        self.assertEqual(proc.returncode, 0, f"export_static_api failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

        manifest = load_strict_json(out_dir / "_manifest.json")
        urls = [e["url"] for e in manifest["urls"]]
        # Required valuation market-wide static files exist
        self.assertIn("/api/valuation?sort=stock_id&direction=asc&limit=5000", urls)
        self.assertIn("/api/valuation/detail-index?quarters=8", urls)
        self.assertIn("/api/valuation/review-queue", urls)
        # ZERO standalone /api/valuation/{sid} files!
        standalone_val = [u for u in urls if u.startswith("/api/valuation/") and u not in ("/api/valuation/detail-index?quarters=8", "/api/valuation/review-queue")]
        self.assertEqual(standalone_val, [], f"OPS-C1: Must NEVER export standalone per-stock valuation files: {standalone_val}")
        # Strict JSON finiteness + parity between exported valuation list and 8358 analysis
        by_url = {e["url"]: e["file"] for e in manifest["urls"]}
        val_list = load_strict_json(out_dir / by_url["/api/valuation?sort=stock_id&direction=asc&limit=5000"])
        ana_8358 = load_strict_json(out_dir / by_url["/api/stocks/8358/analysis"])
        assert_all_finite(self, val_list)
        assert_all_finite(self, ana_8358)
        row_8358 = next(x for x in val_list["items"] if x["stock_id"] == "8358")
        self.assertIn("fair_price", row_8358, "V-ACC-08: Exported static /api/valuation must include derived fields")
        self.assertEqual(row_8358["fair_price"], ana_8358["valuation"]["snapshot"]["fair_price"])

    # 7. daily_market_valuation x list_valuations x get_valuation x evaluate_valuation_pit parity
    def test_daily_market_valuation_multiples_consistent_across_list_detail_and_pit(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            evaluate_valuation_pit,
            get_valuation,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            ok, cols = has_table_columns(db, "daily_market_valuation", DAILY_MARKET_VALUATION_COLS)
            self.assertTrue(ok, f"V-ACC-05: daily_market_valuation missing columns: {sorted(DAILY_MARKET_VALUATION_COLS - cols)}")
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            row_list = list_valuations(db, stock_ids="2881", limit=5)[0]
            det = get_valuation(db, "2881", as_of=VALUATION_AS_OF)
        finalize_sqlite_file(self.db_path)

        with open_readonly_session(self.db_path) as ro_db:
            pit = evaluate_valuation_pit(ro_db, as_of=VALUATION_AS_OF, stock_ids=["2881"])["2881"]

        for field, expected in (("pb_ratio", 1.25), ("dividend_yield", 5.10), ("official_pe", 11.40)):
            self.assertIsNotNone(row_list.get(field), f"list_valuations missing {field} on 2881")
            self.assertIsNotNone(det["snapshot"].get(field), f"get_valuation missing {field} on 2881")
            self.assertIsNotNone(pit.get(field), f"evaluate_valuation_pit missing {field} on 2881")
            self.assertAlmostEqual(float(row_list[field]), expected, places=2)
            self.assertAlmostEqual(float(det["snapshot"][field]), expected, places=2)
            self.assertAlmostEqual(float(pit[field]), expected, places=2)


if __name__ == "__main__":
    unittest.main()
