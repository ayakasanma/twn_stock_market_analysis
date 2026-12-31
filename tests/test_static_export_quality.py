import unittest
import time
from unittest.mock import patch

from scripts.export_static_api import (
    EXPECTED_STRATEGY_FAMILIES,
    StaticApiExporter,
    all_global_stock_symbols,
    validate_market_stock_universe,
    validate_global_stock_cache_coverage,
    validate_required_stock_assets,
    validate_static_asset_completeness,
    validate_static_analysis_coverage,
    validate_static_kline_coverage,
    validate_strategy_lab_payload,
    ordered_stock_export_bundles,
)
from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS
from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_MODEL_VERSION
from backend.services.strategy_lab import MODEL_VERSION


class StaticExportQualityTests(unittest.TestCase):
    def test_export_and_site_contracts_require_the_same_family_ids(self):
        self.assertEqual(tuple(sorted(EXPECTED_STRATEGY_FAMILIES)), EXPECTED_STRATEGY_FAMILY_IDS)
        self.assertEqual(MODEL_VERSION, EXPECTED_STRATEGY_MODEL_VERSION)

    def test_parallel_stock_bundles_preserve_manifest_order(self):
        def producer(stock_id):
            if stock_id == "1001":
                time.sleep(0.03)
            return {"stock_id": stock_id}

        rows = list(
            ordered_stock_export_bundles(
                ["1001", "1002", "1003", "1004"],
                workers=3,
                producer=producer,
            )
        )
        self.assertEqual([row["stock_id"] for row in rows], ["1001", "1002", "1003", "1004"])

    def test_global_export_universe_comes_from_taxonomy_not_cache(self):
        with patch(
            "scripts.export_static_api.listed_global_leader_symbols",
            return_value={"nvda", "005930.ks", "NVDA"},
        ):
            self.assertEqual(all_global_stock_symbols(object()), ["005930.KS", "NVDA"])

    def test_global_cache_gate_blocks_cold_or_wide_partial_cache(self):
        expected = [f"G{idx:03d}" for idx in range(100)]
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 100/100"):
            validate_global_stock_cache_coverage(expected, [])
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 3/100"):
            validate_global_stock_cache_coverage(expected, expected[:-3])

        self.assertEqual(
            validate_global_stock_cache_coverage(expected, expected[:-2]),
            {
                "configured_global_stock_count": 100,
                "cached_global_stock_count": 98,
                "global_cache_missing_stock_count": 2,
                "global_cache_missing_stock_allowed": 2,
                "global_cache_gate_enforced": True,
            },
        )
        self.assertFalse(
            validate_global_stock_cache_coverage(expected, [], enforce=False)[
                "global_cache_gate_enforced"
            ]
        )

    def test_global_export_authority_excludes_taiwan_and_commodity_leaders(self):
        symbols = set(all_global_stock_symbols())
        self.assertIn("NVDA", symbols)
        self.assertNotIn("2330", symbols)
        self.assertNotIn("HG=F", symbols)
        self.assertNotIn("GC=F", symbols)

    def test_large_analysis_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/analysis",
                "source": "fallback",
                "error": "missing bind parameter",
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static analysis coverage failed"):
            validate_static_analysis_coverage(exporter, 1000)

    def test_small_fallback_count_is_reported(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/2330/analysis", "source": "computed"},
            {"url": "/api/stocks/8358/analysis", "source": "fallback", "error": "example"},
        ]
        self.assertEqual(
            validate_static_analysis_coverage(exporter, 1000),
            {"analysis_fallback_count": 1, "analysis_fallback_allowed": 10},
        )

    def test_large_export_requires_ready_strategy_lab_with_enough_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "strategy lab coverage failed"):
            validate_strategy_lab_payload(
                {
                    "status": "ready",
                    "families": [{"family": "breakout"}] * 3,
                    "variants": [{"metrics": {"sample_count": 29}}] * 10,
                },
                1000,
            )

    def test_market_universe_gate_blocks_narrow_or_missing_regression_stock(self):
        with self.assertRaisesRegex(RuntimeError, "too small"):
            validate_market_stock_universe(["2330"], minimum=1000, required_stock_ids=["8358"])
        with self.assertRaisesRegex(RuntimeError, "missing required"):
            validate_market_stock_universe(
                [f"{1000 + idx:04d}" for idx in range(1000)],
                minimum=1000,
                required_stock_ids=["8358"],
            )

    def test_required_regression_stock_cannot_hide_inside_global_tolerance(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/8358/kline?limit=360&tf=D", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=200&tf=W", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=120&tf=M", "source": "computed"},
            {
                "url": "/api/stocks/8358/analysis",
                "source": "fallback",
                "error": "regression",
            },
        ]
        with self.assertRaisesRegex(RuntimeError, "required stock static assets failed"):
            validate_required_stock_assets(exporter, ["8358"])

        exporter.urls[-1] = {"url": "/api/stocks/8358/analysis", "source": "computed"}
        self.assertEqual(
            validate_required_stock_assets(exporter, ["8358"]),
            {"required_stock_asset_ids": ["8358"], "required_stock_asset_count": 4},
        )

    def test_per_symbol_asset_completeness_rejects_missing_or_duplicate_urls(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = []
        with self.assertRaisesRegex(RuntimeError, "asset completeness failed"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

        exporter.urls = [
            {"url": url, "source": "computed"}
            for url in [
                "/api/stocks/8358/kline?limit=360&tf=D",
                "/api/stocks/8358/kline?limit=200&tf=W",
                "/api/stocks/8358/kline?limit=120&tf=M",
                "/api/stocks/8358/analysis",
                "/api/stocks/NVDA/kline?limit=360&tf=D",
                "/api/stocks/NVDA/kline?limit=200&tf=W",
                "/api/stocks/NVDA/kline?limit=120&tf=M",
            ]
        ]
        self.assertEqual(
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"]),
            {"expected_taiwan_stock_asset_count": 4, "expected_global_stock_asset_count": 3},
        )
        exporter.urls.append(dict(exporter.urls[0]))
        with self.assertRaisesRegex(RuntimeError, "duplicates"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

    def test_large_kline_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/kline?limit=360&tf=D",
                "source": "fallback",
                "empty": True,
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static K-line coverage failed"):
            validate_static_kline_coverage(exporter, 1000, [])

    def test_ready_strategy_lab_quality_is_reported(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.5},
            }
            for idx in range(995)
        ]
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "current_count": 17,
            "evidence_policy": {"actionable_long_family_count": 2},
            "decision_count": len(decisions),
            "stock_decisions": decisions,
        }
        self.assertEqual(
            validate_strategy_lab_payload(payload, 1000),
            {
                "strategy_lab_status": "ready",
                "strategy_lab_ready_variants": len(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_family_count": len(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_family_ids": sorted(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_current_count": 17,
                "strategy_lab_actionable_long_family_count": 2,
                "strategy_lab_decision_count": 995,
                "strategy_lab_market_view_count": 995,
                "strategy_lab_quarantined_decision_count": 0,
            },
        )
        payload["families"].append(dict(payload["families"][0]))
        with self.assertRaisesRegex(RuntimeError, "duplicate_families=True"):
            validate_strategy_lab_payload(payload, 1000)
        payload["families"].pop()
        payload["families"].append({"family": "unexpected", "metrics": {"sample_count": 40}})
        with self.assertRaisesRegex(RuntimeError, "extra_families=\\['unexpected'\\]"):
            validate_strategy_lab_payload(payload, 1000)
        payload["families"].pop()
        payload["evidence_policy"]["actionable_long_family_count"] = 0
        with self.assertRaisesRegex(RuntimeError, "actionable_long_families=0"):
            validate_strategy_lab_payload(payload, 1000)

    def test_unsafe_quarantined_strategy_decision_blocks_wide_export(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "decision": "wait_for_signal",
                "is_active_signal": False,
                "entry": {"range": []},
                "exit": {"stop": None, "targets": []},
                "research_quality": {"status": "quarantined"},
                "market_view": {
                    "stance": "bearish",
                    "score": 0.0,
                    "coverage_ratio": 0.0,
                    "confidence": "low",
                    "quality_status": "quarantined",
                },
            }
            for idx in range(995)
        ]
        decisions[0]["decision"] = "buy_on_confirmation"
        decisions[0]["is_active_signal"] = True
        decisions[0]["entry"] = {"range": [10.0, 10.5]}
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": decisions,
        }

        with self.assertRaisesRegex(RuntimeError, "unsafe_quarantined"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_or_insufficient_family_objects_do_not_satisfy_gate(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": "breakout", "metrics": {"status": "ready", "sample_count": 100}},
                {"family": "boll", "metrics": {"status": "insufficient", "sample_count": 5}},
                {"family": "pullback", "metrics": {"status": "insufficient", "sample_count": 0}},
                {"family": "floor", "metrics": {"status": "insufficient", "sample_count": 0}},
            ],
            "variants": [
                {"family": "breakout", "metrics": {"sample_count": 100}}
                for _ in range(4)
            ],
            "decision_count": 950,
        }
        with self.assertRaisesRegex(RuntimeError, "missing_families"):
            validate_strategy_lab_payload(payload, 1000)

    def test_invalid_market_views_block_wide_export(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": f"{1000 + idx:04d}",
                    "market_view": {"stance": "neutral", "score": 0, "coverage_ratio": 0.5},
                }
                for idx in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "valid_market_views=0/995"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_strategy_decisions_do_not_fake_market_coverage(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": "2330",
                    "market_view": {"stance": "bullish", "score": 20, "coverage_ratio": 0.5},
                }
                for _ in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "decisions=1/1000"):
            validate_strategy_lab_payload(payload, 1000)

    def test_small_fixture_does_not_block_on_strategy_lab_coverage(self):
        self.assertEqual(
            validate_strategy_lab_payload({}, 99),
            {"strategy_lab_status": "small_dataset"},
        )

    def test_all_market_stock_ids_excludes_zero_volume_and_null_ohlc_rows(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session
        from scripts.export_static_api import all_market_stock_ids

        engine = create_engine("sqlite+pysqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
                conn.execute(
                    text(
                        "CREATE TABLE kline_technical "
                        "(stock_id TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
                    )
                )
                conn.execute(
                    text("INSERT INTO stock_basic VALUES ('1813'), ('2064'), ('2330'), ('8358'), ('0050A')")
                )
                conn.execute(
                    text(
                        "INSERT INTO kline_technical VALUES "
                        "('1813', '2026-12-24', NULL, NULL, NULL, NULL, 0),"
                        "('2064', '2026-12-24', 10.0, 10.0, 10.0, 10.0, 0),"
                        "('2330', '2026-12-24', 1000.0, 1010.0, 995.0, 1005.0, 20000),"
                        "('8358', '2026-12-24', NULL, NULL, NULL, NULL, 0),"
                        "('8358', '2026-12-23', 50.0, 52.0, 49.0, 51.0, 500),"
                        "('0050A', '2026-12-24', 10.0, 11.0, 9.0, 10.0, 100)"
                    )
                )
            with Session(engine) as db:
                self.assertEqual(all_market_stock_ids(db), ["2330", "8358"])
        finally:
            engine.dispose()

    def test_build_taiwan_stock_export_bundle_rolls_back_shared_session_on_error(self):
        from unittest.mock import MagicMock
        from scripts.export_static_api import build_taiwan_stock_export_bundle

        fake_db = MagicMock()
        with patch(
            "scripts.export_static_api.get_kline_series",
            side_effect=RuntimeError("simulated sqlite failure"),
        ), patch(
            "scripts.export_static_api.stock_analysis_fallback_payload",
            return_value={"stock_id": "2330"},
        ):
            bundle = build_taiwan_stock_export_bundle(
                "2330",
                None,
                None,
                None,
                db_session=fake_db,
                export_context={"stock_names": {}, "stock_themes": {}, "valuation_tiers": {}},
            )
        self.assertIn("simulated sqlite failure", bundle["prefetch_error"])
        fake_db.rollback.assert_called_once()

        fake_db2 = MagicMock()
        sample_bars = [{"date": "2026-12-24", "open": 100, "high": 105, "low": 99, "close": 104, "volume": 1000}]
        with patch("scripts.export_static_api.get_kline_series", return_value=sample_bars), patch(
            "scripts.export_static_api.stock_analysis_payload",
            side_effect=RuntimeError("simulated analysis sql error"),
        ), patch(
            "scripts.export_static_api.stock_analysis_fallback_payload",
            return_value={"stock_id": "2330"},
        ):
            bundle2 = build_taiwan_stock_export_bundle(
                "2330",
                None,
                None,
                None,
                db_session=fake_db2,
                export_context={"stock_names": {"2330": "台積電"}, "stock_themes": {}, "valuation_tiers": {}},
            )
        self.assertIn("simulated analysis sql error", bundle2["analysis_error"])
        fake_db2.rollback.assert_called_once()

    def test_strategy_research_export_does_not_create_wal_sidecars_on_checkpointed_wal_db(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from scripts.export_strategy_research import export_strategy_research

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "checkpointed_wal.db"
            out_dir = root / "artifacts"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)")
                conn.execute(
                    "CREATE TABLE kline_technical "
                    "(stock_id TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
                )
                conn.execute("INSERT INTO stock_basic VALUES ('2330', '台積電')")
                conn.execute(
                    "INSERT INTO kline_technical VALUES ('2330', '2026-12-24', 100, 102, 99, 101, 1000)"
                )
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
            self.assertFalse(db_path.with_name(f"{db_path.name}-wal").exists())
            summary = export_strategy_research(
                db_path,
                out_dir,
                min_stock_count=1,
                payload_builder=lambda _db, _as_of: {"status": "ready", "stock_decisions": []},
                payload_validator=lambda _p, _n, _ids: {"strategy_lab_status": "ready"},
            )
            self.assertEqual(summary["status"], "passed")
            self.assertTrue(summary["database"]["unchanged"])
            self.assertFalse(db_path.with_name(f"{db_path.name}-wal").exists())
            self.assertFalse(db_path.with_name(f"{db_path.name}-shm").exists())

    def test_write_json_strict_finite_fallback_sanitizes_nan_and_inf(self):
        import json
        import tempfile
        from datetime import date
        from pathlib import Path
        import numpy as np
        from scripts.export_static_api import write_json

        def _reject_const(const: str):
            raise AssertionError(f"non-finite JSON constant emitted: {const}")

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "strict.json"
            payload = {
                "nan_v": float("nan"),
                "inf_v": float("inf"),
                "ninf_v": float("-inf"),
                "np_nan": np.float64("nan"),
                "np_inf": np.float64("inf"),
                "ok_date": date(2026, 7, 1),
                "nested": [1.5, float("nan"), {"x": float("inf")}],
            }
            write_json(out_path, payload)
            parsed = json.loads(out_path.read_text(encoding="utf-8"), parse_constant=_reject_const)
            self.assertIsNone(parsed["nan_v"])
            self.assertIsNone(parsed["inf_v"])
            self.assertIsNone(parsed["ninf_v"])
            self.assertIsNone(parsed["np_nan"])
            self.assertIsNone(parsed["np_inf"])
            self.assertEqual(parsed["ok_date"], "2026-07-01")
            self.assertEqual(parsed["nested"], [1.5, None, {"x": None}])

    def test_export_etf_static_assets_uncaps_recommendations_and_adds_all_top_holdings(self):
        import json
        import tempfile
        from pathlib import Path
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        import backend.models  # noqa: F401
        from backend.database import Base
        from backend.services.db_migrations import register_sqlite_pragmas, run_migrations
        from scripts.export_static_api import export_etf_static_assets

        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        register_sqlite_pragmas(engine)
        Base.metadata.create_all(bind=engine)
        run_migrations(engine)
        db = sessionmaker(bind=engine)()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
            active_ids = [f"009{60 + i:02d}A" for i in range(22)]
            passive_ids = [f"005{i:02d}" for i in range(30)]
            all_etfs = [(eid, 1, 100_000_000.0) for eid in active_ids] + [
                (eid, 0, 500_000_000.0 - idx * 1_000_000.0) for idx, eid in enumerate(passive_ids)
            ]
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at)
                    VALUES (:eid, :nm, :nm, '元大', :ft, :act, 1, '2020-01-02', :units, '2026-06-30')
                    """
                ),
                [
                    {
                        "eid": eid,
                        "nm": f"{'主動' if act else ''}測試{eid}",
                        "ft": "主動式國內成分證券股票型ETF" if act else "國內成分證券股票型ETF",
                        "act": act,
                        "units": units,
                    }
                    for eid, act, units in all_etfs
                ],
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                    VALUES ('2026-06-30', :eid, '2330', '台積電', 12.0, 100000, '2026-06-30')
                    """
                ),
                [{"eid": eid} for eid, _, _ in all_etfs],
            )
            db.commit()

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp)
                exporter = StaticApiExporter(out_dir)
                recs = export_etf_static_assets(exporter, db, require_toolkit=False)
                self.assertEqual(len(recs["items"]), 52)
                self.assertIn("score_breakdown", recs["items"][0])

                by_url = {e["url"]: e for e in exporter.urls}
                self.assertIn("/api/etf/top-holdings", by_url)
                self.assertIn("/api/etf/top-holdings?only_active=false", by_url)
                self.assertEqual(
                    by_url["/api/etf/top-holdings?only_active=false"]["file"],
                    "api_etf_top-holdings_only_active_false.json",
                )
                self.assertFalse(any(u.startswith("/api/stocks/") for u in by_url))
                self.assertFalse(any(u.startswith("/api/etf/stock/") for u in by_url))

                top_act = json.loads((out_dir / by_url["/api/etf/top-holdings"]["file"]).read_text(encoding="utf-8"))
                top_all = json.loads(
                    (out_dir / by_url["/api/etf/top-holdings?only_active=false"]["file"]).read_text(encoding="utf-8")
                )
                self.assertEqual(top_act["items"][0]["etf_count"], 22)
                self.assertEqual(top_all["items"][0]["etf_count"], 52)
        finally:
            db.close()
            engine.dispose()

    def test_stock_analysis_fallback_payload_has_canonical_etf_and_safe_finite_valuation(self):
        import json
        import tempfile
        from pathlib import Path
        from backend.services.etf_holdings_loader import empty_etf_exposure_payload
        from scripts.export_static_api import empty_etf_exposure, stock_analysis_fallback_payload, write_json

        self.assertEqual(empty_etf_exposure("8358"), empty_etf_exposure_payload("8358"))
        fb = stock_analysis_fallback_payload(None, "8358", {}, {})
        self.assertEqual(fb["etf"], empty_etf_exposure_payload("8358"))
        val = fb["valuation"]
        for key in (
            "stock_id",
            "snapshot",
            "estimates",
            "fair_price",
            "upside_to_fair_pct",
            "current_ps",
            "pb_ratio",
            "dividend_yield",
            "official_pe",
            "market_cap_billion",
            "peer_pe_percentile",
            "revenue_avg_yoy",
            "latest_eps_quarter",
            "eps_quarters_count",
            "eps_source",
            "has_consensus",
            "has_catalyst",
            "quality_flags",
            "pb_reference",
            "pe_history",
            "revenue_history",
            "scenario_valuations",
            "catalyst_scenarios",
        ):
            self.assertIn(key, val, msg=f"missing fallback valuation key: {key}")
        self.assertEqual(val["stock_id"], "8358")
        self.assertEqual(val["snapshot"], {})
        self.assertEqual(val["eps_quarters_count"], 0)
        self.assertIs(val["has_consensus"], False)
        self.assertIs(val["has_catalyst"], False)
        self.assertEqual(val["quality_flags"], [])

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fallback.json"
            write_json(p, fb)
            parsed = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(parsed["etf"], empty_etf_exposure_payload("8358"))


if __name__ == "__main__":
    unittest.main()
