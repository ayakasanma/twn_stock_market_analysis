import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.ops.oci_shadow_acceptance import (
    GIB,
    _full_manifest_errors,
    _latest_backup_errors,
    build_report,
    evaluate_session,
    expected_market_sessions,
    load_backup_evidence,
    load_official_calendar,
    load_pipeline_runs,
    main as acceptance_main,
    sqlite_readonly,
)
from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS


TARGET = "2026-07-21"
SITE_MANIFEST = b'{"fixture":"shadow-acceptance"}\n'
WEEKEND_SITE_MANIFEST = b'{"fixture":"weekend-full"}\n'
SHA = hashlib.sha256(SITE_MANIFEST).hexdigest()
WEEKEND_SHA = hashlib.sha256(WEEKEND_SITE_MANIFEST).hexdigest()


def policy(required_sessions=5):
    return {
        "required_sessions": required_sessions,
        "minimum_session_stocks": 1800,
        "minimum_stock_count": 1800,
        "minimum_free_gb": 8.0,
        "expected_ocpus": 1,
        "expected_memory_gb": 6.0,
        "max_memory_peak_ratio": 0.90,
        "max_swap_peak_bytes": GIB,
        "max_lock_wait_seconds": 5.0,
        "max_full_seconds": 7500.0,
        "max_backup_seconds": 7200.0,
        "shadow_url": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
        "deadlines_taipei": {},
    }


def run_record(stage, target, start_utc, finish_utc, *, manifest_sha=SHA):
    site = stage != "mainforce"
    kind = {"market-close": "kline", "full": "full", "etf": "etf"}.get(stage)
    report = {
        "run_id": f"{target}-{stage}",
        "stage": stage,
        "started_at": start_utc,
        "finished_at": finish_utc,
        "status": "success",
        "publish_target": "shadow",
        "database_promoted": True,
        "site_promoted": site,
        "expected_session": target if site else None,
        "lock_wait_seconds": 0.1,
        "elapsed_seconds": 1200 if stage == "full" else 120,
        "storage_before": {"free_gb": 30.0, "total_gb": 50.0},
        "storage_after": {"free_gb": 29.5, "total_gb": 50.0},
        "resource_usage": {
            "available": True,
            "scope": "cgroup-v2",
            "cgroup_path": f"/system.slice/twn-stock@{stage}.service",
            "host_cpu_count": 1,
            "effective_memory_bytes": 6 * GIB,
            "memory_peak_bytes": 3 * GIB,
            "memory_peak_ratio": 0.5,
            "swap_peak_bytes": 0,
            "oom_count": 0,
            "oom_kill_count": 0,
            "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
            "cpu_usage_seconds": 30.0,
        },
        "stage_report": {
            "target_date": target,
            "status": "success",
            "validation": {"ok": True},
            "persistence_class": "publishable" if stage == "etf" else None,
        },
    }
    if site:
        report.update(
            {
                "candidate_manifest_sha256": manifest_sha,
                "site_contract": {
                    "expected_session": target,
                    "deployment_kind": kind,
                    "exported_stock_count": 1800,
                    "taiwan_asset_count": 7200,
                },
                "smoke": {
                    "ok": True,
                    "base_url": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
                    "expected_session": target,
                    "deployment_kind": kind,
                    "manifest_sha256": manifest_sha,
                },
                "browser_smoke": {
                    "ok": True,
                    "checked_routes": ["/", "/chart?stock_id=8358&auto=1", "/etf-flow"],
                    "chart_canvas_count": 1,
                },
            }
        )
    if stage == "etf":
        report["etf_persistence"] = "publishable"
    if stage == "full":
        report["manifest_evidence"] = {
            "production_freshness": {
                "ok": True,
                "target_date": target,
                "market": {"ok": True},
                "mainforce": {"ok": True},
            },
            "quality": {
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
            },
            "export": {
                "static_export_stock_workers": 1,
                "static_export_stock_phase_seconds": {
                    "prefetch": 100.0,
                    "klines": 300.0,
                    "analysis": 500.0,
                    "total": 900.0,
                },
            },
        }
    return {
        "run_id": report["run_id"],
        "stage": stage,
        "started_at": start_utc,
        "finished_at": finish_utc,
        "status": "success",
        "database_promoted": True,
        "site_promoted": site,
        "publish_target": "shadow",
        "report": report,
        "malformed": None,
        "column_mismatches": [],
        "target": target,
    }


def day_runs(target):
    return [
        run_record("market-close", target, f"{target}T05:45:00Z", f"{target}T06:00:00Z"),
        run_record("mainforce", target, f"{target}T08:20:00Z", f"{target}T08:40:00Z"),
        run_record("full", target, f"{target}T09:10:00Z", f"{target}T10:30:00Z"),
        run_record("etf", target, f"{target}T14:40:00Z", f"{target}T14:50:00Z"),
    ]


def backup_evidence(
    root,
    target,
    index=0,
    *,
    verified_at=None,
    manifest_sha=SHA,
    create_release=True,
):
    release = root / "backup" / f"{target.replace('-', '')}T{index:02d}3000Z"
    if create_release:
        release.mkdir(parents=True, exist_ok=True)
    else:
        release.parent.mkdir(parents=True, exist_ok=True)
    final_verified_at = verified_at or f"{target}T18:00:00Z"
    return {
        "_evidence_file": f"{release.name}.json",
        "status": "success",
        "restore_verified_at": final_verified_at,
        "verified_at": final_verified_at,
        "evidence_commit_state": "committed",
        "evidence_committed_at": final_verified_at,
        "backup_release": str(release),
        "authority_target_date": target,
        "database_sha256": "b" * 64,
        "authority_database_release": f"db-{target}-{index}",
        "authority_database_sha256": "b" * 64,
        "site_manifest_sha256": manifest_sha,
        "authority_site_release": f"site-{target}-{index}",
        "authority_site_manifest_sha256": manifest_sha,
        "site_contract": {"exported_stock_count": 1800},
        "target_kline_stocks": 1800,
        "required_stock_id": "8358",
        "required_stock_kline_count": 1,
        "elapsed_seconds": 300.0,
        "resource_usage": {
            "available": True,
            "scope": "cgroup-v2",
            "cgroup_path": "/system.slice/twn-stock-backup.service",
            "host_cpu_count": 1,
            "effective_memory_bytes": 6 * GIB,
            "memory_peak_bytes": 2 * GIB,
            "memory_peak_ratio": 1 / 3,
            "swap_peak_bytes": 0,
            "oom_count": 0,
            "oom_kill_count": 0,
            "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
            "cpu_usage_seconds": 20.0,
        },
    }


