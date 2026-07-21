import hashlib
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.ops.oci_pipeline import (
    _validate_local_manifest_files,
    _validate_site_contract,
    browser_smoke_pages,
    build_runtime_environments,
    deploy_candidate_with_rollback,
    main,
    record_state,
    sqlite_backup,
    utc_now,
    validate_database,
    validate_site_directory,
    verify_authority,
)


def site_fixture(*, source: str = "computed", date: str = "2026-07-21"):
    stock_ids = ["8358", *(f"T{index:04d}" for index in range(1799))]
    global_ids = ["GLOB"]
    market = [
        "/api/health",
        "/api/dashboard",
        "/api/market/supply-chain-map",
        "/api/market/stock-index",
        "/api/market/strategy-lab",
    ]
    urls: list[dict[str, object]] = []
    payloads: dict[str, dict[str, object]] = {}

    def add(url: str, *, entry_source: str = "computed", payload=None) -> None:
        filename = f"asset-{len(urls)}.json"
        urls.append({"url": url, "file": filename, "source": entry_source})
        if payload is not None:
            payloads[filename] = payload

    bar = {"date": date, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100}
    for stock_id in stock_ids:
        for timeframe, limit in (("D", 360), ("W", 200), ("M", 120)):
            url = f"/api/stocks/{stock_id}/kline?limit={limit}&tf={timeframe}"
            add(
                url,
                entry_source=source,
                payload={"count": 1, "bars": [bar]} if stock_id == "8358" else None,
            )
        add(
            f"/api/stocks/{stock_id}/analysis",
            payload={"stock_id": "8358", "as_of": date} if stock_id == "8358" else None,
        )
    for stock_id in global_ids:
        for timeframe, limit in (("D", 360), ("W", 200), ("M", 120)):
            add(f"/api/stocks/{stock_id}/kline?limit={limit}&tf={timeframe}")
    for url in market:
        add(url, payload={"status": "ok"})
    recommendations_url = "/api/etf/recommendations"
    add(
        recommendations_url,
        payload={"as_of": date, "count": 20, "items": [{} for _ in range(20)]},
    )
    toolkit_url = "/api/etf/toolkit"
    add(
        toolkit_url,
        payload={
            "availability": {
                "performance": "ready",
                "similarity": "ready",
                "dividend_calendar": "ready",
                "retirement_calculator": "ready",
                "performance_current_ratio": 1.0,
                "performance_expected_date": date,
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
        "strategy_lab_family_count": 7,
        "strategy_lab_ready_variants": 4,
        "strategy_lab_actionable_long_family_count": 1,
        "production_freshness": {"ok": True, "target_date": date},
    }
    return manifest, payloads


class OciPipelineTests(unittest.TestCase):
    def test_sqlite_online_backup_is_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.db"
            destination = root / "release" / "candidate.db"
            with closing(sqlite3.connect(source)) as db:
                with db:
                    db.execute("CREATE TABLE sample(value TEXT)")
                    db.execute("INSERT INTO sample VALUES('authority')")
            sqlite_backup(source, destination)
            with closing(sqlite3.connect(destination)) as db:
                with db:
                    db.execute("UPDATE sample SET value='candidate'")
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute("SELECT value FROM sample").fetchone()[0], "authority")
            validate_database(destination)

    def test_site_contract_rejects_small_manifest(self):
        manifest, payloads = site_fixture()
        manifest["exported_stock_count"] = 1
        with self.assertRaisesRegex(RuntimeError, "1,800"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="full",
                required_stock_id="8358",
            )

    def test_full_site_contract_requires_exact_freshness_target(self):
        manifest, payloads = site_fixture()
        result = _validate_site_contract(
            manifest,
            payloads.__getitem__,
            expected_session="2026-07-21",
            deployment_kind="full",
            required_stock_id="8358",
        )
        self.assertEqual(result["recommendation_count"], 20)
        with self.assertRaisesRegex(RuntimeError, "not current"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-22",
                deployment_kind="full",
                required_stock_id="8358",
            )

    def test_full_rejects_incremental_required_kline_sources(self):
        manifest, payloads = site_fixture(source="incremental_kline")
        with self.assertRaisesRegex(RuntimeError, "required deployed asset"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="full",
                required_stock_id="8358",
            )

    def test_market_close_accepts_incremental_kline_only_for_current_target(self):
        manifest, payloads = site_fixture(source="incremental_kline")
        manifest["incremental_updates"] = {"kline": {"as_of": "2026-07-21"}}
        result = _validate_site_contract(
            manifest,
            payloads.__getitem__,
            expected_session="2026-07-21",
            deployment_kind="kline",
            required_stock_id="8358",
        )
        self.assertEqual(result["deployment_kind"], "kline")
        manifest["incremental_updates"]["kline"]["as_of"] = "2026-07-20"
        with self.assertRaisesRegex(RuntimeError, "incremental kline"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="kline",
                required_stock_id="8358",
            )

    def test_market_close_rejects_computed_required_kline_sources(self):
        manifest, payloads = site_fixture(source="computed")
        manifest["incremental_updates"] = {"kline": {"as_of": "2026-07-21"}}
        with self.assertRaisesRegex(RuntimeError, "required deployed asset"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="kline",
                required_stock_id="8358",
            )

    def test_site_contract_rejects_missing_non_canary_stock_asset(self):
        manifest, payloads = site_fixture()
        missing_url = "/api/stocks/T0000/kline?limit=360&tf=D"
        manifest["urls"] = [row for row in manifest["urls"] if row["url"] != missing_url]
        manifest["count"] = len(manifest["urls"])
        with self.assertRaisesRegex(RuntimeError, "per-symbol assets are incomplete"):
            _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="full",
                required_stock_id="8358",
            )

    def test_local_manifest_validation_checks_every_file_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            static_dir = Path(directory) / "static-api"
            static_dir.mkdir()
            (static_dir / "one.json").write_text("{}", encoding="utf-8")
            (static_dir / "two.json").write_text("[]", encoding="utf-8")
            entries = [
                {"url": "/api/one", "file": "one.json", "source": "computed"},
                {"url": "/api/two", "file": "two.json", "source": "computed"},
            ]
            self.assertEqual(_validate_local_manifest_files(static_dir, entries), 2)

            with self.assertRaisesRegex(RuntimeError, "unsafe asset file"):
                _validate_local_manifest_files(
                    static_dir,
                    [{"url": "/api/escape", "file": "../outside.json", "source": "computed"}],
                )
            with self.assertRaisesRegex(RuntimeError, "missing"):
                _validate_local_manifest_files(
                    static_dir,
                    [{"url": "/api/missing", "file": "missing.json", "source": "computed"}],
                )

    def test_site_directory_rejects_static_root_and_manifest_symlinks_when_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            site = root / "site"
            outside_static = root / "outside-static"
            site.mkdir()
            outside_static.mkdir()
            (outside_static / "_manifest.json").write_text("{}", encoding="utf-8")
            static_link = site / "static-api"
            try:
                static_link.symlink_to(outside_static, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")
            with self.assertRaisesRegex(RuntimeError, "static API directory.*symlink"):
                validate_site_directory(
                    site,
                    expected_session=None,
                    deployment_kind="rollback",
                )

            static_link.unlink()
            static_link.mkdir()
            outside_manifest = root / "outside-manifest.json"
            outside_manifest.write_text("{}", encoding="utf-8")
            (static_link / "_manifest.json").symlink_to(outside_manifest)
            with self.assertRaisesRegex(RuntimeError, "manifest.*symlink"):
                validate_site_directory(
                    site,
                    expected_session=None,
                    deployment_kind="rollback",
                )

    def test_runtime_environment_withholds_cloudflare_credentials_from_children(self):
        work_env, deploy_env = build_runtime_environments(
            Path("/srv/twn-stock/db/releases/run/chip_strategy.db"),
            source={
                "PATH": "/usr/bin",
                "FINMIND_TOKEN": "finmind",
                "CLOUDFLARE_API_TOKEN": "secret-token",
                "CLOUDFLARE_ACCOUNT_ID": "account",
            },
        )
        self.assertNotIn("CLOUDFLARE_API_TOKEN", work_env)
        self.assertNotIn("CLOUDFLARE_ACCOUNT_ID", work_env)
        self.assertEqual(work_env["FINMIND_TOKEN"], "finmind")
        self.assertEqual(deploy_env["CLOUDFLARE_API_TOKEN"], "secret-token")
        self.assertIn("chip_strategy.db", work_env["DATABASE_URL"])

    def test_browser_smoke_removes_cloudflare_credentials_from_driver_and_chromium(self):
        playwright_context = MagicMock()
        playwright = playwright_context.__enter__.return_value
        browser = playwright.chromium.launch.return_value
        page = browser.new_page.return_value
        page.get_by_text.return_value.count.return_value = 0

        def locator(selector, **_kwargs):
            result = MagicMock()
            result.count.return_value = 1 if selector == "canvas" else 0
            if selector == "body":
                result.inner_text.return_value = "盤面 績效 配息 退休"
            return result

        page.locator.side_effect = locator
        observed_driver_env: dict[str, str | None] = {}

        def start_driver():
            observed_driver_env["token"] = os.environ.get("CLOUDFLARE_API_TOKEN")
            observed_driver_env["account"] = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
            return playwright_context

        process_env = {
            "PATH": os.environ.get("PATH", ""),
            "CLOUDFLARE_API_TOKEN": "secret-token",
            "CLOUDFLARE_ACCOUNT_ID": "secret-account",
        }
        with patch.dict(
            os.environ,
            {
                "CLOUDFLARE_API_TOKEN": "secret-token",
                "CLOUDFLARE_ACCOUNT_ID": "secret-account",
            },
            clear=False,
        ), patch("playwright.sync_api.sync_playwright", side_effect=start_driver):
            result = browser_smoke_pages(
                "https://example.invalid",
                process_env=process_env,
            )
            self.assertEqual(os.environ["CLOUDFLARE_API_TOKEN"], "secret-token")
            self.assertEqual(os.environ["CLOUDFLARE_ACCOUNT_ID"], "secret-account")

        self.assertTrue(result["ok"])
        self.assertIsNone(observed_driver_env["token"])
        self.assertIsNone(observed_driver_env["account"])
        chromium_env = playwright.chromium.launch.call_args.kwargs["env"]
        self.assertNotIn("CLOUDFLARE_API_TOKEN", chromium_env)
        self.assertNotIn("CLOUDFLARE_ACCOUNT_ID", chromium_env)

    def test_indeterminate_deploy_failure_redeploys_previous_site(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = root / "candidate"
            previous = root / "previous"
            run_dir = root / "run"
            candidate.mkdir()
            (previous / "static-api").mkdir(parents=True)
            (previous / "static-api" / "_manifest.json").write_text("{}", encoding="utf-8")
            record = {}
            env = {
                "CLOUDFLARE_API_TOKEN": "token",
                "CLOUDFLARE_ACCOUNT_ID": "account",
                "TWN_STOCK_BROWSER_SMOKE": "false",
            }
            with patch(
                "scripts.ops.oci_pipeline.deploy_pages",
                side_effect=[RuntimeError("indeterminate upload"), None],
            ) as deploy_mock, patch(
                "scripts.ops.oci_pipeline.smoke_pages",
                return_value={"ok": True},
            ), patch(
                "scripts.ops.oci_pipeline.validate_site_directory",
                return_value={"ok": True},
            ):
                with self.assertRaisesRegex(RuntimeError, "indeterminate upload"):
                    deploy_candidate_with_rollback(
                        candidate,
                        previous,
                        project="project",
                        branch="main",
                        base_url="https://example.invalid",
                        repo=root,
                        env=env,
                        run_dir=run_dir,
                        expected_session="2026-07-21",
                        expected_manifest_sha256="candidate",
                        deployment_kind="full",
                        record=record,
                    )
            self.assertEqual(deploy_mock.call_count, 2)
            self.assertEqual(record["cloudflare_rollback"]["status"], "success")
            self.assertIn("manifest_sha256", record["rollback_authority"])

    def test_missing_or_invalid_rollback_authority_blocks_first_deploy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = root / "candidate"
            candidate.mkdir()
            env = {
                "CLOUDFLARE_API_TOKEN": "token",
                "CLOUDFLARE_ACCOUNT_ID": "account",
                "TWN_STOCK_BROWSER_SMOKE": "false",
            }

            for label, previous in (
                ("missing", root / "missing"),
                ("invalid", root / "invalid"),
            ):
                if label == "invalid":
                    (previous / "static-api").mkdir(parents=True)
                    (previous / "static-api" / "_manifest.json").write_text(
                        "{}",
                        encoding="utf-8",
                    )
                with self.subTest(label=label), patch(
                    "scripts.ops.oci_pipeline.deploy_pages"
                ) as deploy_mock:
                    with self.assertRaises(RuntimeError):
                        deploy_candidate_with_rollback(
                            candidate,
                            previous,
                            project="project",
                            branch="main",
                            base_url="https://example.invalid",
                            repo=root,
                            env=env,
                            run_dir=root / "run",
                            expected_session="2026-07-21",
                            expected_manifest_sha256="candidate",
                            deployment_kind="full",
                            record={},
                        )
                    deploy_mock.assert_not_called()

    def test_verify_requires_site_authority(self):
        args = SimpleNamespace(root=Path("/missing-test-root"), required_stage="none")
        with patch("scripts.ops.oci_pipeline.validate_data_root", return_value={}), patch(
            "scripts.ops.oci_pipeline.validate_database"
        ):
            with self.assertRaisesRegex(RuntimeError, "site authority is missing"):
                verify_authority(args)

    def test_verify_requires_promoted_stage_hash_to_match_current_site(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            static_dir = root / "site" / "current" / "static-api"
            static_dir.mkdir(parents=True)
            manifest_path = static_dir / "_manifest.json"
            manifest_path.write_text('{"exported_stock_count":1800}', encoding="utf-8")
            current_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            args = SimpleNamespace(root=root, required_stage="full")
            record = {
                "run_id": "full-test",
                "stage": "full",
                "started_at": utc_now(),
                "finished_at": utc_now(),
                "status": "success",
                "database_promoted": True,
                "site_promoted": False,
                "publish_target": "shadow",
                "candidate_manifest_sha256": current_hash,
            }
            record_state(root, record)
            common_patches = (
                patch("scripts.ops.oci_pipeline.validate_data_root", return_value={}),
                patch("scripts.ops.oci_pipeline.validate_database"),
                patch("scripts.ops.oci_pipeline.validate_site_directory", return_value={}),
                patch("builtins.print"),
            )
            with common_patches[0], common_patches[1], common_patches[2], common_patches[3]:
                with self.assertRaisesRegex(RuntimeError, "no successful promoted full"):
                    verify_authority(args)

            record["site_promoted"] = True
            record["candidate_manifest_sha256"] = "wrong"
            record_state(root, record)
            with patch("scripts.ops.oci_pipeline.validate_data_root", return_value={}), patch(
                "scripts.ops.oci_pipeline.validate_database"
            ), patch("scripts.ops.oci_pipeline.validate_site_directory", return_value={}), patch(
                "builtins.print"
            ):
                with self.assertRaisesRegex(RuntimeError, "no successful promoted full"):
                    verify_authority(args)

            record["candidate_manifest_sha256"] = current_hash
            record_state(root, record)
            with patch("scripts.ops.oci_pipeline.validate_data_root", return_value={}), patch(
                "scripts.ops.oci_pipeline.validate_database"
            ), patch("scripts.ops.oci_pipeline.validate_site_directory", return_value={}), patch(
                "builtins.print"
            ):
                self.assertEqual(verify_authority(args), 0)

    def test_main_validates_mount_before_opening_lock(self):
        events: list[str] = []

        @contextmanager
        def fake_lock(_path):
            events.append("lock")
            yield

        args = SimpleNamespace(root=Path("/srv/twn-stock"), command="run")
        with patch("scripts.ops.oci_pipeline.parse_args", return_value=args), patch(
            "scripts.ops.oci_pipeline.validate_data_root",
            side_effect=lambda _root: events.append("validate"),
        ), patch("scripts.ops.oci_pipeline.exclusive_lock", new=fake_lock), patch(
            "scripts.ops.oci_pipeline.run_pipeline",
            side_effect=lambda _args: events.append("run") or 0,
        ):
            self.assertEqual(main([]), 0)
        self.assertEqual(events, ["validate", "lock", "run"])


if __name__ == "__main__":
    unittest.main()
