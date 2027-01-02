import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.export_incremental_static import merge_manifest, patch_stock_etf_exposure
from scripts.export_static_api import api_slug_strict, write_json


class IncrementalEtfExposureTests(unittest.TestCase):
    def test_incremental_manifest_keeps_full_strategy_family_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            family_ids = ["annual_high_proximity", "breakout", "trend_filtered_reversion"]
            original = {"urls": [], "count": 0, "strategy_lab_family_ids": family_ids}
            merge_manifest(root, original, [], kind="etf", details={"as_of": "2026-09-22"})
            updated = json.loads((root / "_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["strategy_lab_family_ids"], family_ids)

    def test_refreshes_only_etf_preserves_analysis_date_and_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            url = "/api/stocks/8358/analysis"
            filename = api_slug_strict(url) + ".json"
            entry = {"url": url, "file": filename, "source": "computed"}
            manifest = {"urls": [entry]}
            original = {
                "stock_id": "8358", "as_of": "2026-09-17",
                "strategy_decision": {"as_of": "2026-09-17", "score": 42},
                "etf": {"stock_id": "8358", "holder_count": 2},
            }
            write_json(root / filename, original)
            # A fully exited stock must clear old holders rather than stay stale.
            new = {"stock_id": "8358", "holder_count": 0, "items": []}
            with patch("scripts.export_incremental_static.stock_etf_exposure", return_value=new):
                self.assertEqual(patch_stock_etf_exposure(None, root, manifest), 1)
            actual = json.loads((root / filename).read_text(encoding="utf-8"))
            self.assertEqual(actual, {**original, "etf": new})
            self.assertEqual(manifest, {"urls": [entry]})
            self.assertEqual(len(list(root.iterdir())), 1)

    def test_fallback_is_not_promoted_or_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            url = "/api/stocks/8358/analysis"
            filename = api_slug_strict(url) + ".json"
            write_json(root / filename, {"stock_id": "8358", "etf": {}, "_static_export_error": "old"})
            before = (root / filename).read_bytes()
            manifest = {"urls": [{"url": url, "file": filename, "source": "fallback"}]}
            with patch("scripts.export_incremental_static.stock_etf_exposure") as fetch:
                self.assertEqual(patch_stock_etf_exposure(None, root, manifest), 0)
                fetch.assert_not_called()
            self.assertEqual((root / filename).read_bytes(), before)

    def test_rejects_missing_mismatched_duplicate_or_escaping_base(self):
        url = "/api/stocks/8358/analysis"
        filename = api_slug_strict(url) + ".json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = {"url": url, "file": filename, "source": "computed"}
            with self.assertRaises(FileNotFoundError):
                patch_stock_etf_exposure(None, root, {"urls": [entry]})
            write_json(root / filename, {"stock_id": "2330"})
            with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
                patch_stock_etf_exposure(None, root, {"urls": [entry]})
            with self.assertRaisesRegex(RuntimeError, "noncanonical"):
                patch_stock_etf_exposure(None, root, {"urls": [{**entry, "file": "../outside.json"}]})
            write_json(root / filename, {"stock_id": "8358"})
            with patch("scripts.export_incremental_static.stock_etf_exposure", return_value={"stock_id": "8358"}):
                with self.assertRaisesRegex(RuntimeError, "duplicate"):
                    patch_stock_etf_exposure(None, root, {"urls": [entry, entry]})

    def test_kline_patch_rejects_symlink_base_file(self):
        from datetime import date
        from scripts.export_incremental_static import export_kline_patch

        url = "/api/stocks/8358/kline?limit=360&tf=D"
        filename = api_slug_strict(url) + ".json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside.json"
            outside.write_text('{"name":"outside"}', encoding="utf-8")
            static_dir = root / "static-api"
            static_dir.mkdir()
            (static_dir / filename).symlink_to(outside)
            with patch(
                "scripts.export_incremental_static.resolve_scheduled_target",
                return_value=(date(2026, 12, 24), {"is_trading_day": True}),
            ), patch(
                "scripts.export_incremental_static.scheduled_data_snapshot",
                return_value={},
            ), patch(
                "scripts.export_incremental_static.validate_market_close_snapshot",
                return_value={"ok": True, "errors": []},
            ), patch(
                "scripts.export_incremental_static.all_market_stock_ids",
                return_value=["8358"],
            ):
                with self.assertRaisesRegex(RuntimeError, "unsafe stock K-line base file"):
                    export_kline_patch(
                        None,
                        static_dir,
                        {"urls": []},
                        min_stock_count=1,
                        required_stock_id="8358",
                    )

    def test_etf_loader_clamp_handles_nan_and_infinities(self):
        from backend.services.etf_holdings_loader import _clamp

        self.assertEqual(_clamp(float("nan")), 0.0)
        self.assertEqual(_clamp(float("-inf")), 0.0)
        self.assertEqual(_clamp(float("inf")), 100.0)
        self.assertEqual(_clamp(float("nan"), 35.0, 100.0), 35.0)
        self.assertEqual(_clamp(55.5), 55.5)

    def test_patch_stock_etf_exposure_real_db_handles_exits_none_and_empty_clear(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        import backend.models  # noqa: F401
        from backend.database import Base
        from backend.services.db_migrations import register_sqlite_pragmas, run_migrations
        from backend.services.etf_holdings_loader import empty_etf_exposure_payload, stock_etf_exposure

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
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, is_active, updated_at)
                    VALUES ('00981A', '主動統一', 1, '2026-06-30'),
                           ('0050',   '元大台灣50', 0, '2026-06-30'),
                           ('0056',   '元大高股息', 0, '2026-06-30')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES
                      ('2026-06-29', '00981A', '8358', '金居', 3.0, 50000),
                      ('2026-06-29', '00981A', '2603', '長榮', 2.5, 40000),
                      ('2026-06-30', '00981A', '2330', '台積電', 10.0, 100000),
                      ('2026-06-29', '0050',   '8358', '金居', 1.0, 20000),
                      ('2026-06-30', '0050',   '8358', '金居', 1.2, 30000),
                      ('2026-06-30', '0056',   '2882', '國泰金', 4.0, 150000)
                    """
                )
            )
            db.commit()

            def _reject_nonfinite(const: str):
                raise AssertionError(f"non-finite JSON constant: {const}")

            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                valuation_fixture = {
                    "stock_id": "8358",
                    "fair_price": 120.5,
                    "upside_to_fair_pct": 18.2,
                    "current_ps": 3.1,
                    "pb_ratio": 2.4,
                    "dividend_yield": 3.5,
                    "official_pe": 19.2,
                    "market_cap_billion": 250.4,
                    "peer_pe_percentile": 42.0,
                    "revenue_avg_yoy": 14.5,
                    "latest_eps_quarter": "2026Q1",
                    "eps_quarters_count": 16,
                    "eps_source": "mops",
                    "has_consensus": True,
                    "has_catalyst": False,
                    "quality_flags": [],
                    "pb_reference": None,
                }
                entries = []
                for sid, src in (
                    ("8358", "computed"),
                    ("2603", "computed"),
                    ("2882", "computed"),
                    ("9991", "computed"),
                    ("2317", "fallback"),
                ):
                    url = f"/api/stocks/{sid}/analysis"
                    fname = api_slug_strict(url) + ".json"
                    entries.append({"url": url, "file": fname, "source": src})
                    base_payload = {
                        "stock_id": sid,
                        "as_of": "2026-06-28",
                        "valuation": {**valuation_fixture, "stock_id": sid},
                        "strategy_decision": {"as_of": "2026-06-28", "score": 77},
                        "etf": {"stock_id": sid, "holder_count": 9, "items": [{"etf_id": "STALE"}]},
                    }
                    if src == "fallback":
                        base_payload["_static_export_error"] = "original fallback"
                    write_json(root / fname, base_payload)

                fallback_path = root / (api_slug_strict("/api/stocks/2317/analysis") + ".json")
                fallback_before = fallback_path.read_bytes()
                manifest = {"urls": entries}

                patched_count = patch_stock_etf_exposure(db, root, manifest)
                self.assertEqual(patched_count, 4)
                # Fallback untouched byte-for-byte.
                self.assertEqual(fallback_path.read_bytes(), fallback_before)

                for sid in ("8358", "2603", "2882", "9991"):
                    p = root / (api_slug_strict(f"/api/stocks/{sid}/analysis") + ".json")
                    raw = p.read_text(encoding="utf-8")
                    doc = json.loads(raw, parse_constant=_reject_nonfinite)
                    self.assertEqual(doc["as_of"], "2026-06-28")
                    self.assertEqual(doc["valuation"], {**valuation_fixture, "stock_id": sid})
                    self.assertEqual(doc["strategy_decision"], {"as_of": "2026-06-28", "score": 77})
                    self.assertEqual(doc["etf"], stock_etf_exposure(db, sid), msg=f"mismatch for {sid}")

                # Exited-only stock keeps recent_exits and exited_etf_count (not clobbered by empty fallback).
                doc_2603 = json.loads(
                    (root / (api_slug_strict("/api/stocks/2603/analysis") + ".json")).read_text(encoding="utf-8")
                )
                self.assertEqual(doc_2603["etf"]["holder_count"], 0)
                self.assertEqual(doc_2603["etf"]["exited_etf_count"], 1)
                self.assertEqual(doc_2603["etf"]["net_change_shares"], -40000)
                self.assertEqual(doc_2603["etf"]["signal"], "net_outflow")

                # Single-snapshot holding serializes net_change_shares as JSON null.
                raw_2882 = (root / (api_slug_strict("/api/stocks/2882/analysis") + ".json")).read_text(encoding="utf-8")
                self.assertIn('"net_change_shares":null', raw_2882)
                doc_2882 = json.loads(raw_2882)
                self.assertIsNone(doc_2882["etf"]["net_change_shares"])
                self.assertEqual(doc_2882["etf"]["signal"], "insufficient_history")

                # Unheld stock clears stale holders cleanly to canonical empty_etf_exposure_payload.
                doc_9991 = json.loads(
                    (root / (api_slug_strict("/api/stocks/9991/analysis") + ".json")).read_text(encoding="utf-8")
                )
                self.assertEqual(doc_9991["etf"], empty_etf_exposure_payload("9991"))
                self.assertEqual(doc_9991["etf"]["signal"], "none")
                self.assertEqual(doc_9991["etf"]["net_change_shares"], 0)

                # Second pass is idempotent and returns same count.
                self.assertEqual(patch_stock_etf_exposure(db, root, manifest), 4)
        finally:
            db.close()
            engine.dispose()

    def test_export_etf_patch_emits_all_top_holdings_uncapped_recs_and_preserves_manifest(self):
        from datetime import date, timedelta
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        import backend.models  # noqa: F401
        from backend.database import Base
        from backend.services.db_migrations import register_sqlite_pragmas, run_migrations
        from scripts.export_incremental_static import export_etf_patch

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
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('2330', '台積電', '半導體業', 'twse'),
                           ('8358', '金居', '電子零組件業', 'tpex')
                    """
                )
            )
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
            # 10 consecutive weekdays ending 2026-06-30 for stocks + all 52 ETFs.
            trade_dates = []
            cur = date(2026, 6, 17)
            while len(trade_dates) < 10:
                if cur.weekday() < 5:
                    trade_dates.append(cur.isoformat())
                cur += timedelta(days=1)
            kline_rows = []
            for d_s in trade_dates:
                kline_rows.append({"d": d_s, "sid": "2330", "px": 1000.0})
                kline_rows.append({"d": d_s, "sid": "8358", "px": 80.0})
                for eid, _, _ in all_etfs:
                    kline_rows.append({"d": d_s, "sid": eid, "px": 25.0})
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES (:d, :sid, :px, :px, :px, :px, 10000)
                    """
                ),
                kline_rows,
            )
            prev_d, cur_d = trade_dates[-2], trade_dates[-1]
            hold_rows = []
            for eid, act, _ in all_etfs:
                hold_rows.append({"d": prev_d, "eid": eid, "sid": "2330", "sn": "台積電", "w": 15.0, "sh": 100000})
                hold_rows.append({"d": cur_d, "eid": eid, "sid": "2330", "sn": "台積電", "w": 16.0, "sh": 110000})
                if eid == active_ids[0]:
                    hold_rows.append({"d": prev_d, "eid": eid, "sid": "8358", "sn": "金居", "w": 3.0, "sh": 50000})
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                    VALUES (:d, :eid, :sid, :sn, :w, :sh, '2026-06-30')
                    """
                ),
                hold_rows,
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_dividend_coverage(etf_id, coverage_start, coverage_end, event_count, source_url, updated_at)
                    VALUES (:eid, '2021-01-01', :end_d, 0, 'https://example.test/div', '2026-06-30')
                    """
                ),
                [{"eid": eid, "end_d": cur_d} for eid, _, _ in all_etfs],
            )
            from backend.services.etf_toolkit import DIVIDEND_SOURCE_KEY

            db.execute(
                text(
                    """
                    INSERT INTO etf_dividend_sync_state(
                      source_key, coverage_start, coverage_end, row_count, source_row_count,
                      tracked_etf_count, covered_etf_count, tracked_etf_ids_json, source_url, updated_at
                    ) VALUES (
                      :src_key, '2021-01-01', :end_d, 0, 0,
                      52, 52, :ids_json, 'https://example.test/div', '2026-06-30'
                    )
                    """
                ),
                {
                    "src_key": DIVIDEND_SOURCE_KEY,
                    "end_d": cur_d,
                    "ids_json": json.dumps([eid for eid, _, _ in all_etfs]),
                },
            )
            db.commit()

            with tempfile.TemporaryDirectory() as directory:
                static_dir = Path(directory)
                ana_url = "/api/stocks/8358/analysis"
                ana_file = api_slug_strict(ana_url) + ".json"
                write_json(
                    static_dir / ana_file,
                    {"stock_id": "8358", "as_of": cur_d, "etf": {"stock_id": "8358", "holder_count": 1}},
                )
                family_ids = ["annual_high_proximity", "breakout", "trend_filtered_reversion"]
                base_manifest = {
                    "count": 1,
                    "strategy_lab_family_ids": family_ids,
                    "urls": [{"url": ana_url, "file": ana_file, "source": "computed"}],
                }
                details = export_etf_patch(db, static_dir, base_manifest)
                self.assertEqual(details["stock_exposure_count"], 1)
                self.assertEqual(details["recommendation_count"], 52)
                self.assertEqual(details["passive_recommendation_count"], 30)

                updated = json.loads((static_dir / "_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(updated["strategy_lab_family_ids"], family_ids)
                urls_by_name = {entry["url"]: entry["file"] for entry in updated["urls"]}
                self.assertIn("/api/etf/top-holdings", urls_by_name)
                self.assertIn("/api/etf/top-holdings?only_active=false", urls_by_name)
                self.assertEqual(
                    urls_by_name["/api/etf/top-holdings?only_active=false"],
                    "api_etf_top-holdings_only_active_false.json",
                )
                self.assertFalse(any(u.startswith("/api/etf/stock/") for u in urls_by_name))

                recs = json.loads((static_dir / urls_by_name["/api/etf/recommendations"]).read_text(encoding="utf-8"))
                self.assertEqual(len(recs["items"]), 52)
                self.assertIn("score_breakdown", recs["items"][0])

                top_active = json.loads((static_dir / urls_by_name["/api/etf/top-holdings"]).read_text(encoding="utf-8"))
                top_all = json.loads(
                    (static_dir / urls_by_name["/api/etf/top-holdings?only_active=false"]).read_text(encoding="utf-8")
                )
                self.assertEqual(top_active["items"][0]["etf_count"], 22)
                self.assertEqual(top_all["items"][0]["etf_count"], 52)

                patched_8358 = json.loads((static_dir / ana_file).read_text(encoding="utf-8"))
                self.assertIn("trend", patched_8358["etf"])
                self.assertEqual(
                    set(patched_8358["etf"]["trend"]["windows"].keys()),
                    {"1d", "5d", "10d", "20d"},
                )
                self.assertGreaterEqual(patched_8358["etf"]["trend"]["available_sessions"], 2)
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