def write_backup_triplet(root, evidence, *, marker_overrides=None, latest_suffix=b""):
    state = root / "state"
    evidence_dir = state / "backup-verifications"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    payload = dict(evidence)
    payload.pop("_evidence_file", None)
    payload.pop("backup_started_at", None)
    payload["evidence_commit_state"] = "awaiting_guard"
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    release_name = Path(payload["backup_release"]).name
    guarded = datetime.fromisoformat(str(payload["verified_at"]).replace("Z", "+00:00"))
    marker = {
        "schema_version": 1,
        "guard_state": "passed",
        "backup_release_name": release_name,
        "evidence_sha256": hashlib.sha256(raw).hexdigest(),
        "started_at": (guarded - timedelta(minutes=5)).isoformat(),
        "guarded_at": guarded.isoformat(),
        "elapsed_seconds": payload["elapsed_seconds"],
        "resource_usage": payload["resource_usage"],
    }
    marker.update(marker_overrides or {})
    (evidence_dir / f"{release_name}.json").write_bytes(raw)
    (evidence_dir / f"{release_name}.commit").write_text(
        json.dumps(marker, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (state / "last-backup-verify.json").write_bytes(raw + latest_suffix)
    return raw, marker


def current_authority_evidence(
    target,
    finished_at,
    *,
    database_release,
    database_sha,
    site_release,
    manifest_sha,
    remote_verified=True,
    deployment_kind="etf",
):
    evidence = {
        "status": "success",
        "database_release": database_release,
        "database_run_id": database_release,
        "database_finished_at": finished_at,
        "database_sha256": database_sha,
        "site_release": site_release,
        "site_run_id": site_release,
        "site_finished_at": finished_at,
        "site_target_date": target,
        "site_deployment_kind": deployment_kind,
        "site_manifest_sha256": manifest_sha,
        "site_contract": {
            "expected_session": target,
            "deployment_kind": deployment_kind,
            "exported_stock_count": 1800,
            "taiwan_asset_count": 7200,
        },
        "remote_verified": remote_verified,
    }
    if remote_verified:
        evidence["remote_smoke"] = {
            "ok": True,
            "manifest_sha256": manifest_sha,
            "expected_session": target,
            "deployment_kind": deployment_kind,
        }
    return evidence


def maintenance_record(
    stage,
    target,
    start_utc,
    finish_utc,
    *,
    status="success",
    oom=False,
):
    report = {
        "run_id": f"{target}-{stage}-{start_utc}",
        "stage": stage,
        "started_at": start_utc,
        "finished_at": finish_utc,
        "status": status,
        "publish_target": "shadow",
        "database_promoted": status == "success",
        "site_promoted": False,
        "lock_wait_seconds": 0.1,
        "elapsed_seconds": 600.0,
        "storage_before": {"free_gb": 30.0, "total_gb": 50.0},
        "storage_after": {"free_gb": 29.5, "total_gb": 50.0},
        "resource_usage": {
            "available": True,
            "scope": "cgroup-v2",
            "cgroup_path": f"/system.slice/twn-stock@{stage}.service",
            "host_cpu_count": 1,
            "effective_memory_bytes": 6 * GIB,
            "memory_peak_bytes": 2 * GIB,
            "memory_peak_ratio": 1 / 3,
            "swap_peak_bytes": 0,
            "oom_count": 1 if oom else 0,
            "oom_kill_count": 1 if oom else 0,
            "memory_events": {
                "oom": 1 if oom else 0,
                "oom_kill": 1 if oom else 0,
                "oom_group_kill": 1 if oom else 0,
            },
            "cpu_usage_seconds": 20.0,
        },
    }
    return {
        "run_id": report["run_id"],
        "stage": stage,
        "started_at": start_utc,
        "finished_at": finish_utc,
        "status": status,
        "database_promoted": status == "success",
        "site_promoted": False,
        "publish_target": "shadow",
        "report": report,
        "malformed": None,
        "column_mismatches": [],
        "target": target,
    }


def calendar_rows():
    return [{"Date": "1150101", "Name": "休市", "Description": "休市"}]


def create_authority_database(root, sessions):
    database = root / "db" / "current" / "chip_strategy.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "CREATE TABLE kline_technical(date TEXT,stock_id TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL)"
        )
        db.execute("CREATE TABLE stock_basic(stock_id TEXT PRIMARY KEY)")
        db.executemany(
            "INSERT INTO stock_basic VALUES(?)",
            [(f"{stock_id:04d}",) for stock_id in range(1000, 2800)],
        )
        rows = [
            (session, f"{stock_id:04d}", 10, 11, 9, 10, 1)
            for session in sessions
            for stock_id in range(1000, 2800)
        ]
        db.executemany("INSERT INTO kline_technical VALUES(?,?,?,?,?,?,?)", rows)
        db.commit()
    return database


def write_current_site(root, body=SITE_MANIFEST):
    manifest = root / "site" / "current" / "static-api" / "_manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_bytes(body)
    return manifest


def window_fixture(root, *, now, session_count=5):
    rows = calendar_rows()
    sessions = expected_market_sessions(rows, now=now, count=20)
    create_authority_database(root, sessions)
    write_current_site(root)
    observed = sessions[-session_count:]
    runs = []
    backups = []
    for index, session in enumerate(observed):
        runs.extend(day_runs(session))
        backups.append(backup_evidence(root, session, index))
    # Both low-priority writers must have healthy evidence in the observation
    # window before a cutover can become ready.
    latest = observed[-1]
    runs.extend(
        [
            maintenance_record(
                "kline-backfill",
                latest,
                f"{latest}T16:10:00Z",
                f"{latest}T16:20:00Z",
            ),
            maintenance_record(
                "mainforce-backfill",
                latest,
                f"{latest}T16:30:00Z",
                f"{latest}T16:40:00Z",
            ),
        ]
    )
    return rows, sessions, observed, runs, backups


class ShadowAcceptanceTests(unittest.TestCase):
    def test_full_manifest_evidence_rejects_missing_or_extra_family_ids(self):
        report = run_record("full", TARGET, f"{TARGET}T09:10:00Z", f"{TARGET}T10:30:00Z")["report"]
        self.assertEqual(_full_manifest_errors(report, TARGET), [])
        quality = report["manifest_evidence"]["quality"]
        for family_ids in (
            None,
            list(EXPECTED_STRATEGY_FAMILY_IDS[:-1]),
            [*EXPECTED_STRATEGY_FAMILY_IDS, "unexpected"],
        ):
            with self.subTest(family_ids=family_ids):
                quality["strategy_lab_family_ids"] = family_ids
                self.assertIn(
                    "full manifest strategy family IDs are incomplete",
                    _full_manifest_errors(report, TARGET),
                )

    def test_required_sessions_cannot_weaken_five_session_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(SystemExit, "between 5 and 20"):
                    acceptance_main(
                        [
                            "collect",
                            "--root",
                            directory,
                            "--required-sessions",
                            "4",
                            "--expected-ocpus",
                            "1",
                            "--expected-memory-gb",
                            "6",
                        ]
                    )

    def test_sqlite_reader_is_query_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ops.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE sample(value INTEGER)")
                db.commit()
            with closing(sqlite_readonly(path)) as db:
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO sample VALUES(1)")

    def test_pipeline_run_loader_does_not_filter_out_malformed_start_times(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ops.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    """
                    CREATE TABLE pipeline_runs(
                        run_id TEXT,stage TEXT,started_at TEXT,finished_at TEXT,status TEXT,
                        database_promoted INTEGER,site_promoted INTEGER,publish_target TEXT,
                        report_json TEXT
                    )
                    """
                )
                db.executemany(
                    "INSERT INTO pipeline_runs VALUES(?,?,?,?,?,?,?,?,?)",
                    [
                        ("old", "full", "2025-01-01T00:00:00Z", "2025-01-01T01:00:00Z", "failed", 0, 0, "shadow", "{}"),
                        ("malformed", "full", None, None, "failed", 0, 0, "shadow", "{}"),
                        (
                            "targeted-corrupt-time",
                            "full",
                            "not-a-time",
                            "2025-01-01T01:00:00Z",
                            "success",
                            1,
                            1,
                            "shadow",
                            json.dumps({"expected_session": "2026-07-21"}),
                        ),
                        ("recent", "full", "2026-07-21T09:00:00Z", "2026-07-21T10:00:00Z", "success", 1, 1, "shadow", "{}"),
                    ],
                )
                db.commit()
            rows = load_pipeline_runs(
                path,
                since=datetime(2026, 7, 1, tzinfo=timezone.utc),
            )
            self.assertEqual(
                {row["run_id"] for row in rows},
                {"malformed", "targeted-corrupt-time", "recent"},
            )
            targeted = next(row for row in rows if row["run_id"] == "targeted-corrupt-time")
            self.assertEqual(targeted["target"], "2026-07-21")

    def test_official_calendar_skips_weekend_and_declared_holiday(self):
        rows = [{"Date": "1150713", "Name": "休市", "Description": "休市"}]
        now = datetime(2026, 7, 14, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(
            expected_market_sessions(rows, now=now, count=3),
            ["2026-07-09", "2026-07-10", "2026-07-14"],
        )

    def test_official_calendar_2027_last_trading_day_feb01_stays_open(self):
        rows_2027 = [
            {"Date": "1160101", "Name": "中華民國開國紀念日", "Description": "依規定放假1日。"},
            {"Date": "1160104", "Name": "國曆新年開始交易日", "Description": "國曆新年開始交易。"},
            {
                "Date": "1160201",
                "Name": "農曆春節前最後交易日",
                "Description": "農曆春節前最後交易。<br>2月2日及2月3日市場無交易，僅辦理結算交割作業。<br>",
            },
            {"Date": "1160202", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
            {"Date": "1160203", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
            *[
                {
                    "Date": f"11602{day:02d}",
                    "Name": "農曆除夕及春節",
                    "Description": (
                        "依規定於2月4日至2月10日放假7日。"
                        "2月6日及2月7日(初一及初二)適逢例假日，於2月9日（星期二）及2月10日（星期三）補假。"
                    ),
                }
                for day in range(4, 11)
            ],
            {"Date": "1160211", "Name": "農曆春節後開始交易日", "Description": "農曆春節後開始交易。"},
        ]
        # On 2027-02-01 14:00 Taipei (06:00 UTC), Feb 1 is an open session.
        self.assertEqual(
            expected_market_sessions(
                rows_2027,
                now=datetime(2027, 2, 1, 6, 0, tzinfo=timezone.utc),
                count=3,
            ),
            ["2027-01-28", "2027-01-29", "2027-02-01"],
        )
        # On 2027-02-11 14:00 Taipei (06:00 UTC), Feb 2..10 are closed while Feb 1 and Feb 11 are open.
        self.assertEqual(
            expected_market_sessions(
                rows_2027,
                now=datetime(2027, 2, 11, 6, 0, tzinfo=timezone.utc),
                count=5,
            ),
            ["2027-01-27", "2027-01-28", "2027-01-29", "2027-02-01", "2027-02-11"],
        )

    def test_cross_year_window_requires_prior_official_calendar_rows(self):
        now = datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc)
        current_only = [{"Date": "1150101", "Name": "休市", "Description": "休市"}]
        with self.assertRaisesRegex(RuntimeError, "candidate session year 2025"):
            expected_market_sessions(current_only, now=now, count=5)
        two_years = [
            *current_only,
            {"Date": "1140101", "Name": "休市", "Description": "休市"},
        ]
        sessions = expected_market_sessions(two_years, now=now, count=5)
        self.assertEqual(len(sessions), 5)
        self.assertTrue(any(value.startswith("2025-") for value in sessions))

    def test_calendar_refresh_preserves_prior_year_official_cache(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'[{"Date":"1150101","Name":"closed"}]'

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "calendar.json"
            cache.write_text(
                json.dumps(
                    {
                        "fetched_at": "2025-12-31T12:00:00+00:00",
                        "rows": [{"Date": "1140101", "Name": "closed"}],
                    }
                ),
                encoding="utf-8",
            )
            now = datetime(2026, 1, 2, 2, 0, tzinfo=timezone.utc)
            with patch(
                "scripts.ops.oci_shadow_acceptance.urllib.request.urlopen",
                return_value=Response(),
            ):
                rows, evidence = load_official_calendar(cache, now=now)
            self.assertEqual(evidence["covered_years"], [2025, 2026])
            self.assertEqual({row["Date"] for row in rows}, {"1140101", "1150101"})

    def test_pre_observation_host_remains_collecting_with_zero_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows = calendar_rows()
            sessions = expected_market_sessions(rows, now=now, count=20)
            create_authority_database(root, sessions)
            write_current_site(root)
            initial_backup = backup_evidence(root, sessions[-1])

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[],
                backups=[initial_backup],
                last_backup=dict(initial_backup),
                policy=policy(),
            )

            self.assertEqual(report["status"], "collecting")
            self.assertEqual(report["consecutive_valid_sessions"], 0)

    def test_stale_shadow_observation_cannot_revert_to_never_started(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 31, 8, 0, tzinfo=timezone.utc)
            rows = calendar_rows()
            sessions = expected_market_sessions(rows, now=now, count=21)
            create_authority_database(root, sessions)
            write_current_site(root)
            old_target = sessions[0]
            old_backup = backup_evidence(root, old_target)

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=day_runs(old_target),
                backups=[old_backup],
                last_backup=dict(old_backup),
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            self.assertEqual(report["observation_start_session"], old_target)
            self.assertNotEqual(report["writer_health"]["status"], "awaiting_first_market_close_shadow_session")
            self.assertTrue(report["sessions"][-1]["terminal"])
            self.assertTrue(
                any("no qualifying shadow run" in error for error in report["sessions"][-1]["errors"])
            )

    def test_active_observation_fails_as_soon_as_stage_deadline_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 21, 6, 31, tzinfo=timezone.utc)
            rows = calendar_rows()
            sessions = expected_market_sessions(rows, now=now, count=20)
            create_authority_database(root, sessions)
            write_current_site(root)
            failed = run_record(
                "market-close",
                TARGET,
                f"{TARGET}T05:45:00Z",
                f"{TARGET}T06:20:00Z",
            )
            failed["status"] = "failed"
            failed["database_promoted"] = False
            failed["site_promoted"] = False
            failed["report"]["status"] = "failed"
            failed["report"]["database_promoted"] = False
            failed["report"]["site_promoted"] = False

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[failed],
                backups=[],
                last_backup=None,
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            self.assertTrue(any("market-close" in error for error in report["errors"]))

    def test_session_requires_all_four_stages_and_publishable_etf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            valid = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[evidence],
                root=root,
                now=now,
                policy=policy(),
            )
            self.assertTrue(valid["valid"])

            partial = day_runs(TARGET)
            partial[-1]["report"]["etf_persistence"] = "cacheable_partial"
            partial[-1]["report"]["stage_report"]["persistence_class"] = "cacheable_partial"
            rejected = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=partial,
                backups=[evidence],
                root=root,
                now=now,
                policy=policy(),
            )
            self.assertFalse(rejected["core_valid"])

            mismatched_backup = dict(evidence)
            mismatched_backup["site_manifest_sha256"] = "c" * 64
            mismatched = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[mismatched_backup],
                root=root,
                now=now,
                policy=policy(),
            )
            self.assertFalse(mismatched["valid"])
            self.assertIn("does not match", " ".join(mismatched.get("backup_errors") or []))

    def test_root_controlled_numeric_and_shadow_url_settings_fail_closed(self):
        base_args = [
            "collect",
            "--expected-ocpus",
            "1",
            "--expected-memory-gb",
            "6",
        ]
        for memory in ("nan", "inf", "5.99"):
            with self.subTest(memory=memory), self.assertRaises(SystemExit):
                acceptance_main([*base_args[:-1], memory])

        for minimum_free in ("nan", "inf", "7.99"):
            with self.subTest(minimum_free=minimum_free), patch.dict(
                os.environ, {"TWN_STOCK_MIN_FREE_GB": minimum_free}
            ), self.assertRaises(SystemExit):
                acceptance_main(base_args)

        for url in (
            "http://oracle-shadow.example.test",
            "https://user:secret@oracle-shadow.example.test",
            "https://oracle-shadow.example.test/path",
            "https://oracle-shadow.example.test:8443",
        ):
            with self.subTest(url=url), patch.dict(
                os.environ,
                {
                    "TWN_STOCK_MIN_FREE_GB": "8",
                    "CLOUDFLARE_SHADOW_URL": url,
                },
            ), self.assertRaises(SystemExit):
                acceptance_main(base_args)

    def test_latest_core_can_wait_for_next_morning_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[],
                root=root,
                now=datetime(2026, 7, 21, 15, 10, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertTrue(result["core_valid"])
            self.assertEqual(result["backup_status"], "pending")
            self.assertFalse(result["valid"])

    def test_selected_and_failed_writer_timestamps_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            evidence = backup_evidence(root, TARGET)
            selected = day_runs(TARGET)
            selected[0]["started_at"] = "malformed"
            result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=selected,
                backups=[evidence],
                root=root,
                now=now,
                policy=policy(),
            )
            self.assertFalse(result["core_valid"])
            self.assertIn("start timestamp", str(result))

            rows, _, observed, runs, backups = window_fixture(root, now=now)
            bad = maintenance_record(
                "kline-backfill",
                observed[-1],
                f"{observed[-1]}T16:50:00Z",
                f"{observed[-1]}T17:00:00Z",
                status="failed",
            )
            bad["started_at"] = "not-a-time"
            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[*runs, bad],
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )
            self.assertEqual(report["status"], "invalid")
            event = next(
                item
                for item in report["writer_health"]["events"]
                if item["run_id"] == bad["run_id"]
            )
            self.assertEqual(event["reset_session"], observed[-1])
            self.assertEqual(report["writer_health"]["global_errors"], [])

    def test_in_window_target_with_bad_start_and_old_finish_resets_its_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            bad = run_record(
                "full",
                latest,
                "not-a-time",
                "2025-01-01T01:00:00Z",
            )
            bad["run_id"] = f"{latest}-full-corrupt-time"
            bad["report"]["run_id"] = bad["run_id"]

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[*runs, bad],
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            event = next(
                item
                for item in report["writer_health"]["events"]
                if item["run_id"] == bad["run_id"]
            )
            self.assertEqual(event["reset_session"], latest)
            self.assertTrue(any("start timestamp" in error for error in event["errors"]))

    def test_in_window_target_cannot_be_hidden_by_old_or_unreasonable_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]

            ancient = run_record(
                "full",
                latest,
                "2025-01-01T01:00:00Z",
                "2025-01-01T01:05:00Z",
            )
            ancient["run_id"] = f"{latest}-full-ancient-start"
            ancient["report"]["run_id"] = ancient["run_id"]

            excessive = maintenance_record(
                "kline-backfill",
                latest,
                f"{latest}T05:00:00Z",
                f"{latest}T12:00:01Z",
            )
            excessive["run_id"] = f"{latest}-kline-backfill-excessive-duration"
            excessive["report"]["run_id"] = excessive["run_id"]

            missing_finish = maintenance_record(
                "mainforce-backfill",
                latest,
                f"{latest}T05:00:00Z",
                "",
            )
            missing_finish["run_id"] = f"{latest}-mainforce-backfill-missing-finish"
            missing_finish["report"]["run_id"] = missing_finish["run_id"]

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[*runs, ancient, excessive, missing_finish],
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            events = {
                item["run_id"]: item
                for item in report["writer_health"]["events"]
                if item["run_id"] in {
                    ancient["run_id"],
                    excessive["run_id"],
                    missing_finish["run_id"],
                }
            }
            self.assertEqual(set(events), {
                ancient["run_id"],
                excessive["run_id"],
                missing_finish["run_id"],
            })
            self.assertTrue(all(event["reset_session"] == latest for event in events.values()))
            self.assertTrue(any("contradicts" in error for error in events[ancient["run_id"]]["errors"]))
            self.assertTrue(any("duration" in error for error in events[excessive["run_id"]]["errors"]))
            self.assertTrue(any("finish timestamp" in error for error in events[missing_finish["run_id"]]["errors"]))

    def test_old_target_cannot_hide_future_start_or_current_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            future_start = run_record(
                "full",
                "2026-01-02",
                "2026-08-01T01:00:00Z",
                "2026-01-02T02:00:00Z",
            )
            future_start["run_id"] = "old-target-future-start"
            future_start["report"]["run_id"] = future_start["run_id"]
            current_finish = run_record(
                "full",
                "2026-01-02",
                "not-a-time",
                f"{latest}T01:00:00Z",
            )
            current_finish["run_id"] = "old-target-current-finish"
            current_finish["report"]["run_id"] = current_finish["run_id"]

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[*runs, future_start, current_finish],
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            events = {
                item["run_id"]: item
                for item in report["writer_health"]["events"]
                if item["run_id"] in {future_start["run_id"], current_finish["run_id"]}
            }
            self.assertEqual(set(events), {future_start["run_id"], current_finish["run_id"]})
            self.assertIsNone(events[future_start["run_id"]]["reset_session"])
            self.assertEqual(events[current_finish["run_id"]]["reset_session"], latest)

    def test_successful_stage_specific_failure_is_not_a_clean_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            cases = {}

            mainforce = run_record(
                "mainforce",
                latest,
                f"{latest}T08:45:00Z",
                f"{latest}T08:50:00Z",
            )
            mainforce["run_id"] = f"{latest}-mainforce-invalid-validation"
            mainforce["report"]["run_id"] = mainforce["run_id"]
            mainforce["report"]["stage_report"]["validation"]["ok"] = False
            cases["mainforce_validation"] = mainforce

            etf = run_record(
                "etf",
                latest,
                f"{latest}T14:51:00Z",
                f"{latest}T14:55:00Z",
            )
            etf["run_id"] = f"{latest}-etf-invalid-persistence"
            etf["report"]["run_id"] = etf["run_id"]
            etf["report"]["etf_persistence"] = "reject"
            etf["report"]["stage_report"]["persistence_class"] = "reject"
            cases["etf_persistence"] = etf

            for label, bad in cases.items():
                with self.subTest(label=label):
                    report = build_report(
                        root=root,
                        now=now,
                        calendar_rows=rows,
                        calendar_evidence={"source": "test"},
                        runs=[*runs, bad],
                        backups=backups,
                        last_backup=dict(backups[-1]),
                        policy=policy(),
                    )

                    self.assertEqual(report["status"], "invalid")
                    event = next(
                        item
                        for item in report["writer_health"]["events"]
                        if item["run_id"] == bad["run_id"]
                    )
                    self.assertEqual(event["reset_session"], latest)
                    self.assertTrue(
                        any(
                            token in " ".join(event["errors"]).lower()
                            for token in ("validation", "publishable")
                        )
                    )

    def test_current_and_session_gates_require_the_actual_restore_after_midnight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(
                root,
                TARGET,
                verified_at="2026-07-21T16:01:00Z",
            )
            evidence["restore_verified_at"] = "2026-07-21T15:59:00Z"
            now = datetime(2026, 7, 21, 16, 2, tzinfo=timezone.utc)
            session = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[evidence],
                root=root,
                now=now,
                policy=policy(),
            )
            self.assertFalse(session["valid"])
            self.assertTrue(
                any("next-morning" in error for error in session.get("backup_errors") or [])
            )

            current = current_authority_evidence(
                TARGET,
                "2026-07-21T14:50:00Z",
                database_release=evidence["authority_database_release"],
                database_sha=evidence["authority_database_sha256"],
                site_release=evidence["authority_site_release"],
                manifest_sha=evidence["authority_site_manifest_sha256"],
            )
            errors, pending = _latest_backup_errors(
                evidence,
                root=root,
                current=current,
                now=now,
                policy=policy(),
            )
            self.assertTrue(pending)
            self.assertTrue(any("next-morning" in error for error in errors))

    def test_later_exact_daily_backup_does_not_erase_first_morning_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = "2026-07-24"
            first = backup_evidence(
                root,
                target,
                verified_at="2026-07-25T17:30:00Z",
            )
            latest = backup_evidence(
                root,
                target,
                index=1,
                verified_at="2026-07-26T17:30:00Z",
            )
            for key in (
                "authority_database_release",
                "authority_database_sha256",
                "authority_site_release",
                "authority_site_manifest_sha256",
                "site_manifest_sha256",
            ):
                latest[key] = first[key]
            current = current_authority_evidence(
                target,
                "2026-07-25T03:00:00Z",
                database_release=first["authority_database_release"],
                database_sha=first["authority_database_sha256"],
                site_release=first["authority_site_release"],
                manifest_sha=first["authority_site_manifest_sha256"],
            )
            now = datetime(2026, 7, 26, 19, 0, tzinfo=timezone.utc)

            errors, pending = _latest_backup_errors(
                latest,
                root=root,
                current=current,
                now=now,
                policy=policy(),
                backups=[first, latest],
            )
            self.assertFalse(pending)
            self.assertEqual(errors, [])

            errors, pending = _latest_backup_errors(
                latest,
                root=root,
                current=current,
                now=now,
                policy=policy(),
                backups=[latest],
            )
            self.assertFalse(pending)
            self.assertTrue(any("first next-morning" in error for error in errors))

    def test_same_night_and_late_backups_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            same_night = backup_evidence(
                root,
                TARGET,
                verified_at=f"{TARGET}T15:30:00Z",
            )
            same_night_result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[same_night],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(same_night_result["valid"])
            self.assertEqual(same_night_result["backup_status"], "pending")
            self.assertTrue(
                any("next-morning" in error for error in same_night_result["backup_errors"])
            )

            late = backup_evidence(
                root,
                TARGET,
                index=1,
                verified_at="2026-07-22T05:00:00Z",
            )
            late_result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[late],
                root=root,
                now=datetime(2026, 7, 22, 6, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(late_result["valid"])
            self.assertEqual(late_result["backup_status"], "overdue")
            self.assertTrue(any("grace window" in error for error in late_result["backup_errors"]))

    def test_pending_or_mismatched_two_phase_backup_evidence_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            evidence["evidence_commit_state"] = "pending"
            result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[evidence],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(result["valid"])
            self.assertTrue(any("durable commit" in error for error in result["backup_errors"]))

            evidence["evidence_commit_state"] = "committed"
            evidence["evidence_committed_at"] = "2026-07-22T01:59:59Z"
            result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[evidence],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(result["valid"])
            self.assertTrue(any("durable commit" in error for error in result["backup_errors"]))

    def test_missing_stage_resource_and_backup_oom_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = day_runs(TARGET)
            missing[1]["report"].pop("resource_usage")
            missing_result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=missing,
                backups=[backup_evidence(root, TARGET)],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(missing_result["core_valid"])
            self.assertTrue(any("resource" in error for error in missing_result["errors"]))

            oom_backup = backup_evidence(root, TARGET, index=1)
            oom_backup["resource_usage"]["oom_count"] = 1
            oom_backup["resource_usage"]["oom_kill_count"] = 1
            oom_result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=day_runs(TARGET),
                backups=[oom_backup],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertTrue(oom_result["core_valid"])
            self.assertFalse(oom_result["valid"])
            self.assertTrue(any("oom" in error for error in oom_result["backup_errors"]))

    def test_cloudflare_rollback_or_oom_resets_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = day_runs(TARGET)
            runs[0]["report"]["cloudflare_rollback"] = {"status": "success"}
            result = evaluate_session(
                TARGET,
                authority_count=1800,
                runs=runs,
                backups=[backup_evidence(root, TARGET)],
                root=root,
                now=datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc),
                policy=policy(),
            )
            self.assertFalse(result["core_valid"])
            self.assertTrue(any("rollback" in error for error in result["errors"]))

    def test_five_consecutive_sessions_become_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, sessions, observed, runs, backups = window_fixture(root, now=now)
            collecting = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=[row for row in runs if row["target"] != observed[0]],
                backups=backups[1:],
                last_backup=dict(backups[-1]),
                policy=policy(),
            )
            self.assertEqual(collecting["status"], "collecting")
            self.assertEqual(collecting["consecutive_valid_sessions"], 4)

            last = dict(backups[-1])
            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=last,
                policy=policy(),
            )
            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["consecutive_valid_sessions"], 5)

    def test_current_site_authority_drift_invalidates_ready_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, _, runs, backups = window_fixture(root, now=now)
            write_current_site(root, b'{"fixture":"unexpected-current-authority"}\n')

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )

            self.assertEqual(report["status"], "invalid")
            self.assertTrue(
                any(
                    "authority" in error.lower() or "manifest" in error.lower()
                    for error in report["errors"]
                )
            )

    def test_exact_current_authority_and_latest_backup_stay_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            last = dict(backups[-1])
            current = current_authority_evidence(
                latest,
                f"{latest}T14:50:00Z",
                database_release=last["authority_database_release"],
                database_sha=last["authority_database_sha256"],
                site_release=last["authority_site_release"],
                manifest_sha=last["authority_site_manifest_sha256"],
            )

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=last,
                policy=policy(),
                current_authority=current,
            )

            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["consecutive_valid_sessions"], 5)
            self.assertFalse(report["needs_remote_verification"])
            self.assertEqual(
                report["current_authority"]["site_manifest_sha256"],
                last["authority_site_manifest_sha256"],
            )
            self.assertEqual(report["errors"], [])

    def test_latest_backup_requires_matching_historical_commit_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            uncommitted = backup_evidence(root, latest, index=9)
            current = current_authority_evidence(
                latest,
                f"{latest}T14:50:00Z",
                database_release=uncommitted["authority_database_release"],
                database_sha=uncommitted["authority_database_sha256"],
                site_release=uncommitted["authority_site_release"],
                manifest_sha=uncommitted["authority_site_manifest_sha256"],
            )

            missing = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=dict(uncommitted),
                policy=policy(),
                current_authority=current,
            )
            self.assertEqual(missing["status"], "invalid")
            self.assertTrue(any("commit marker" in error for error in missing["errors"]))

            mismatched_marker = dict(uncommitted)
            mismatched_marker["database_sha256"] = "d" * 64
            mismatched = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=[*backups, mismatched_marker],
                last_backup=dict(uncommitted),
                policy=policy(),
                current_authority=current,
            )
            self.assertEqual(mismatched["status"], "invalid")
            self.assertTrue(any("differs" in error for error in mismatched["errors"]))

            state = root / "state"
            evidence_dir = state / "backup-verifications"
            evidence_dir.mkdir(parents=True)
            latest_payload = dict(uncommitted)
            latest_payload.pop("_evidence_file", None)
            (state / "last-backup-verify.json").write_text(
                json.dumps(latest_payload),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "commit marker"):
                load_backup_evidence(root)

    def test_backup_triplet_requires_durable_digest_marker_and_exact_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            raw, marker = write_backup_triplet(root, evidence)

            reports, latest = load_backup_evidence(root)

            self.assertEqual(len(reports), 1)
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest["evidence_commit_state"], "committed")
            self.assertEqual(latest["_evidence_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(latest["_commit_marker_file"], f"{Path(evidence['backup_release']).name}.commit")
            self.assertEqual(latest["verified_at"], marker["guarded_at"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            write_backup_triplet(root, evidence, marker_overrides={"evidence_sha256": "0" * 64})
            with self.assertRaisesRegex(RuntimeError, "durable commit proof"):
                load_backup_evidence(root)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            write_backup_triplet(root, evidence, latest_suffix=b"\n")
            with self.assertRaisesRegex(RuntimeError, "byte-identical"):
                load_backup_evidence(root)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = backup_evidence(root, TARGET)
            write_backup_triplet(root, evidence, marker_overrides={"backup_release_name": "wrong"})
            with self.assertRaisesRegex(RuntimeError, "durable commit proof"):
                load_backup_evidence(root)

    def test_ready_current_authority_requests_exact_remote_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            last = dict(backups[-1])
            current = current_authority_evidence(
                latest,
                f"{latest}T14:50:00Z",
                database_release=last["authority_database_release"],
                database_sha=last["authority_database_sha256"],
                site_release=last["authority_site_release"],
                manifest_sha=last["authority_site_manifest_sha256"],
                remote_verified=False,
            )

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=last,
                policy=policy(),
                current_authority=current,
            )

            self.assertEqual(report["status"], "ready")
            self.assertTrue(report["needs_remote_verification"])
            self.assertNotIn("remote_smoke", report["current_authority"])

    def test_new_weekend_authority_waits_for_backup_then_fails_after_grace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            during_grace = datetime(2026, 7, 25, 3, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=during_grace)
            friday = observed[-1]
            self.assertEqual(date.fromisoformat(friday).weekday(), 4)
            saturday = date.fromisoformat(friday) + timedelta(days=1)
            weekend_run = run_record(
                "full",
                friday,
                f"{saturday.isoformat()}T01:10:00Z",
                f"{saturday.isoformat()}T02:30:00Z",
                manifest_sha=WEEKEND_SHA,
            )
            weekend_run_id = f"{friday}-weekend-full"
            weekend_run["run_id"] = weekend_run_id
            weekend_run["report"]["run_id"] = weekend_run_id
            runs.append(weekend_run)
            old_backup = dict(backups[-1])
            current = current_authority_evidence(
                friday,
                f"{saturday.isoformat()}T02:30:00Z",
                database_release=weekend_run_id,
                database_sha="c" * 64,
                site_release=weekend_run_id,
                manifest_sha=WEEKEND_SHA,
                deployment_kind="full",
            )

            pending = build_report(
                root=root,
                now=during_grace,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=old_backup,
                policy=policy(),
                current_authority=current,
            )

            self.assertEqual(pending["status"], "collecting")
            self.assertEqual(pending["consecutive_valid_sessions"], 5)
            self.assertTrue(pending["sessions"][-1]["valid"])
            self.assertEqual(pending["errors"], [])
            self.assertFalse(pending["needs_remote_verification"])

            after_grace = datetime(2026, 7, 26, 5, 0, tzinfo=timezone.utc)
            expired = build_report(
                root=root,
                now=after_grace,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=old_backup,
                policy=policy(),
                current_authority=current,
            )

            self.assertEqual(expired["status"], "invalid")
            self.assertEqual(expired["consecutive_valid_sessions"], 5)
            self.assertTrue(expired["sessions"][-1]["valid"])
            self.assertTrue(
                any(
                    "latest restore drill" in error.lower()
                    for error in expired["errors"]
                )
            )
            self.assertEqual(expired["resets"], pending["resets"])

    def test_saturday_full_and_sunday_backup_preserve_friday_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 26, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            friday = observed[-1]
            self.assertEqual(date.fromisoformat(friday).weekday(), 4)
            saturday = date.fromisoformat(friday) + timedelta(days=1)
            weekend_full = run_record(
                "full",
                friday,
                f"{saturday.isoformat()}T01:10:00Z",
                f"{saturday.isoformat()}T02:30:00Z",
                manifest_sha=WEEKEND_SHA,
            )
            runs.append(weekend_full)
            sunday_backup = backup_evidence(
                root,
                friday,
                index=9,
                verified_at=f"{saturday.isoformat()}T18:00:00Z",
                manifest_sha=WEEKEND_SHA,
            )
            backups.append(sunday_backup)
            write_current_site(root, WEEKEND_SITE_MANIFEST)

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=dict(sunday_backup),
                policy=policy(),
            )

            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["consecutive_valid_sessions"], 5)

    def test_maintenance_writer_failure_or_oom_resets_ready_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, observed, runs, backups = window_fixture(root, now=now)
            latest = observed[-1]
            healthy = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )
            self.assertEqual(healthy["status"], "ready")
            cases = {
                "failed": maintenance_record(
                    "kline-backfill",
                    latest,
                    f"{latest}T16:50:00Z",
                    f"{latest}T17:00:00Z",
                    status="failed",
                ),
                "oom": maintenance_record(
                    "mainforce-backfill",
                    latest,
                    f"{latest}T17:10:00Z",
                    f"{latest}T17:20:00Z",
                    oom=True,
                ),
            }
            for label, bad_run in cases.items():
                with self.subTest(label=label):
                    report = build_report(
                        root=root,
                        now=now,
                        calendar_rows=rows,
                        calendar_evidence={"source": "test"},
                        runs=[*runs, bad_run],
                        backups=backups,
                        last_backup=dict(backups[-1]),
                        policy=policy(),
                    )
                    self.assertEqual(report["status"], "invalid")
                    self.assertTrue(
                        any(
                            "backfill" in error.lower()
                            or "maintenance" in error.lower()
                            or "oom" in error.lower()
                            for error in report["errors"]
                        )
                    )

    def test_pruned_historical_backup_releases_do_not_break_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 7, 22, 2, 0, tzinfo=timezone.utc)
            rows, _, _, runs, backups = window_fixture(root, now=now)
            for evidence in backups[:-1]:
                Path(evidence["backup_release"]).rmdir()
            self.assertTrue(Path(backups[-1]["backup_release"]).is_dir())

            report = build_report(
                root=root,
                now=now,
                calendar_rows=rows,
                calendar_evidence={"source": "test"},
                runs=runs,
                backups=backups,
                last_backup=dict(backups[-1]),
                policy=policy(),
            )

            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["consecutive_valid_sessions"], 5)

    def test_full_manifest_and_finite_number_reject_bool_as_numeric(self):
        from scripts.ops.oci_shadow_acceptance import _finite_number

        self.assertIsNone(_finite_number(True))
        self.assertIsNone(_finite_number(False))
        self.assertEqual(_finite_number(1.5), 1.5)

        base_run = run_record("full", TARGET, f"{TARGET}T12:00:00Z", f"{TARGET}T13:00:00Z")
        self.assertEqual(_full_manifest_errors(base_run["report"], TARGET), [])

        for label, mutate in (
            ("actionable_bool", lambda r: r["manifest_evidence"]["quality"].__setitem__("strategy_lab_actionable_long_family_count", True)),
            ("workers_bool", lambda r: r["manifest_evidence"]["export"].__setitem__("static_export_stock_workers", True)),
            ("phase_bool", lambda r: r["manifest_evidence"]["export"]["static_export_stock_phase_seconds"].__setitem__("prefetch", True)),
            ("fallback_bool", lambda r: r["manifest_evidence"]["quality"].__setitem__("analysis_fallback_count", False)),
        ):
            with self.subTest(label=label):
                bad = run_record("full", TARGET, f"{TARGET}T12:00:00Z", f"{TARGET}T13:00:00Z")
                mutate(bad["report"])
                errs = _full_manifest_errors(bad["report"], TARGET)
                self.assertTrue(errs, f"Expected errors for {label}")


if __name__ == "__main__":
    unittest.main()
