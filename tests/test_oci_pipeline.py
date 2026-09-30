import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.ops.oci_pipeline import (
    EXPECTED_STRATEGY_FAMILY_IDS,
    EXPECTED_STRATEGY_MODEL_VERSION,
    LEGACY_STRATEGY_FAMILY_IDS,
    LEGACY_STRATEGY_MODEL_VERSION,
    _cutover_report_fingerprint,
    _persistent_publish_mode,
    _validate_data_volume_identity,
    _validate_local_manifest_files,
    _validate_site_contract,
    _validated_minimum_free_gb,
    browser_smoke_pages,
    build_runtime_environments,
    capture_resource_usage,
    deploy_candidate_with_rollback,
    deploy_pages,
    main,
    record_state,
    require_shadow_cutover_acceptance,
    require_shadow_cutover_quiescence,
    require_shadow_cutover_systemd_identity,
    run_pipeline,
    smoke_pages,
    sqlite_backup,
    stage_command,
    utc_now,
    validate_database,
    validate_site_directory,
    verify_authority,
    verify_cutover_authority_fingerprint,
    verify_cutover_runtime_fingerprint,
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
        payload = {"status": "ok"}
        if url == "/api/market/strategy-lab":
            payload["model_version"] = EXPECTED_STRATEGY_MODEL_VERSION
            payload["families"] = [{"family": family} for family in EXPECTED_STRATEGY_FAMILY_IDS]
        add(url, payload=payload)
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
        "strategy_lab_family_ids": list(EXPECTED_STRATEGY_FAMILY_IDS),
        "strategy_lab_ready_variants": 4,
        "strategy_lab_actionable_long_family_count": 1,
        "production_freshness": {"ok": True, "target_date": date},
    }
    return manifest, payloads


