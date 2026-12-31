"""Tier 4 Scenario 2 — Incremental `--kind etf` Static Patch & OCI ETF Deployment Gate.

Exports a full static site, mutates the isolated DB (adds a new exit on 2317 and a new buy on 8358),
runs the real `scripts/export_incremental_static.py --kind etf` CLI, verifies exited holdings
and non-ETF fields/fallback provenance/strategy families are preserved, verifies
`/api/etf/top-holdings?only_active=false`, and passes OCI `validate_site_directory(deployment_kind="etf")`.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import build_oci_1800_site_dir
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_combined_export_db,
    finalize_sqlite_file,
    open_db_session,
)
from tests_e2e.helpers.contracts import (
    assert_all_finite,
    load_strict_json,
    run_python_cli_or_fail,
)


class TestT4S2IncrementalEtfPatch(unittest.TestCase):
    """End-to-end incremental ETF static patch scenario."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t4_s2_inc_etf_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "inc_etf.db"
        build_combined_export_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_incremental_etf_patch_refreshes_exits_preserves_non_etf_and_passes_oci_gate(self) -> None:
        from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS, validate_site_directory

        site_dir = self.tmp_dir / "site"
        static_dir = site_dir / "static-api"

        # Step 1: Full static export
        proc_full = run_python_cli_or_fail(
            self,
            "scripts/export_static_api.py",
            [
                "--out", str(static_dir),
                "--refresh-mode", "none",
                "--skip-refresh",
                "--min-stock-count", "0",
                "--required-stock-id", "8358",
                "--stock-workers", "1",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{self.db_path}"},
            context="T4S2 initial full export",
        )
        self.assertEqual(proc_full.returncode, 0, f"Initial export failed:\n{proc_full.stderr}")

        # Inject a known sentinel into 8358 valuation + mark 2317 as fallback + record strategy_lab_family_ids
        manifest_path = static_dir / "_manifest.json"
        manifest_before = load_strict_json(manifest_path)
        manifest_before["strategy_lab_family_ids"] = list(EXPECTED_STRATEGY_FAMILY_IDS)
        for entry in manifest_before["urls"]:
            if entry["url"] == "/api/stocks/2317/analysis":
                entry["source"] = "fallback"
        manifest_path.write_text(json.dumps(manifest_before, ensure_ascii=False), encoding="utf-8")

        ana_8358_path = static_dir / "api_stocks_8358_analysis.json"
        ana_8358_before = load_strict_json(ana_8358_path)
        val_8358_before = ana_8358_before["valuation"]
        as_of_8358_before = ana_8358_before["as_of"]

        ana_2317_path = static_dir / "api_stocks_2317_analysis.json"
        ana_2317_before = load_strict_json(ana_2317_path)

        # Step 2: Mutate DB ETF holdings on 2026-06-30 — 00981A exits 2382 completely and buys +20,000 more 8358
        with open_db_session(self.db_path) as db:
            db.execute(
                text("DELETE FROM etf_holdings WHERE etf_id='00981A' AND date='2026-06-30' AND stock_id='2382'")
            )
            db.execute(
                text(
                    "UPDATE etf_holdings SET shares = shares + 20000 "
                    "WHERE etf_id='00981A' AND date='2026-06-30' AND stock_id='8358'"
                )
            )
            db.commit()
        finalize_sqlite_file(self.db_path)

        # Step 3: Run incremental --kind etf CLI
        proc_inc = run_python_cli_or_fail(
            self,
            "scripts/export_incremental_static.py",
            [
                "--kind", "etf",
                "--site-dir", str(site_dir),
                "--min-stock-count", "1",
                "--required-stock-id", "8358",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{self.db_path}"},
            context="T4S2 incremental etf patch",
        )
        self.assertEqual(proc_inc.returncode, 0, f"Incremental ETF patch failed:\nSTDOUT:\n{proc_inc.stdout}\nSTDERR:\n{proc_inc.stderr}")

        manifest_after = load_strict_json(manifest_path)
        assert_all_finite(self, manifest_after)
        self.assertEqual(manifest_after["strategy_lab_family_ids"], list(EXPECTED_STRATEGY_FAMILY_IDS))
        self.assertIn("etf", manifest_after.get("incremental_updates", {}))

        by_url = {e["url"]: e for e in manifest_after["urls"]}
        self.assertIn(
            "/api/etf/top-holdings?only_active=false",
            by_url,
            "ETF-F6: Incremental ETF patch must emit /api/etf/top-holdings?only_active=false",
        )
        # Fallback provenance on 2317 MUST remain untouched and never promoted!
        self.assertEqual(by_url["/api/stocks/2317/analysis"]["source"], "fallback")
        self.assertEqual(load_strict_json(ana_2317_path), ana_2317_before)

        # 8358 preserves original valuation & as_of while updating ETF net_change_shares (+30k - 120k - 80k = -170k)!
        ana_8358_after = load_strict_json(ana_8358_path)
        self.assertEqual(ana_8358_after["valuation"], val_8358_before)
        self.assertEqual(ana_8358_after["as_of"], as_of_8358_before)
        self.assertEqual(ana_8358_after["etf"]["net_change_shares"], -170_000)

        # 2382 now reflects full exit by 00981A inside recent_exits!
        ana_2382_after = load_strict_json(static_dir / "api_stocks_2382_analysis.json")
        self.assertIn("recent_exits", ana_2382_after["etf"])
        self.assertIn("00981A", {x["etf_id"] for x in ana_2382_after["etf"]["recent_exits"]})

        # Step 4: Splice patched assets into OCI 1,800-stock validator with deployment_kind="etf"
        oci_etf_dir = self.tmp_dir / "oci_etf_site"
        build_oci_1800_site_dir(
            oci_etf_dir,
            static_dir,
            expected_session=ETF_AS_OF,
            deployment_kind="etf",
        )
        summary = validate_site_directory(
            oci_etf_dir,
            expected_session=ETF_AS_OF,
            deployment_kind="etf",
            required_stock_id="8358",
        )
        assert_all_finite(self, summary)

    def test_incremental_etf_patch_rejects_empty_etf_database_without_corrupting_site(self) -> None:
        from tests_e2e.etf_valuation_opt.helpers.synthetic_db import initialize_db_file

        site_dir = self.tmp_dir / "site_neg"
        static_dir = site_dir / "static-api"
        proc_full = run_python_cli_or_fail(
            self,
            "scripts/export_static_api.py",
            [
                "--out", str(static_dir),
                "--refresh-mode", "none",
                "--skip-refresh",
                "--min-stock-count", "0",
                "--required-stock-id", "8358",
                "--stock-workers", "1",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{self.db_path}"},
            context="T4S2 neg full export",
        )
        self.assertEqual(proc_full.returncode, 0)

        empty_db = self.tmp_dir / "empty_etf.db"
        initialize_db_file(empty_db)
        before_manifest = (static_dir / "_manifest.json").read_text(encoding="utf-8")

        proc_bad = run_python_cli_or_fail(
            self,
            "scripts/export_incremental_static.py",
            [
                "--kind", "etf",
                "--site-dir", str(site_dir),
                "--min-stock-count", "1",
                "--required-stock-id", "8358",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{empty_db}"},
            context="T4S2 neg empty db patch",
        )
        self.assertNotEqual(proc_bad.returncode, 0, "Incremental ETF patch must fail closed on empty ETF database")
        self.assertEqual((static_dir / "_manifest.json").read_text(encoding="utf-8"), before_manifest)


if __name__ == "__main__":
    unittest.main()
