"""Tier 4 Scenario 1 — Full Static API Export & OCI Validator Contract (OPS-C1).

Runs the real `scripts/export_static_api.py` CLI against an isolated combined ETF + Valuation
SQLite database, validates local manifest files via `scripts/ops/oci_pipeline.py`, splices
the real exported ETF/Valuation/8358 assets into a 1,800-stock OCI contract directory to run
`_validate_site_contract()` and `validate_site_directory()`, and proves negative rejections
(unauthorized `/api/stocks/*` URL, NaN JSON, symlink, `<20` recommendations, non-ready toolkit).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import build_oci_1800_site_dir
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_combined_export_db,
)
from tests_e2e.helpers.contracts import (
    assert_all_finite,
    load_strict_json,
    run_python_cli_or_fail,
)


class TestT4S1FullExportAndOciValidator(unittest.TestCase):
    """End-to-end full static export + OCI validator compliance + negative gate tests."""

    _tmp: tempfile.TemporaryDirectory[str]
    _tmp_dir: Path
    _db_path: Path
    _real_site_dir: Path
    _real_static_dir: Path
    _oci_site_dir: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="t4_s1_oci_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls._tmp_dir = Path(cls._tmp.name)
        cls._db_path = cls._tmp_dir / "combined.db"
        build_combined_export_db(cls._db_path)

        cls._real_site_dir = cls._tmp_dir / "real_site"
        cls._real_static_dir = cls._real_site_dir / "static-api"
        proc = run_python_cli_or_fail(
            unittest.TestCase(),
            "scripts/export_static_api.py",
            [
                "--out", str(cls._real_static_dir),
                "--refresh-mode", "none",
                "--skip-refresh",
                "--min-stock-count", "0",
                "--required-stock-id", "8358",
                "--stock-workers", "1",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{cls._db_path}"},
            context="T4S1 export_static_api",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"export_static_api failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

        cls._oci_site_dir = cls._tmp_dir / "oci_1800_site"
        build_oci_1800_site_dir(
            cls._oci_site_dir,
            cls._real_static_dir,
            expected_session=ETF_AS_OF,
            deployment_kind="full",
        )

    def test_full_static_export_passes_local_manifest_and_oci_1800_contract(self) -> None:
        from scripts.ops.oci_pipeline import (
            _validate_local_manifest_files,
            validate_site_directory,
        )

        # 1. Real exported directory passes strict local manifest file validation (zero NaN/empty/symlink/escaping)
        real_manifest = load_strict_json(self._real_static_dir / "_manifest.json")
        file_count = _validate_local_manifest_files(self._real_static_dir, real_manifest["urls"])
        self.assertEqual(file_count, len(real_manifest["urls"]))
        self.assertLess(file_count, 20_000, "Pages hard 20,000-file budget violated")

        # 2. Verify zero unauthorized /api/stocks/* URLs and zero standalone /api/valuation/{sid}
        allowed_stock_re = re.compile(
            r"^/api/stocks/[^/?]+/(analysis|kline\?limit=(360|200|120)&tf=(D|W|M))$"
        )
        for entry in real_manifest["urls"]:
            u = str(entry["url"])
            if u.startswith("/api/stocks/"):
                self.assertRegex(u, allowed_stock_re, f"OPS-C1: Unauthorized /api/stocks/* static URL: {u}")
            if u.startswith("/api/valuation/"):
                self.assertIn(
                    u,
                    {"/api/valuation/detail-index?quarters=8", "/api/valuation/review-queue"},
                    f"OPS-C1: Unauthorized per-stock valuation static URL: {u}",
                )

        # 3. Full 1,800-stock spliced site containing real ETF + Valuation + 8358 passes OCI validate_site_directory!
        summary = validate_site_directory(
            self._oci_site_dir,
            expected_session=ETF_AS_OF,
            deployment_kind="full",
            required_stock_id="8358",
        )
        assert_all_finite(self, summary)

    def test_full_static_export_includes_new_etf_and_valuation_optimization_contracts(self) -> None:
        real_manifest = load_strict_json(self._real_static_dir / "_manifest.json")
        by_url = {e["url"]: e["file"] for e in real_manifest["urls"]}

        # ETF-F6: +1 market-wide asset /api/etf/top-holdings?only_active=false
        self.assertIn(
            "/api/etf/top-holdings?only_active=false",
            by_url,
            "ETF-F6: Full static export must include /api/etf/top-holdings?only_active=false",
        )
        # ETF-F3: All 52 tracked ETFs with score_breakdown
        recs = load_strict_json(self._real_static_dir / by_url["/api/etf/recommendations"])
        self.assertEqual(len(recs["items"]), 52)
        self.assertIn("score_breakdown", recs["items"][0])

        # ETF-F4: 8358 analysis embeds recent_exits & exited_etf_count
        ana_8358 = load_strict_json(self._real_static_dir / by_url["/api/stocks/8358/analysis"])
        self.assertIn("recent_exits", ana_8358["etf"])
        self.assertEqual(ana_8358["etf"]["exited_etf_count"], 2)

        # V-ACC-08: Valuation list & 8358 analysis share derived fields
        val_list = load_strict_json(
            self._real_static_dir / by_url["/api/valuation?sort=stock_id&direction=asc&limit=5000"]
        )
        row_8358 = next(x for x in val_list["items"] if x["stock_id"] == "8358")
        for key in ("fair_price", "upside_to_fair_pct", "pb_ratio", "dividend_yield", "quality_flags"):
            self.assertIn(key, row_8358, f"V-ACC-08: Static valuation row missing '{key}'")

    def test_oci_validator_negative_rejections_bogus_url_nan_symlink_and_bad_etf(self) -> None:
        from scripts.ops.oci_pipeline import (
            _validate_local_manifest_files,
            _validate_site_contract,
            validate_site_directory,
        )

        # Case 1: Unauthorized /api/stocks/8358/etf URL MUST fail _validate_site_contract!
        bad_dir = self._tmp_dir / "neg_bogus_url"
        shutil.copytree(self._oci_site_dir, bad_dir)
        m_path = bad_dir / "static-api" / "_manifest.json"
        m = json.loads(m_path.read_text(encoding="utf-8"))
        (bad_dir / "static-api" / "api_stocks_8358_etf.json").write_text("{}", encoding="utf-8")
        m["urls"].append({"url": "/api/stocks/8358/etf", "file": "api_stocks_8358_etf.json", "source": "computed"})
        m["count"] = len(m["urls"])
        m_path.write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            validate_site_directory(bad_dir, expected_session=ETF_AS_OF, deployment_kind="full", required_stock_id="8358")

        # Case 2: NaN JSON file MUST fail _validate_local_manifest_files!
        nan_dir = self._tmp_dir / "neg_nan"
        nan_dir.mkdir()
        (nan_dir / "bad.json").write_text('{"score": NaN}', encoding="utf-8")
        with self.assertRaises((RuntimeError, ValueError)):
            _validate_local_manifest_files(nan_dir, [{"url": "/api/health", "file": "bad.json", "source": "computed"}])

        # Case 3: Symlinked JSON file MUST fail _validate_local_manifest_files!
        sym_dir = self._tmp_dir / "neg_sym"
        sym_dir.mkdir()
        outside = self._tmp_dir / "ext.json"
        outside.write_text('{"ok": true}', encoding="utf-8")
        os.symlink(outside, sym_dir / "link.json")
        with self.assertRaises(RuntimeError):
            _validate_local_manifest_files(sym_dir, [{"url": "/api/health", "file": "link.json", "source": "computed"}])

        # Case 4: <20 recommendations OR non-ready toolkit MUST fail _validate_site_contract!
        base_m = json.loads((self._oci_site_dir / "static-api" / "_manifest.json").read_text(encoding="utf-8"))
        file_by_url = {e["url"]: e["file"] for e in base_m["urls"]}

        def load_asset_low_recs(filename: str) -> dict[str, object]:
            if filename == file_by_url["/api/etf/recommendations"]:
                return {"as_of": ETF_AS_OF, "count": 5, "items": [{} for _ in range(5)]}
            return json.loads((self._oci_site_dir / "static-api" / filename).read_text(encoding="utf-8"))

        with self.assertRaises(RuntimeError):
            _validate_site_contract(
                base_m,
                load_asset_low_recs,
                expected_session=ETF_AS_OF,
                deployment_kind="full",
                required_stock_id="8358",
            )

        def load_asset_bad_toolkit(filename: str) -> dict[str, object]:
            if filename == file_by_url["/api/etf/toolkit"]:
                return {
                    "availability": {
                        "performance": "stale",
                        "similarity": "ready",
                        "dividend_calendar": "ready",
                        "retirement_calculator": "ready",
                        "performance_current_ratio": 0.5,
                        "performance_expected_date": ETF_AS_OF,
                        "dividend_covered_etf_count": 10,
                        "dividend_tracked_etf_count": 52,
                    }
                }
            return json.loads((self._oci_site_dir / "static-api" / filename).read_text(encoding="utf-8"))

        with self.assertRaises(RuntimeError):
            _validate_site_contract(
                base_m,
                load_asset_bad_toolkit,
                expected_session=ETF_AS_OF,
                deployment_kind="full",
                required_stock_id="8358",
            )


if __name__ == "__main__":
    unittest.main()