class OciPipelineTests(unittest.TestCase):
    def test_weekday_full_timer_starts_after_mainforce_deadline_with_runtime_margin(self):
        timer = Path("ops/oci/systemd/twn-stock-full.timer").read_text(
            encoding="utf-8"
        )
        verify_timer = Path("ops/oci/systemd/twn-stock-verify.timer").read_text(
            encoding="utf-8"
        )
        self.assertIn("OnCalendar=Mon..Fri *-*-* 18:25:00", timer)
        self.assertNotIn("OnCalendar=Mon..Fri *-*-* 17:10:00", timer)
        self.assertIn("OnCalendar=Sat *-*-* 09:30:00", timer)
        self.assertNotIn("OnCalendar=Mon..Fri *-*-* 18:20:00", verify_timer)
        self.assertIn("OnCalendar=Mon..Fri *-*-* 20:35:00", verify_timer)

        mainforce_deadline_seconds = (18 * 60 + 20) * 60
        full_start_seconds = (18 * 60 + 25) * 60
        full_deadline_seconds = (20 * 60 + 35) * 60
        timer_accuracy_seconds = 15
        self.assertGreater(full_start_seconds, mainforce_deadline_seconds)
        self.assertLessEqual(
            full_start_seconds + timer_accuracy_seconds + 7500,
            full_deadline_seconds,
        )

    def test_market_close_uses_one_bounded_persistent_writer_with_source_retries(self):
        command, report = stage_command("market-close", "python", Path("run"))
        self.assertEqual(report, Path("run/market-close.json"))
        self.assertIn("--attempts", command)
        self.assertEqual(command[command.index("--attempts") + 1], "3")
        self.assertIn("--retry-seconds", command)
        self.assertEqual(command[command.index("--retry-seconds") + 1], "300")

    def test_mainforce_runs_one_strict_all_market_attempt(self):
        command, report = stage_command("mainforce", "python", Path("run"))
        self.assertEqual(report, Path("run/mainforce.json"))
        self.assertEqual(command[command.index("--attempts") + 1], "1")
        self.assertEqual(command[command.index("--retry-seconds") + 1], "0")
        self.assertFalse(any("probe" in part or "budget" in part for part in command))

    def test_mainforce_backfill_uses_taipei_weekday_for_batch_size(self):
        from scripts.ops.oci_pipeline import _mainforce_backfill_limit

        self.assertEqual(
            _mainforce_backfill_limit(
                datetime(2026, 8, 1, 18, 20, tzinfo=timezone.utc)
            ),
            "240",
        )
        self.assertEqual(
            _mainforce_backfill_limit(
                datetime(2026, 8, 3, 15, 30, tzinfo=timezone.utc)
            ),
            "60",
        )

    def test_mainforce_backfill_rejects_a_naive_clock(self):
        from scripts.ops.oci_pipeline import _mainforce_backfill_limit

        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            _mainforce_backfill_limit(datetime(2026, 8, 2, 2, 20))

    def test_minimum_free_space_control_is_finite_and_cannot_drop_below_eight(self):
        self.assertEqual(_validated_minimum_free_gb(8), 8.0)
        self.assertEqual(_validated_minimum_free_gb(12.5), 12.5)
        for invalid in ("nan", "inf", "-inf", "7.99", "garbage", 0, -1):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(RuntimeError, "finite|below 8"):
                    _validated_minimum_free_gb(invalid)
        with patch.dict(os.environ, {"TWN_STOCK_MIN_FREE_GB": "1"}):
            with self.assertRaisesRegex(RuntimeError, "below 8"):
                _validated_minimum_free_gb(None)

    @unittest.skipUnless(sys.platform.startswith("linux"), "findmnt identity is a Linux contract")
    def test_data_volume_sentinel_must_match_mounted_uuid_and_label(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sentinel = root / ".twn-stock-data-volume"
            sentinel.write_text(
                "filesystem_uuid=volume-uuid\nfilesystem_label=twn-stock-data\n",
                encoding="utf-8",
            )
            sentinel.chmod(0o640)
            metadata = sentinel.stat()
            completed = SimpleNamespace(
                returncode=0,
                stdout="ext4 volume-uuid twn-stock-data\n",
                stderr="",
            )
            with patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=metadata.st_uid)), patch(
                "grp.getgrnam", return_value=SimpleNamespace(gr_gid=metadata.st_gid)
            ), patch("scripts.ops.oci_pipeline.subprocess.run", return_value=completed):
                report = _validate_data_volume_identity(root)
                self.assertEqual(report["filesystem_uuid"], "volume-uuid")

                sentinel.write_text(
                    "filesystem_uuid=other-volume\nfilesystem_label=twn-stock-data\n",
                    encoding="utf-8",
                )
                sentinel.chmod(0o640)
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    _validate_data_volume_identity(root)

    def _relative_symlink_or_skip(
        self,
        link: Path,
        target: Path,
        *,
        target_is_directory: bool,
    ) -> None:
        try:
            link.symlink_to(
                os.path.relpath(target, link.parent),
                target_is_directory=target_is_directory,
            )
        except OSError as exc:
            if os.name == "nt":
                self.skipTest(f"symlinks are unavailable on this Windows host: {exc}")
            raise

    def _cutover_temp_tree(self, directory: str) -> tuple[Path, dict[str, str]]:
        root = Path(directory)
        database_release = root / "db" / "releases" / "db-run"
        site_release = root / "site" / "releases" / "site-run" / "dist"
        static_api = site_release / "static-api"
        state = root / "state"
        database_release.mkdir(parents=True)
        static_api.mkdir(parents=True)
        state.mkdir(parents=True)

        database = database_release / "chip_strategy.db"
        manifest = static_api / "_manifest.json"
        database.write_bytes(b"sqlite-authority-v1")
        manifest.write_bytes(b'{"deployment":"shadow-v1"}\n')
        self._relative_symlink_or_skip(
            root / "db" / "current",
            database_release,
            target_is_directory=True,
        )
        self._relative_symlink_or_skip(
            root / "site" / "current",
            site_release,
            target_is_directory=True,
        )

        report_payload = {
            "status": "ready",
            "errors": [],
            "expected_latest_session": "2026-07-21",
            "current_authority": {
                "status": "success",
                "remote_verified": True,
                "database_release": database_release.name,
                "database_sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
                "site_release": site_release.parent.name,
                "site_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            },
        }
        (state / "shadow-acceptance.json").write_text(
            json.dumps(report_payload, sort_keys=True),
            encoding="utf-8",
        )
        expected = _cutover_report_fingerprint(root, not_older_than_ns=0)
        verify_cutover_authority_fingerprint(root, expected)
        return root, expected

    def test_resource_usage_captures_unit_wide_cgroup_peaks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            cgroup = root / "cgroup"
            (proc / "self").mkdir(parents=True)
            (cgroup / "system.slice" / "unit").mkdir(parents=True)
            (proc / "meminfo").write_text(
                "MemTotal:       6291456 kB\nSwapTotal:      4194304 kB\n",
                encoding="utf-8",
            )
            (proc / "self" / "cgroup").write_text(
                "0::/system.slice/unit\n",
                encoding="utf-8",
            )
            group = cgroup / "system.slice" / "unit"
            (group / "memory.peak").write_text(str(3 * 1024**3), encoding="utf-8")
            (group / "memory.current").write_text(str(512 * 1024**2), encoding="utf-8")
            (group / "memory.max").write_text(str(6 * 1024**3), encoding="utf-8")
            (group / "memory.swap.peak").write_text(str(128 * 1024**2), encoding="utf-8")
            (group / "memory.events").write_text(
                "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
                encoding="utf-8",
            )
            (group / "cpu.stat").write_text("usage_usec 1250000\n", encoding="utf-8")

            report = capture_resource_usage(proc_root=proc, cgroup_root=cgroup)

            self.assertTrue(report["available"])
            self.assertEqual(report["scope"], "cgroup-v2")
            self.assertEqual(report["memory_peak_ratio"], 0.5)
            self.assertEqual(report["cpu_usage_seconds"], 1.25)
            self.assertEqual(report["oom_kill_count"], 0)

    def test_resource_usage_malformed_cgroup_is_fail_soft(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "proc" / "self").mkdir(parents=True)
            (root / "cgroup").mkdir()
            (root / "proc" / "meminfo").write_text("MemTotal: 1024 kB\n", encoding="utf-8")
            (root / "proc" / "self" / "cgroup").write_text("malformed\n", encoding="utf-8")
            report = capture_resource_usage(
                proc_root=root / "proc",
                cgroup_root=root / "cgroup",
            )
            self.assertFalse(report["available"])
            self.assertIn("unified cgroup", report["error"])

    def test_resource_usage_cloud_run_uses_terminal_success_maxrss_upper_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            cgroup = root / "cgroup"
            (proc / "self").mkdir(parents=True)
            cgroup.mkdir()
            (proc / "meminfo").write_text(
                "MemTotal:       8388608 kB\nSwapTotal:            0 kB\n",
                encoding="utf-8",
            )
            (proc / "self" / "cgroup").write_text("0::/\n", encoding="utf-8")
            fake_resource = SimpleNamespace(
                RUSAGE_SELF=0,
                RUSAGE_CHILDREN=-1,
                getrusage=lambda target: SimpleNamespace(
                    ru_utime=1.0,
                    ru_stime=0.5,
                    ru_maxrss=512 * 1024 if target == 0 else 6 * 1024 * 1024,
                ),
            )
            with patch.dict(os.environ, {"CLOUD_RUN_JOB": "twn-stock-full"}), patch.dict(
                sys.modules, {"resource": fake_resource}
            ):
                report = capture_resource_usage(
                    proc_root=proc,
                    cgroup_root=cgroup,
                    terminal_success=True,
                )

            self.assertTrue(report["available"])
            self.assertEqual(report["scope"], "process-tree-rusage-upper-bound")
            self.assertEqual(report["memory_peak_bytes"], int(6.5 * 1024**3))
            self.assertEqual(report["memory_peak_ratio"], 0.8125)
            self.assertEqual(report["swap_peak_bytes"], 0)
            self.assertIsNone(report["oom_count"])

            with patch.dict(os.environ, {"CLOUD_RUN_JOB": "twn-stock-full"}), patch.dict(
                sys.modules, {"resource": fake_resource}
            ):
                failed_report = capture_resource_usage(
                    proc_root=proc,
                    cgroup_root=cgroup,
                    terminal_success=False,
                )
            self.assertFalse(failed_report["available"])

    def test_resource_usage_cloud_run_mainforce_includes_live_supervisor_peak(self):
        from scripts.ops.mainforce_window import CHILD_MARKER, SUPERVISOR_PID_ENV

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            cgroup = root / "cgroup"
            # In Cloud Run the Python window supervisor can be the container's
            # real PID 1; the child must still prove getppid/status identity.
            supervisor_pid = 1
            (proc / "self").mkdir(parents=True)
            (proc / str(supervisor_pid)).mkdir(parents=True)
            cgroup.mkdir()
            (proc / "meminfo").write_text(
                "MemTotal:       4194304 kB\nSwapTotal:            0 kB\n",
                encoding="utf-8",
            )
            (proc / "self" / "cgroup").write_text("0::/\n", encoding="utf-8")
            (proc / str(supervisor_pid) / "status").write_text(
                "Name:\tpython\nPid:\t1\nVmHWM:\t262144 kB\n",
                encoding="utf-8",
            )
            fake_resource = SimpleNamespace(
                RUSAGE_SELF=0,
                RUSAGE_CHILDREN=-1,
                getrusage=lambda target: SimpleNamespace(
                    ru_utime=1.0,
                    ru_stime=0.5,
                    ru_maxrss=256 * 1024 if target == 0 else 2 * 1024 * 1024,
                ),
            )
            with patch.dict(
                os.environ,
                {
                    "CLOUD_RUN_JOB": "twn-stock-mainforce",
                    CHILD_MARKER: "1",
                    SUPERVISOR_PID_ENV: str(supervisor_pid),
                },
            ), patch("scripts.ops.oci_pipeline.os.getppid", return_value=supervisor_pid), patch.dict(
                sys.modules, {"resource": fake_resource}
            ):
                report = capture_resource_usage(
                    proc_root=proc,
                    cgroup_root=cgroup,
                    terminal_success=True,
                )

            self.assertTrue(report["available"])
            self.assertEqual(report["scope"], "process-tree-rusage-upper-bound")
            self.assertEqual(report["memory_peak_bytes"], int(2.5 * 1024**3))
            self.assertEqual(report["memory_peak_ratio"], 0.625)
            self.assertEqual(
                report["memory_peak_semantics"],
                "supervisor_maxrss_plus_parent_maxrss_plus_"
                "max_waited_child_maxrss_upper_bound",
            )
            self.assertEqual(
                report["process"]["supervisor_peak_rss_bytes"], 256 * 1024**2
            )
            self.assertEqual(report["process"]["supervisor_pid"], supervisor_pid)

    def test_resource_usage_cloud_run_mainforce_rejects_stale_supervisor_pid(self):
        from scripts.ops.mainforce_window import CHILD_MARKER, SUPERVISOR_PID_ENV

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            cgroup = root / "cgroup"
            (proc / "self").mkdir(parents=True)
            cgroup.mkdir()
            (proc / "meminfo").write_text(
                "MemTotal:       4194304 kB\nSwapTotal:            0 kB\n",
                encoding="utf-8",
            )
            (proc / "self" / "cgroup").write_text("0::/\n", encoding="utf-8")
            fake_resource = SimpleNamespace(
                RUSAGE_SELF=0,
                RUSAGE_CHILDREN=-1,
                getrusage=lambda target: SimpleNamespace(
                    ru_utime=1.0,
                    ru_stime=0.5,
                    ru_maxrss=256 * 1024 if target == 0 else 2 * 1024 * 1024,
                ),
            )
            with patch.dict(
                os.environ,
                {
                    "CLOUD_RUN_JOB": "twn-stock-mainforce",
                    CHILD_MARKER: "1",
                    SUPERVISOR_PID_ENV: "321",
                },
            ), patch("scripts.ops.oci_pipeline.os.getppid", return_value=654), patch.dict(
                sys.modules, {"resource": fake_resource}
            ):
                report = capture_resource_usage(
                    proc_root=proc,
                    cgroup_root=cgroup,
                    terminal_success=True,
                )

            self.assertFalse(report["available"])
            self.assertIn("does not match the live parent", report["process"]["supervisor_error"])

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

    def test_full_site_contract_accepts_chart_anchors_outside_market_universe(self):
        manifest, payloads = site_fixture()
        anchor_id = "0056"
        for tf, limit in (("D", 360), ("W", 200), ("M", 120)):
            url = f"/api/stocks/{anchor_id}/kline?limit={limit}&tf={tf}"
            manifest["urls"].append(
                {
                    "url": url,
                    "file": f"anchor-{tf}.json",
                    "source": "computed",
                }
            )
            payloads[url] = {
                "stock_id": anchor_id,
                "tf": tf,
                "count": 1,
                "bars": [{"date": "2026-07-21", "close": 40.0}],
            }
        analysis_url = f"/api/stocks/{anchor_id}/analysis"
        manifest["urls"].append(
            {
                "url": analysis_url,
                "file": "anchor-analysis.json",
                "source": "computed",
            }
        )
        payloads[analysis_url] = {"stock_id": anchor_id}
        manifest["count"] = len(manifest["urls"])
        manifest["exported_stock_count"] += 1
        manifest["static_taiwan_chart_stock_count"] = (
            manifest["market_stock_count"] + 1
        )
        manifest["static_taiwan_chart_anchor_ids"] = [anchor_id]
        manifest["expected_taiwan_stock_asset_count"] += 4

        result = _validate_site_contract(
            manifest,
            payloads.__getitem__,
            expected_session="2026-07-21",
            deployment_kind="full",
            required_stock_id="8358",
        )
        self.assertEqual(
            result["taiwan_asset_count"],
            manifest["expected_taiwan_stock_asset_count"],
        )

        manifest["static_taiwan_chart_stock_count"] += 1
        manifest["exported_stock_count"] += 1
        with self.assertRaisesRegex(RuntimeError, "anchors are inconsistent"):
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

    def test_new_candidate_requires_exact_manifest_and_asset_family_ids(self):
        manifest, payloads = site_fixture()

        def validate():
            return _validate_site_contract(
                manifest,
                payloads.__getitem__,
                expected_session="2026-07-21",
                deployment_kind="full",
                required_stock_id="8358",
            )

        for family_ids in (
            list(EXPECTED_STRATEGY_FAMILY_IDS[:-1]),
            [*EXPECTED_STRATEGY_FAMILY_IDS, "unexpected"],
            [*EXPECTED_STRATEGY_FAMILY_IDS[:-1], EXPECTED_STRATEGY_FAMILY_IDS[0]],
        ):
            with self.subTest(manifest_ids=family_ids):
                manifest["strategy_lab_family_ids"] = family_ids
                with self.assertRaisesRegex(RuntimeError, "exact family IDs"):
                    validate()
        manifest["strategy_lab_family_ids"] = list(EXPECTED_STRATEGY_FAMILY_IDS)
        strategy_file = next(
            row["file"] for row in manifest["urls"] if row["url"] == "/api/market/strategy-lab"
        )
        original_families = payloads[strategy_file]["families"]
        payloads[strategy_file]["families"] = original_families[:-2] + [original_families[0]]
        with self.assertRaisesRegex(RuntimeError, "asset family IDs"):
            validate()
        payloads[strategy_file]["families"] = original_families
        payloads[strategy_file]["model_version"] = LEGACY_STRATEGY_MODEL_VERSION
        with self.assertRaisesRegex(RuntimeError, "model version"):
            validate()

    def test_rollback_accepts_prior_seven_family_site_but_new_candidate_does_not(self):
        manifest, payloads = site_fixture()
        manifest.pop("strategy_lab_family_ids")
        strategy_file = next(
            row["file"] for row in manifest["urls"] if row["url"] == "/api/market/strategy-lab"
        )
        payloads[strategy_file]["families"] = [
            {"family": family} for family in LEGACY_STRATEGY_FAMILY_IDS
        ]
        payloads[strategy_file]["model_version"] = LEGACY_STRATEGY_MODEL_VERSION
        result = _validate_site_contract(
            manifest, payloads.__getitem__,
            expected_session="2026-07-21", deployment_kind="rollback", required_stock_id="8358",
        )
        self.assertEqual(result["deployment_kind"], "rollback")
        with self.assertRaisesRegex(RuntimeError, "exact family IDs"):
            _validate_site_contract(
                manifest, payloads.__getitem__,
                expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358",
            )
        sealed_source = _validate_site_contract(
            manifest, payloads.__getitem__,
            expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358",
            allow_legacy_strategy_families=True,
        )
        self.assertEqual(sealed_source["deployment_kind"], "full")
        manifest["incremental_updates"] = {"etf": {"as_of": "2026-07-21"}}
        incremental = _validate_site_contract(
            manifest, payloads.__getitem__,
            expected_session="2026-07-21", deployment_kind="etf", required_stock_id="8358",
        )
        self.assertEqual(incremental["deployment_kind"], "etf")
        manifest["strategy_lab_family_ids"] = None
        with self.assertRaisesRegex(RuntimeError, "exact family IDs"):
            _validate_site_contract(
                manifest, payloads.__getitem__,
                expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358",
                allow_legacy_strategy_families=True,
            )
        manifest["strategy_lab_family_ids"] = list(EXPECTED_STRATEGY_FAMILY_IDS)
        with self.assertRaisesRegex(RuntimeError, "model version"):
            _validate_site_contract(
                manifest, payloads.__getitem__,
                expected_session="2026-07-21", deployment_kind="full", required_stock_id="8358",
                allow_legacy_strategy_families=True,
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

    def test_v8_sealed_restore_and_incremental_transition_do_not_authorize_new_full(self):
        manifest, payloads = site_fixture()
        manifest.pop("strategy_lab_family_ids")
        strategy_file = next(
            row["file"] for row in manifest["urls"] if row["url"] == "/api/market/strategy-lab"
        )
        payloads[strategy_file].update(
            model_version="warrant-brother-open-data-v8",
            families=[{"family": family} for family in LEGACY_STRATEGY_FAMILY_IDS],
        )
        arguments = dict(expected_session="2026-07-21", required_stock_id="8358")
        with self.assertRaisesRegex(RuntimeError, "exact family IDs"):
            _validate_site_contract(
                manifest, payloads.__getitem__, deployment_kind="full", **arguments,
            )
        restored = _validate_site_contract(
            manifest, payloads.__getitem__, deployment_kind="full",
            allow_legacy_strategy_families=True, **arguments,
        )
        self.assertEqual(restored["deployment_kind"], "full")
        manifest["incremental_updates"] = {"etf": {"as_of": "2026-07-21"}}
        patched = _validate_site_contract(
            manifest, payloads.__getitem__, deployment_kind="etf", **arguments,
        )
        self.assertEqual(patched["deployment_kind"], "etf")

    def test_v8_legacy_compatibility_requires_absent_ids_exact_model_and_seven_unique_families(self):
        for invalid in ("declared_ids", "unknown_model", "duplicate_family", "missing_family", "extra_family"):
            with self.subTest(invalid=invalid):
                manifest, payloads = site_fixture()
                manifest.pop("strategy_lab_family_ids")
                strategy_file = next(
                    row["file"] for row in manifest["urls"] if row["url"] == "/api/market/strategy-lab"
                )
                strategy = payloads[strategy_file]
                strategy.update(
                    model_version="warrant-brother-open-data-v8",
                    families=[{"family": family} for family in LEGACY_STRATEGY_FAMILY_IDS],
                )
                if invalid == "declared_ids":
                    manifest["strategy_lab_family_ids"] = None
                elif invalid == "unknown_model":
                    strategy["model_version"] = "warrant-brother-open-data-v80"
                elif invalid == "duplicate_family":
                    strategy["families"][-1] = strategy["families"][0]
                elif invalid == "missing_family":
                    strategy["families"].pop()
                else:
                    strategy["families"].append({"family": "unexpected"})
                for kind in ("full", "etf"):
                    with self.subTest(deployment_kind=kind), self.assertRaisesRegex(RuntimeError, "exact family IDs"):
                        _validate_site_contract(
                            manifest, payloads.__getitem__, expected_session="2026-07-21",
                            deployment_kind=kind, required_stock_id="8358",
                            allow_legacy_strategy_families=True,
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

    def test_pages_deploy_uses_writable_run_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            read_only_repo = root / "app"
            site = root / "site"
            log_path = root / "runs" / "run-1" / "cloudflare-deploy.log"
            read_only_repo.mkdir()
            site.mkdir()
            env = {
                "CLOUDFLARE_API_TOKEN": "token",
                "CLOUDFLARE_ACCOUNT_ID": "account",
            }
            with patch("scripts.ops.oci_pipeline.run_command") as run_mock:
                deploy_pages(
                    site,
                    project="project",
                    branch="shadow",
                    repo=read_only_repo,
                    env=env,
                    log_path=log_path,
                )
            self.assertEqual(run_mock.call_args.kwargs["cwd"], log_path.parent)
            self.assertNotEqual(run_mock.call_args.kwargs["cwd"], read_only_repo)
            self.assertTrue(log_path.parent.is_dir())

    def test_pages_smoke_retries_transient_edge_failure(self):
        html = b'<html><div id="app"></div><script src="/assets/app-hash.js"></script></html>'
        manifest = b'{"urls":[]}'
        responses = [
            urllib.error.URLError("transient 522"),
            (html, "text/html"),
            (html, "text/html"),
            (html, "text/html"),
            (b"asset", "application/javascript"),
            (manifest, "application/json"),
        ]

        def fetch(_url):
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        with patch("scripts.ops.oci_pipeline._fetch_bytes", side_effect=fetch), patch(
            "scripts.ops.oci_pipeline._validate_site_contract",
            return_value={"exported_stock_count": 1975},
        ), patch("scripts.ops.oci_pipeline.time.sleep") as sleep_mock:
            result = smoke_pages(
                "https://example.invalid",
                attempts=2,
                retry_delay_seconds=0,
            )

        self.assertEqual(result["attempt"], 2)
        sleep_mock.assert_called_once_with(0)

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

    def test_main_rechecks_cutover_quiescence_and_fingerprint_inside_writer_lock(self):
        events: list[str] = []
        fingerprint = {
            "database_release": "db-run",
            "database_sha256": "a" * 64,
            "site_release": "site-run",
            "site_manifest_sha256": "b" * 64,
        }
        args = SimpleNamespace(root=Path("/srv/twn-stock"), command="run")

        @contextmanager
        def fake_lock(_path):
            events.append("lock-enter")
            yield
            events.append("lock-exit")

        def prelock(value):
            events.append("prelock-gate")
            value._shadow_cutover_fingerprint = fingerprint

        with patch("scripts.ops.oci_pipeline.parse_args", return_value=args), patch(
            "scripts.ops.oci_pipeline.validate_data_root"
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_acceptance",
            side_effect=prelock,
        ), patch(
            "scripts.ops.oci_pipeline.exclusive_lock",
            new=fake_lock,
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_quiescence",
            side_effect=lambda: events.append("inside-quiescence"),
        ), patch(
            "scripts.ops.oci_pipeline.verify_cutover_authority_fingerprint",
            side_effect=lambda _root, _fingerprint: events.append("inside-fingerprint"),
        ), patch(
            "scripts.ops.oci_pipeline.verify_cutover_runtime_fingerprint",
            side_effect=lambda _args, _fingerprint: events.append("inside-runtime"),
        ), patch(
            "scripts.ops.oci_pipeline.run_pipeline",
            side_effect=lambda _args: events.append("run") or 0,
        ):
            self.assertEqual(main([]), 0)
        self.assertEqual(
            events,
            [
                "prelock-gate",
                "lock-enter",
                "inside-quiescence",
                "inside-fingerprint",
                "inside-runtime",
                "run",
                "lock-exit",
            ],
        )

    def test_one_shot_production_cutover_requires_fresh_shadow_acceptance(self):
        args = SimpleNamespace(
            command="run",
            stage="full",
            publish="production",
            root=Path("/srv/twn-stock"),
            repo=Path("/opt/twn-stock/current"),
            python=Path("/opt/twn-stock/runtime/venv/bin/python"),
        )
        with patch(
            "scripts.ops.oci_pipeline._persistent_publish_mode", return_value="shadow"
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_systemd_identity"
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_quiescence"
        ), patch(
            "scripts.ops.oci_pipeline.subprocess.run",
            return_value=SimpleNamespace(returncode=1),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "five-session shadow acceptance"):
                require_shadow_cutover_acceptance(args)
        command = run.call_args.args[0]
        self.assertIn("oci_shadow_acceptance.py", command[1])
        self.assertEqual(command[2], "require-ready")

        with patch(
            "scripts.ops.oci_pipeline._persistent_publish_mode", return_value="production"
        ), patch(
            "scripts.ops.oci_pipeline.subprocess.run"
        ) as run:
            require_shadow_cutover_acceptance(args)
            run.assert_not_called()

        with patch(
            "scripts.ops.oci_pipeline._persistent_publish_mode", return_value="none"
        ):
            with self.assertRaisesRegex(RuntimeError, "must be shadow"):
                require_shadow_cutover_acceptance(args)

        args.stage = "market-close"
        with patch(
            "scripts.ops.oci_pipeline._persistent_publish_mode", return_value="shadow"
        ), patch(
            "scripts.ops.oci_pipeline.subprocess.run"
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "must use the full stage"):
                require_shadow_cutover_acceptance(args)
            run.assert_not_called()

        args.stage = "full"
        fingerprint = {
            "database_release": "db-run",
            "database_sha256": "a" * 64,
            "site_release": "site-run",
            "site_manifest_sha256": "b" * 64,
        }
        with patch(
            "scripts.ops.oci_pipeline._persistent_publish_mode", return_value="shadow"
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_systemd_identity"
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_quiescence"
        ), patch(
            "scripts.ops.oci_pipeline.subprocess.run",
            return_value=SimpleNamespace(returncode=0),
        ), patch(
            "scripts.ops.oci_pipeline._cutover_report_fingerprint",
            return_value=fingerprint,
        ), patch(
            "scripts.ops.oci_pipeline.verify_cutover_authority_fingerprint"
        ) as verify:
            require_shadow_cutover_acceptance(args)
        self.assertEqual(args._shadow_cutover_fingerprint, fingerprint)
        verify.assert_called_once()

    def test_cutover_run_persists_the_consumed_acceptance_fingerprint(self):
        fingerprint = {
            "acceptance_report_sha256": "c" * 64,
            "expected_latest_session": "2026-07-21",
            "database_release": "db-run",
            "database_sha256": "a" * 64,
            "site_release": "site-run",
            "site_manifest_sha256": "b" * 64,
            "repo_path": "/opt/twn-stock/releases/reviewed-sha",
            "python_path": "/opt/twn-stock/runtime/releases/reviewed-sha/venv/bin/python",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            repo = Path(directory) / "repo"
            root.mkdir()
            repo.mkdir()
            args = SimpleNamespace(
                root=root,
                repo=repo,
                stage="full",
                publish="production",
                _shadow_cutover_fingerprint=fingerprint,
                _lock_wait_seconds=0.25,
            )
            with patch(
                "scripts.ops.oci_pipeline.validate_data_root", return_value={"free_gb": 20}
            ), patch(
                "scripts.ops.oci_pipeline.sqlite_backup",
                side_effect=RuntimeError("stop after the initial record"),
            ), patch(
                "scripts.ops.oci_pipeline.capture_resource_usage",
                return_value={"available": False},
            ), patch(
                "builtins.print"
            ):
                self.assertEqual(run_pipeline(args), 1)
            with closing(sqlite3.connect(root / "state" / "ops.db")) as db:
                stored = json.loads(
                    db.execute("SELECT report_json FROM pipeline_runs").fetchone()[0]
                )
            self.assertEqual(stored["status"], "failed")
            self.assertEqual(stored["cutover_acceptance_fingerprint"], fingerprint)

    def test_persistent_publish_mode_requires_one_safe_declared_value(self):
        with tempfile.TemporaryDirectory() as directory:
            controls = Path(directory) / "pipeline.env"
            controls.write_text("TWN_STOCK_PUBLISH=shadow\n", encoding="utf-8")
            self.assertEqual(_persistent_publish_mode(controls), "shadow")

            controls.write_text(
                "TWN_STOCK_PUBLISH=shadow\nTWN_STOCK_PUBLISH=production\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "unique valid"):
                _persistent_publish_mode(controls)

            controls.write_text("TWN_STOCK_PUBLISH=invalid\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unique valid"):
                _persistent_publish_mode(controls)

    def test_cutover_quiescence_rejects_pending_systemd_jobs(self):
        def unit_state(command, **_kwargs):
            unit = command[2]
            timer = unit.endswith(".timer")
            job = "42 start" if unit == "twn-stock-backup.timer" else ""
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "LoadState=loaded\nActiveState=inactive\n"
                    f"UnitFileState={'disabled' if timer else 'static'}\nJob={job}\n"
                ),
            )

        with patch("scripts.ops.oci_pipeline.subprocess.run", side_effect=unit_state):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                require_shadow_cutover_quiescence()

    def test_cutover_requires_the_dedicated_systemd_cgroup(self):
        with patch(
            "scripts.ops.oci_pipeline.capture_resource_usage",
            return_value={
                "available": True,
                "scope": "cgroup-v2",
                "cgroup_path": "/system.slice/twn-stock@cutover.service",
            },
        ):
            require_shadow_cutover_systemd_identity()
        with patch(
            "scripts.ops.oci_pipeline.capture_resource_usage",
            return_value={
                "available": True,
                "scope": "cgroup-v2",
                "cgroup_path": "/user.slice/session.scope",
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "dedicated"):
                require_shadow_cutover_systemd_identity()

    def test_cutover_quiescence_requires_disabled_inactive_writer_timers(self):
        def unit_state(command, **_kwargs):
            unit = command[2]
            timer = unit.endswith(".timer")
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "LoadState=loaded\nActiveState=inactive\n"
                    f"UnitFileState={'disabled' if timer else 'static'}\nJob=\n"
                ),
            )

        with patch("scripts.ops.oci_pipeline.subprocess.run", side_effect=unit_state):
            require_shadow_cutover_quiescence()

        def one_active(command, **kwargs):
            result = unit_state(command, **kwargs)
            if command[2] == "twn-stock-full.timer":
                result.stdout = "LoadState=loaded\nActiveState=active\nUnitFileState=enabled\nJob=\n"
            return result

        with patch("scripts.ops.oci_pipeline.subprocess.run", side_effect=one_active):
            with self.assertRaisesRegex(RuntimeError, "disable and stop"):
                require_shadow_cutover_quiescence()

    def test_cutover_authority_fingerprint_rejects_relative_symlink_escape(self):
        for authority in ("database", "site"):
            with self.subTest(authority=authority), tempfile.TemporaryDirectory() as directory:
                root, expected = self._cutover_temp_tree(directory)
                if authority == "database":
                    link = root / "db" / "current"
                    escaped = root / "outside-db-release"
                    escaped.mkdir()
                    (escaped / "chip_strategy.db").write_bytes(b"sqlite-authority-v1")
                else:
                    link = root / "site" / "current"
                    escaped = root / "outside-site-release" / "dist"
                    (escaped / "static-api").mkdir(parents=True)
                    (escaped / "static-api" / "_manifest.json").write_bytes(
                        b'{"deployment":"shadow-v1"}\n'
                    )
                link.unlink()
                self._relative_symlink_or_skip(
                    link,
                    escaped,
                    target_is_directory=True,
                )
                with self.assertRaisesRegex(RuntimeError, f"{authority} authority escapes"):
                    verify_cutover_authority_fingerprint(root, expected)

    def test_cutover_authority_fingerprint_rejects_database_and_manifest_byte_drift(self):
        for artifact in ("database", "manifest"):
            with self.subTest(artifact=artifact), tempfile.TemporaryDirectory() as directory:
                root, expected = self._cutover_temp_tree(directory)
                if artifact == "database":
                    path = root / "db" / "current" / "chip_strategy.db"
                    path.write_bytes(b"sqlite-authority-v2")
                else:
                    path = root / "site" / "current" / "static-api" / "_manifest.json"
                    path.write_bytes(b'{"deployment":"shadow-v2"}\n')
                with self.assertRaisesRegex(RuntimeError, "current DB/site authority changed"):
                    verify_cutover_authority_fingerprint(root, expected)

    def test_cutover_authority_fingerprint_rejects_acceptance_report_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root, expected = self._cutover_temp_tree(directory)
            report = root / "state" / "shadow-acceptance.json"
            payload = json.loads(report.read_text(encoding="utf-8"))
            replacement = report.with_suffix(".replacement")
            replacement.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(replacement, report)

            with self.assertRaisesRegex(RuntimeError, "current DB/site authority changed"):
                verify_cutover_authority_fingerprint(root, expected)

    def test_cutover_runtime_fingerprint_rejects_symlink_retarget(self):
        for runtime_path in ("repo", "python"):
            with self.subTest(runtime_path=runtime_path), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo_a = root / "targets" / "repo-a"
                repo_b = root / "targets" / "repo-b"
                repo_a.mkdir(parents=True)
                repo_b.mkdir()
                python_a = root / "targets" / "python-a"
                python_b = root / "targets" / "python-b"
                python_a.write_bytes(b"python-a")
                python_b.write_bytes(b"python-b")
                repo_link = root / "repo-current"
                python_link = root / "python-current"
                self._relative_symlink_or_skip(
                    repo_link,
                    repo_a,
                    target_is_directory=True,
                )
                self._relative_symlink_or_skip(
                    python_link,
                    python_a,
                    target_is_directory=False,
                )
                args = SimpleNamespace(repo=repo_link, python=python_link)
                expected = {
                    "repo_path": str(repo_a.resolve()),
                    "python_path": str(python_a.resolve()),
                }
                verify_cutover_runtime_fingerprint(args, expected)

                changed_link = repo_link if runtime_path == "repo" else python_link
                changed_target = repo_b if runtime_path == "repo" else python_b
                changed_link.unlink()
                self._relative_symlink_or_skip(
                    changed_link,
                    changed_target,
                    target_is_directory=runtime_path == "repo",
                )
                with self.assertRaisesRegex(RuntimeError, "code or runtime changed"):
                    verify_cutover_runtime_fingerprint(args, expected)

    def test_cutover_report_fingerprint_requires_exact_fresh_ready_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            report = state / "shadow-acceptance.json"
            report.write_text(
                json.dumps(
                    {
                        "status": "ready",
                        "errors": [],
                        "expected_latest_session": "2026-07-21",
                        "current_authority": {
                            "status": "success",
                            "remote_verified": True,
                            "database_release": "db-run",
                            "database_sha256": "a" * 64,
                            "site_release": "site-run",
                            "site_manifest_sha256": "b" * 64,
                        },
                    }
                ),
                encoding="utf-8",
            )
            fingerprint = _cutover_report_fingerprint(root, not_older_than_ns=time.time_ns())
            self.assertEqual(fingerprint["database_release"], "db-run")
            report.write_text('{"status":"collecting"}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "no exact ready"):
                _cutover_report_fingerprint(root, not_older_than_ns=time.time_ns())


if __name__ == "__main__":
    unittest.main()
