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


if __name__ == "__main__":
    unittest.main()
