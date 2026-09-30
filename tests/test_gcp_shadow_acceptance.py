from __future__ import annotations

import hashlib
import json
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from scripts.ops.gcp_pipeline import AuthorityError, canonical_json
from scripts.ops.gcp_shadow_acceptance import (
    SCHEDULE_POLICY,
    SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    SCHEDULE_POLICY_VERSION,
    STAGE_POLICY,
    _audit_writer_terminal_health,
    _backup_errors,
    _final_site_lineage,
    _load_backups,
    _load_dispatch_terminals,
    _load_writer_attempts,
    _merge_writer_runs,
    _mapped_terminal_session,
    _resource_errors,
    _run_errors,
    evaluate_session,
)

TEST_PIPELINE_IMAGE = "us-west1-docker.pkg.dev/test/twn-stock/pipeline@sha256:" + "a" * 64


class RawStore:
    def __init__(self, rows: dict[str, tuple[bytes, int]]) -> None:
        self.rows = rows

    def list_objects(self, prefix: str) -> list[tuple[str, int]]:
        return sorted(
            (key, generation)
            for key, (_, generation) in self.rows.items()
            if key.startswith(prefix)
        )

    def read_bytes(self, key: str) -> tuple[bytes, int]:
        return self.rows[key]

    def read_json(self, key: str) -> tuple[dict[str, Any], int]:
        raw, generation = self.read_bytes(key)
        import json

        return json.loads(raw), generation


def site_writer_record(
    run_id: str,
    *,
    stage: str,
    started_at: str,
    finished_at: str,
    manifest_sha256: str,
    authority_manifest_sha256: str | None = None,
    status: str = "success",
    database_promoted: bool = True,
    site_promoted: bool = True,
    publish_target: str = "shadow",
    commit_status: str = "committed",
    cloudflare_rollback: bool = False,
    target: str = "2026-08-04",
    cloud_run_execution: str | None = None,
    recorded_at: str | None = None,
    pipeline_image: str = TEST_PIPELINE_IMAGE,
) -> dict[str, object]:
    authority_manifest = (
        manifest_sha256
        if authority_manifest_sha256 is None
        else authority_manifest_sha256
    )
    report = {
        "run_id": run_id,
        "stage": stage,
        "started_at": started_at,
        "finished_at": finished_at,
        "status": status,
        "database_promoted": database_promoted,
        "site_promoted": site_promoted,
        "publish_target": publish_target,
        "authority_commit_status": commit_status,
        "candidate_manifest_sha256": manifest_sha256,
        "authority_manifest_sha256": authority_manifest,
        "cloudflare_rollback": cloudflare_rollback,
    }
    finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
    durable_at = recorded_at or (
        finished + timedelta(seconds=30)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "run_id": run_id,
        "stage": stage,
        "target": target,
        "started_at": started_at,
        "finished_at": finished_at,
        "status": status,
        "database_promoted": database_promoted,
        "site_promoted": site_promoted,
        "publish_target": publish_target,
        "report": report,
        "cloud_run_execution": cloud_run_execution or run_id,
        "recorded_at": durable_at,
        "schedule_policy": SCHEDULE_POLICY,
        "schedule_policy_version": SCHEDULE_POLICY_VERSION,
        "schedule_policy_effective_official_session": (
            SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
        ),
        "pipeline_image": pipeline_image,
        "_journal_key": f"evidence/writer-attempts/{run_id}.json",
        "_journal_generation": 1,
        "malformed": None,
        "column_mismatches": [],
    }


class BackupAcceptanceTests(unittest.TestCase):
    def _evidence(self) -> dict[str, object]:
        mib = 1024 * 1024
        gib = 1024 * mib
        return {
            "status": "success",
            "_commit_valid": True,
            "_backup_objects_present": True,
            "evidence_commit_state": "awaiting_guard",
            "backup_started_at": "2026-07-29T17:30:00+00:00",
            "authority_snapshot_at": "2026-07-29T17:31:00+00:00",
            "restore_verified_at": "2026-07-29T17:45:00+00:00",
            "verified_at": "2026-07-29T17:46:00+00:00",
            "authority_target_date": "2026-07-29",
            "authority_release_id": "release-1",
            "authority_pointer_generation": 7,
            "authority_pointer_sha256": "1" * 64,
            "authority_database_sha256": "2" * 64,
            "authority_site_manifest_sha256": "3" * 64,
            "database_sha256": "4" * 64,
            "site_manifest_sha256": "3" * 64,
            "target_kline_stocks": 1900,
            "required_stock_id": "8358",
            "required_stock_kline_count": 1,
            "site_contract": {"exported_stock_count": 1900},
            "backup_storage": {
                "provider": "gcs",
                "round_trip_verified": True,
                "object_count": 4,
                "objects": [
                    {
                        "key": f"backups/releases/20260729T174600Z/{name}",
                        "generation": index + 1,
                        "sha256": f"{index + 5:x}" * 64,
                        "size": 1,
                    }
                    for index, name in enumerate(
                        ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
                    )
                ],
            },
            "offsite": {"provider": "disabled", "optional": True},
            "elapsed_seconds": 960,
            "resource_usage": {
                "available": True,
                "scope": "cgroup-v2",
                "effective_memory_bytes": 4 * gib,
                "memory_peak_bytes": 2 * gib,
                "memory_peak_ratio": 0.5,
                "swap_peak_bytes": 0,
                "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
                "oom_count": 0,
                "oom_kill_count": 0,
            },
            "storage_after": {"free_gb": 4},
        }

    def test_exact_current_authority_backup_passes(self) -> None:
        errors = _backup_errors(
            self._evidence(),
            session="2026-07-29",
            etf_finished=datetime(2026, 7, 29, 15, 0, tzinfo=timezone.utc),
            site_manifest_sha256="3" * 64,
            now=datetime(2026, 7, 29, 18, 0, tzinfo=timezone.utc),
            authority_release_id="release-1",
            authority_pointer_generation=7,
            authority_pointer_sha256="1" * 64,
            authority_database_sha256="2" * 64,
        )
        self.assertEqual(errors, [])

    def test_pointer_generation_mismatch_fails(self) -> None:
        errors = _backup_errors(
            self._evidence(),
            session="2026-07-29",
            etf_finished=datetime(2026, 7, 29, 15, 0, tzinfo=timezone.utc),
            site_manifest_sha256="3" * 64,
            now=datetime(2026, 7, 29, 18, 0, tzinfo=timezone.utc),
            authority_pointer_generation=8,
        )
        self.assertIn("backup authority generation differs from the current pointer", errors)

    def test_legacy_same_second_snapshot_quantization_passes(self) -> None:
        evidence = self._evidence()
        evidence.update(
            {
                "backup_started_at": "2026-08-10T17:30:20.329214+00:00",
                "authority_snapshot_at": "2026-08-10T17:30:20Z",
                "restore_verified_at": "2026-08-10T17:35:10Z",
                "verified_at": "2026-08-10T17:35:12Z",
                "authority_target_date": "2026-08-10",
            }
        )
        errors = _backup_errors(
            evidence,
            session="2026-08-10",
            etf_finished=datetime(2026, 8, 10, 14, 45, tzinfo=timezone.utc),
            site_manifest_sha256="3" * 64,
            now=datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc),
        )
        self.assertNotIn("backup authority snapshot timestamp is missing or unordered", errors)

    def test_legacy_snapshot_one_second_early_still_fails(self) -> None:
        evidence = self._evidence()
        evidence.update(
            {
                "backup_started_at": "2026-08-10T17:30:20.329214+00:00",
                "authority_snapshot_at": "2026-08-10T17:30:19Z",
                "restore_verified_at": "2026-08-10T17:35:10Z",
                "verified_at": "2026-08-10T17:35:12Z",
                "authority_target_date": "2026-08-10",
            }
        )
        errors = _backup_errors(
            evidence,
            session="2026-08-10",
            etf_finished=datetime(2026, 8, 10, 14, 45, tzinfo=timezone.utc),
            site_manifest_sha256="3" * 64,
            now=datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc),
        )
        self.assertIn("backup authority snapshot timestamp is missing or unordered", errors)

    def test_fractional_snapshot_before_start_still_fails(self) -> None:
        evidence = self._evidence()
        evidence.update(
            {
                "backup_started_at": "2026-08-10T17:30:20.329214+00:00",
                "authority_snapshot_at": "2026-08-10T17:30:20.100000Z",
                "restore_verified_at": "2026-08-10T17:35:10Z",
                "verified_at": "2026-08-10T17:35:12Z",
                "authority_target_date": "2026-08-10",
            }
        )
        errors = _backup_errors(
            evidence,
            session="2026-08-10",
            etf_finished=datetime(2026, 8, 10, 14, 45, tzinfo=timezone.utc),
            site_manifest_sha256="3" * 64,
            now=datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc),
        )
        self.assertIn("backup authority snapshot timestamp is missing or unordered", errors)

    def test_corrective_full_after_etf_is_the_final_site_lineage(self) -> None:
        rows = [
            site_writer_record(
                "etf",
                stage="etf",
                started_at="2026-08-04T14:40:00Z",
                finished_at="2026-08-04T14:45:00Z",
                manifest_sha256="3" * 64,
            ),
            site_writer_record(
                "corrective-full",
                stage="full",
                started_at="2026-08-04T15:00:00Z",
                finished_at="2026-08-04T16:30:00Z",
                manifest_sha256="4" * 64,
            ),
            site_writer_record(
                "rejected",
                stage="full",
                started_at="2026-08-04T16:31:00Z",
                finished_at="2026-08-04T16:40:00Z",
                manifest_sha256="5" * 64,
                commit_status="rejected",
            ),
            site_writer_record(
                "after-backup-started",
                stage="full",
                started_at="2026-08-04T17:31:00Z",
                finished_at="2026-08-04T17:40:00Z",
                manifest_sha256="6" * 64,
            ),
        ]

        lineage = _final_site_lineage(
            rows,
            snapshot_at=datetime(2026, 8, 4, 17, 30, tzinfo=timezone.utc),
            not_before=datetime(2026, 8, 4, 14, 45, tzinfo=timezone.utc),
        )

        self.assertIsNotNone(lineage)
        assert lineage is not None
        self.assertEqual(lineage[0], datetime(2026, 8, 4, 16, 30, tzinfo=timezone.utc))
        self.assertEqual(lineage[1], "4" * 64)

    def test_late_committed_writer_matches_backup_but_keeps_session_invalid(self) -> None:
        def writer(
            stage: str,
            run_id: str,
            *,
            finished_at: str,
            manifest_sha256: str,
            site_promoted: bool,
        ) -> dict[str, object]:
            report = {
                "run_id": run_id,
                "stage": stage,
                "started_at": "2026-08-04T05:00:00Z",
                "finished_at": finished_at,
                "status": "success",
                "database_promoted": True,
                "site_promoted": site_promoted,
                "publish_target": "shadow",
                "authority_commit_status": "committed",
                "candidate_manifest_sha256": manifest_sha256,
                "authority_manifest_sha256": manifest_sha256,
            }
            return {
                "run_id": run_id,
                "stage": stage,
                "target": "2026-08-04",
                "started_at": report["started_at"],
                "finished_at": finished_at,
                "status": "success",
                "database_promoted": True,
                "site_promoted": site_promoted,
                "publish_target": "shadow",
                "report": report,
                "malformed": None,
                "column_mismatches": [],
            }

        rows = [
            writer(
                "market-close",
                "market-close",
                finished_at="2026-08-04T06:00:00Z",
                manifest_sha256="1" * 64,
                site_promoted=True,
            ),
            writer(
                "mainforce",
                "mainforce",
                finished_at="2026-08-04T09:00:00Z",
                manifest_sha256="1" * 64,
                site_promoted=False,
            ),
            writer(
                "full",
                "clean-full",
                finished_at="2026-08-04T11:00:00Z",
                manifest_sha256="2" * 64,
                site_promoted=True,
            ),
            writer(
                "etf",
                "etf",
                finished_at="2026-08-04T14:45:00Z",
                manifest_sha256="3" * 64,
                site_promoted=True,
            ),
            writer(
                "full",
                "late-corrective-full",
                finished_at="2026-08-04T16:30:00Z",
                manifest_sha256="4" * 64,
                site_promoted=True,
            ),
        ]
        backup = {
            "authority_target_date": "2026-08-04",
            "backup_started_at": "2026-08-04T17:30:00Z",
            "authority_snapshot_at": "2026-08-04T17:31:00Z",
            "verified_at": "2026-08-04T17:46:00Z",
            "backup_release": "20260804T173000Z",
            "authority_release_id": "release-1",
        }

        def fake_run_errors(record: dict[str, object], **_: object) -> list[str]:
            if record.get("run_id") == "late-corrective-full":
                return ["writer missed its Taipei completion deadline"]
            return []

        with (
            patch(
                "scripts.ops.gcp_shadow_acceptance._run_errors",
                side_effect=fake_run_errors,
            ),
            patch(
                "scripts.ops.gcp_shadow_acceptance._backup_errors",
                return_value=[],
            ) as backup_errors,
        ):
            result = evaluate_session(
                "2026-08-04",
                runs=rows,
                backups=[backup],
                coverage={"2026-08-04": 1900},
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 4, 18, 0, tzinfo=timezone.utc),
            )

        self.assertEqual(result["status"], "invalid")
        self.assertIn(
            "full late-corrective-full: writer missed its Taipei completion deadline",
            result["errors"],
        )
        self.assertEqual(result["backup"]["backup_release"], "20260804T173000Z")
        self.assertEqual(backup_errors.call_args.kwargs["site_manifest_sha256"], "4" * 64)
        self.assertEqual(
            backup_errors.call_args.kwargs["etf_finished"],
            datetime(2026, 8, 4, 16, 30, tzinfo=timezone.utc),
        )


class DispatchTerminalAcceptanceTests(unittest.TestCase):
    SESSION = "2026-08-12"

    def test_first_window_preclose_terminal_maps_outside_observation_scope(self) -> None:
        terminal = self._terminal(
            "kline-backfill-0230", "kline-backfill", "2026-08-31T18:30:00Z",
            "2026-08-31T18:34:00Z", execution="exec-predecessor",
        )
        record = site_writer_record(
            "predecessor", stage="kline-backfill", started_at="2026-08-31T18:31:00Z",
            finished_at="2026-08-31T18:33:00Z", manifest_sha256="b" * 64,
            site_promoted=False, target="2026-08-31", cloud_run_execution="exec-predecessor",
        )
        health = _audit_writer_terminal_health(
            runs=[record], dispatch_terminals=[terminal],
            official_sessions=["2026-09-01", "2026-09-02"],
            mapping_official_sessions=["2026-08-31", "2026-09-01", "2026-09-02"],
            shadow_url="https://shadow.example.test",
            now=datetime(2026, 9, 2, 20, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(health["global_errors"], [])
        self.assertEqual(health["healthy_run_ids"], set())
        self.assertTrue(all(not errors for errors in health["session_errors"].values()))

    def test_historical_holiday_core_launch_invalidates_only_prior_session(self) -> None:
        rows = [{"Date": "1150925", "Description": "依規定放假1日。"}]
        terminal = self._terminal(
            "full-1825", "full", "2026-09-25T10:25:00Z",
            "2026-09-25T11:45:00Z", execution="exec-holiday-full",
        )
        record = site_writer_record(
            "holiday-full", stage="full", started_at="2026-09-25T10:26:00Z",
            finished_at="2026-09-25T11:44:00Z", manifest_sha256="b" * 64,
            target="2026-09-25", cloud_run_execution="exec-holiday-full",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            health = _audit_writer_terminal_health(
                runs=[record], dispatch_terminals=[terminal],
                official_sessions=["2026-09-24", "2026-09-29"], calendar_rows=rows,
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 9, 29, 20, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(health["global_errors"], [])
        self.assertEqual(health["session_errors"]["2026-09-29"], [])
        self.assertTrue(any("official non-trading day" in value for value in health["session_errors"]["2026-09-24"]))
        self.assertNotIn("holiday-full", health["healthy_run_ids"])

    def test_holiday_launch_cannot_earn_credit_even_with_correct_prior_target(self) -> None:
        terminal = self._terminal(
            "etf-2040", "etf", "2026-09-28T12:40:00Z",
            "2026-09-28T12:50:00Z", execution="exec-holiday-etf",
        )
        record = site_writer_record(
            "holiday-etf", stage="etf", started_at="2026-09-28T12:41:00Z",
            finished_at="2026-09-28T12:49:00Z", manifest_sha256="b" * 64,
            target="2026-09-24", cloud_run_execution="exec-holiday-etf",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            health = _audit_writer_terminal_health(
                runs=[record], dispatch_terminals=[terminal],
                official_sessions=["2026-09-24", "2026-09-29"],
                calendar_rows=[{"Date": "1150928", "Description": "依規定放假1日。"}],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 9, 29, 20, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(health["session_errors"]["2026-09-24"])
        self.assertNotIn("holiday-etf", health["healthy_run_ids"])

    def test_holiday_mapping_never_infers_missing_calendar_year(self) -> None:
        terminal = self._terminal(
            "full-1825", "full", "2026-09-25T10:25:00Z",
            "2026-09-25T11:45:00Z", execution="exec-holiday-full",
        )
        self.assertIsNone(_mapped_terminal_session(
            terminal, official_sessions=["2026-09-24", "2026-09-29"]
        ))
        with self.assertRaises(AuthorityError):
            _mapped_terminal_session(
                terminal, official_sessions=["2026-09-24", "2026-09-29"],
                calendar_rows=[{"Date": "1140101", "Description": "依規定放假1日。"}],
            )

    def test_old_terminal_outside_window_needs_no_old_calendar_year(self) -> None:
        terminal = self._terminal(
            "full-1825", "full", "2026-09-25T10:25:00Z",
            "2026-09-25T11:45:00Z", execution="exec-old-holiday-full",
        )
        health = _audit_writer_terminal_health(
            runs=[], dispatch_terminals=[terminal],
            official_sessions=["2027-01-04", "2027-01-05"],
            calendar_rows=[{"Date": "1160101", "Description": "依規定放假1日。"}],
            shadow_url="https://shadow.example.test",
            now=datetime(2027, 1, 5, 20, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(all(not errors for errors in health["session_errors"].values()))

    def _terminal(
        self,
        event_id: str,
        stage: str,
        scheduled_at: str,
        completion_time: str,
        *,
        execution: str | None,
        status: str = "success",
        attempt: int = 1,
    ) -> dict[str, object]:
        scheduled = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
        completed = datetime.fromisoformat(completion_time.replace("Z", "+00:00"))
        local_date = scheduled.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        return {
            "schema_version": 1,
            "schedule_policy": SCHEDULE_POLICY,
            "schedule_policy_version": SCHEDULE_POLICY_VERSION,
            "schedule_policy_effective_official_session": (
                SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
            ),
            "pipeline_image": TEST_PIPELINE_IMAGE,
            "scheduled_date": local_date,
            "event_id": event_id,
            "stage": stage,
            "scheduled_at": scheduled_at,
            "attempt": attempt,
            "operation": f"operations/{event_id}-{attempt}",
            "execution": execution,
            "status": status,
            "error": None if status == "success" else "injected terminal failure",
            "create_time": (scheduled + timedelta(seconds=2)).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z"),
            "start_time": (scheduled + timedelta(seconds=5)).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z"),
            "completion_time": completion_time,
            "observed_at": (completed + timedelta(minutes=1)).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z"),
            "generation": attempt,
            "key": (
                f"evidence/dispatch-terminals/{local_date}/{event_id}/{attempt}.json"
            ),
            "policy_scope": True,
            "creditable": execution is not None,
            "intrinsic_errors": [],
        }

    @staticmethod
    def _terminal_payload(terminal: dict[str, object]) -> dict[str, object]:
        internal = {
            "generation",
            "scheduled_date",
            "key",
            "policy_scope",
            "creditable",
            "intrinsic_errors",
        }
        return {
            field: value for field, value in terminal.items() if field not in internal
        }

    def _load_one_terminal(
        self,
        terminal: dict[str, object],
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        key = str(terminal["key"])
        raw = json.dumps(self._terminal_payload(terminal)).encode()
        return _load_dispatch_terminals(
            RawStore({key: (raw, 7)}),
            now=now or datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )[0]

    def _terminals(self) -> list[dict[str, object]]:
        return [
            self._terminal(
                "market-close-1345",
                "market-close",
                "2026-08-12T05:45:00Z",
                "2026-08-12T06:00:00Z",
                execution="exec-market",
            ),
            self._terminal(
                "mainforce-1620",
                "mainforce",
                "2026-08-12T08:20:00Z",
                "2026-08-12T10:10:00Z",
                execution="exec-mainforce",
            ),
            self._terminal(
                "full-1825",
                "full",
                "2026-08-12T10:25:00Z",
                "2026-08-12T11:30:00Z",
                execution="exec-full",
            ),
            self._terminal(
                "etf-2040",
                "etf",
                "2026-08-12T12:40:00Z",
                "2026-08-12T13:00:00Z",
                execution="exec-etf-1",
            ),
            self._terminal(
                "etf-2240",
                "etf",
                "2026-08-12T14:40:00Z",
                "2026-08-12T14:50:00Z",
                execution="exec-etf-2",
            ),
        ]

    def _runs(self) -> list[dict[str, object]]:
        rows = [
            site_writer_record(
                "market",
                stage="market-close",
                started_at="2026-08-12T05:46:00Z",
                finished_at="2026-08-12T05:59:00Z",
                manifest_sha256="1" * 64,
                cloud_run_execution="exec-market",
                target=self.SESSION,
            ),
            site_writer_record(
                "mainforce",
                stage="mainforce",
                started_at="2026-08-12T09:55:00Z",
                finished_at="2026-08-12T10:09:00Z",
                manifest_sha256="1" * 64,
                site_promoted=False,
                cloud_run_execution="exec-mainforce",
                target=self.SESSION,
            ),
            site_writer_record(
                "full",
                stage="full",
                started_at="2026-08-12T10:26:00Z",
                finished_at="2026-08-12T11:29:00Z",
                manifest_sha256="2" * 64,
                cloud_run_execution="exec-full",
                target=self.SESSION,
            ),
            site_writer_record(
                "etf-1",
                stage="etf",
                started_at="2026-08-12T12:41:00Z",
                finished_at="2026-08-12T12:59:00Z",
                manifest_sha256="3" * 64,
                cloud_run_execution="exec-etf-1",
                target=self.SESSION,
            ),
            site_writer_record(
                "etf-2",
                stage="etf",
                started_at="2026-08-12T14:41:00Z",
                finished_at="2026-08-12T14:49:00Z",
                manifest_sha256="4" * 64,
                cloud_run_execution="exec-etf-2",
                target=self.SESSION,
            ),
        ]
        return rows

    def _evaluate(
        self,
        terminals: list[dict[str, object]],
        runs: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        backup = {
            "authority_target_date": self.SESSION,
            "backup_started_at": "2026-08-12T17:30:00Z",
            "authority_snapshot_at": "2026-08-12T17:31:00Z",
            "verified_at": "2026-08-12T17:46:00Z",
            "backup_release": "20260804T173000Z",
            "authority_release_id": "release-1",
        }
        with (
            patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]),
            patch("scripts.ops.gcp_shadow_acceptance._backup_errors", return_value=[]),
        ):
            return evaluate_session(
                self.SESSION,
                runs=runs or self._runs(),
                dispatch_terminals=terminals,
                backups=[backup],
                coverage={self.SESSION: 1900},
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                official_sessions=[self.SESSION],
            )

    def test_every_writer_is_bound_to_one_terminal_success(self) -> None:
        result = self._evaluate(self._terminals())
        self.assertEqual(result["status"], "valid")
        self.assertEqual(len(result["dispatch_terminals"]), 5)

    def test_failed_lro_invalidates_a_successful_writer_journal(self) -> None:
        terminals = self._terminals()
        terminals[1]["status"] = "failed"
        terminals[1]["error"] = "deadline exceeded"
        result = self._evaluate(terminals)
        self.assertEqual(result["status"], "invalid")
        self.assertTrue(
            any("not terminal-success" in error for error in result["errors"])
        )

    def test_missing_scheduled_event_and_unbound_writer_fail_closed(self) -> None:
        terminals = self._terminals()[1:]
        result = self._evaluate(terminals)
        self.assertEqual(result["status"], "invalid")
        self.assertIn(
            "missing terminal Cloud Run evidence for market-close-1345",
            result["errors"],
        )
        self.assertTrue(
            any("not bound to exactly one" in error for error in result["errors"])
        )

    def test_lro_completion_deadline_not_inner_writer_time_is_authoritative(self) -> None:
        terminals = self._terminals()
        terminals[1]["completion_time"] = "2026-08-12T10:20:01Z"
        terminals[1]["observed_at"] = "2026-08-12T10:21:00Z"
        result = self._evaluate(terminals)
        self.assertEqual(result["status"], "invalid")
        self.assertTrue(
            any("operation missed" in error for error in result["errors"])
        )

    def test_loader_binds_key_generation_and_payload(self) -> None:
        terminal = self._terminals()[1]
        key = (
            "evidence/dispatch-terminals/2026-08-12/"
            "mainforce-1620/1.json"
        )
        raw = json.dumps(
            self._terminal_payload(terminal)
        ).encode()
        loaded = _load_dispatch_terminals(
            RawStore({key: (raw, 7)}),
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(loaded[0]["generation"], 7)
        self.assertEqual(loaded[0]["execution"], "exec-mainforce")

    def test_null_execution_terminal_is_durable_but_never_creditable(self) -> None:
        for status, error in (("success", None), ("failed", "13: no Execution")):
            with self.subTest(status=status):
                terminal = self._terminals()[1]
                terminal.update(
                    status=status,
                    error=error,
                    execution=None,
                    create_time=None,
                    start_time=None,
                    completion_time=None,
                )
                loaded = self._load_one_terminal(terminal)
                self.assertTrue(loaded["policy_scope"])
                self.assertFalse(loaded["creditable"])
                self.assertTrue(loaded["intrinsic_errors"])

                terminals = self._terminals()
                terminals[1] = loaded
                result = self._evaluate(terminals)
                self.assertEqual(result["status"], "invalid")
                self.assertTrue(
                    any("execution" in error.lower() for error in result["errors"])
                )

    def test_partial_failed_execution_lifecycle_resets_only_its_session(self) -> None:
        terminal = self._terminals()[1]
        terminal.update(
            status="failed",
            error="4: Resource readiness deadline exceeded.",
            start_time=None,
            completion_time=None,
        )
        loaded = self._load_one_terminal(terminal)
        self.assertTrue(loaded["policy_scope"])
        self.assertFalse(loaded["creditable"])
        self.assertIn(
            "Cloud Run execution lifecycle timestamps are incomplete",
            loaded["intrinsic_errors"],
        )

        health = _audit_writer_terminal_health(
            runs=[],
            dispatch_terminals=[loaded],
            official_sessions=[self.SESSION],
            shadow_url="https://shadow.example.test",
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(health["session_errors"][self.SESSION])

    def test_nonprefix_execution_lifecycle_remains_malformed(self) -> None:
        terminal = self._terminals()[1]
        terminal.update(start_time=None)
        with self.assertRaisesRegex(
            AuthorityError, "lifecycle timestamps are inconsistent"
        ):
            self._load_one_terminal(terminal)

    def test_legacy_full_1710_is_readable_but_never_creditable(self) -> None:
        terminal = self._terminal(
            "full-1710",
            "full",
            "2026-08-12T09:10:00Z",
            "2026-08-12T10:00:00Z",
            execution="legacy-full",
        )
        terminal["key"] = (
            "evidence/dispatch-terminals/2026-08-12/full-1710/1.json"
        )
        payload = self._terminal_payload(terminal)
        payload.pop("schedule_policy")
        payload.pop("schedule_policy_version")
        payload.pop("schedule_policy_effective_official_session")
        loaded = _load_dispatch_terminals(
            RawStore({str(terminal["key"]): (json.dumps(payload).encode(), 3)}),
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )[0]
        self.assertFalse(loaded["policy_scope"])
        self.assertFalse(loaded["creditable"])

    def test_pre_epoch_current_slot_is_readable_but_cannot_seed_the_suffix(self) -> None:
        terminal = self._terminal(
            "mainforce-1620",
            "mainforce",
            "2026-08-11T08:20:00Z",
            "2026-08-11T10:10:00Z",
            execution="pre-epoch-mainforce",
        )
        terminal["key"] = (
            "evidence/dispatch-terminals/2026-08-11/mainforce-1620/1.json"
        )
        payload = self._terminal_payload(terminal)
        payload.pop("schedule_policy")
        payload.pop("schedule_policy_version")
        payload.pop("schedule_policy_effective_official_session")
        loaded = _load_dispatch_terminals(
            RawStore({str(terminal["key"]): (json.dumps(payload).encode(), 2)}),
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )[0]
        self.assertFalse(loaded["policy_scope"])
        self.assertFalse(loaded["creditable"])

    def test_current_inflight_v1_terminal_is_readable_but_not_v2_creditable(self) -> None:
        terminal = self._terminals()[1]
        payload = self._terminal_payload(terminal)
        payload.pop("schedule_policy")
        payload.pop("schedule_policy_version")
        payload.pop("schedule_policy_effective_official_session")
        payload.pop("pipeline_image")
        loaded = _load_dispatch_terminals(
            RawStore({str(terminal["key"]): (json.dumps(payload).encode(), 2)}),
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )[0]
        self.assertTrue(loaded["policy_scope"])
        self.assertFalse(loaded["creditable"])
        self.assertTrue(
            any("launch-bound" in error for error in loaded["intrinsic_errors"])
        )

    def test_policy_or_image_mismatch_between_terminal_and_journal_fails_session(self) -> None:
        terminal = self._terminals()[1]
        record = self._runs()[1]
        variants = (
            dict(record, schedule_policy_version=1),
            dict(
                record,
                pipeline_image=(
                    "us-west1-docker.pkg.dev/test/twn-stock/pipeline@sha256:"
                    + "b" * 64
                ),
            ),
            dict(record),
        )
        terminals = (terminal, terminal, dict(terminal, schedule_policy="other-policy"))
        for candidate, candidate_terminal in zip(variants, terminals, strict=True):
            with self.subTest(
                policy=candidate.get("schedule_policy_version"),
                image=candidate.get("pipeline_image"),
                terminal_policy=candidate_terminal.get("schedule_policy"),
            ), patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
                health = _audit_writer_terminal_health(
                    runs=[candidate],
                    dispatch_terminals=[candidate_terminal],
                    official_sessions=[self.SESSION],
                    shadow_url="https://shadow.example.test",
                    now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                )
            self.assertEqual(health["global_errors"], [])
            self.assertTrue(health["session_errors"][self.SESSION])

    def test_mapped_missing_terminal_resets_only_its_target_session(self) -> None:
        record = self._runs()[0]
        other = "2026-08-13"
        health = _audit_writer_terminal_health(
            runs=[record],
            dispatch_terminals=[],
            official_sessions=[self.SESSION, other],
            shadow_url="https://shadow.example.test",
            now=datetime(2026, 8, 13, 18, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(health["session_errors"][self.SESSION])
        self.assertEqual(health["session_errors"][other], [])

    def test_loader_rejects_noncanonical_or_internally_inconsistent_terminals(self) -> None:
        mutations = (
            ("observed_at", "2026-08-12T10:11:00+00:00", "canonical aware UTC"),
            ("error", "unexpected", "status/error"),
            ("completion_time", "2026-08-12T08:20:03Z", "timestamps"),
            ("attempt", "1", "malformed"),
        )
        for field, value, message in mutations:
            with self.subTest(field=field):
                terminal = self._terminals()[1]
                payload = self._terminal_payload(terminal)
                payload[field] = value
                with self.assertRaisesRegex(AuthorityError, message):
                    _load_dispatch_terminals(
                        RawStore(
                            {
                                str(terminal["key"]): (
                                    json.dumps(payload).encode(),
                                    1,
                                )
                            }
                        ),
                        now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                    )

    def test_loader_rejects_duplicate_operation_and_execution_identities(self) -> None:
        first, second = self._terminals()[:2]
        second = deepcopy(second)
        for identity, message in (
            ("operation", "operation identity is duplicated"),
            ("execution", "execution identity is duplicated"),
        ):
            with self.subTest(identity=identity):
                candidate = deepcopy(second)
                candidate[identity] = first[identity]
                rows = {
                    str(first["key"]): (
                        json.dumps(self._terminal_payload(first)).encode(),
                        1,
                    ),
                    str(candidate["key"]): (
                        json.dumps(self._terminal_payload(candidate)).encode(),
                        1,
                    ),
                }
                with self.assertRaisesRegex(AuthorityError, message):
                    _load_dispatch_terminals(
                        RawStore(rows),
                        now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                    )

    def test_global_writer_journal_audit_enforces_one_to_one_and_targets(self) -> None:
        baseline = self._runs()[0]
        cases: tuple[tuple[str, dict[str, object]], ...] = (
            ("unbound", baseline),
            (
                "malformed",
                dict(baseline, target=None, target_malformed=True),
            ),
            (
                "future",
                dict(baseline, target="2026-08-13", target_malformed=False),
            ),
            (
                "conflicting",
                dict(baseline, column_mismatches=["journal:status"]),
            ),
        )
        for label, record in cases:
            with self.subTest(label=label):
                health = _audit_writer_terminal_health(
                    runs=[record],
                    dispatch_terminals=[],
                    official_sessions=[self.SESSION],
                    shadow_url="https://shadow.example.test",
                    now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                )
                if label == "unbound":
                    self.assertEqual(health["global_errors"], [])
                    self.assertTrue(health["session_errors"][self.SESSION])
                else:
                    self.assertTrue(health["global_errors"])

    def test_exact_terminal_writer_journal_timestamp_interval_is_required(self) -> None:
        terminal = self._terminals()[1]
        record = self._runs()[1]
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            healthy = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[self.SESSION],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(healthy["global_errors"], [])
        self.assertEqual(healthy["session_errors"][self.SESSION], [])
        self.assertIn(record["run_id"], healthy["healthy_run_ids"])

        violations = (
            ("started_at", "2026-08-12T08:20:04Z"),
            ("recorded_at", "2026-08-12T10:08:59Z"),
            ("recorded_at", "2026-08-12T10:10:01Z"),
            ("finished_at", "2026-08-12T10:10:01Z"),
        )
        for field, value in violations:
            with self.subTest(field=field, value=value):
                broken = dict(record, **{field: value})
                with patch(
                    "scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]
                ):
                    health = _audit_writer_terminal_health(
                        runs=[broken],
                        dispatch_terminals=[terminal],
                        official_sessions=[self.SESSION],
                        shadow_url="https://shadow.example.test",
                        now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
                    )
                self.assertTrue(
                    any(
                        "totally ordered" in error
                        for error in health["session_errors"][self.SESSION]
                    )
                )

    def test_failed_terminal_without_journal_maps_to_its_official_session(self) -> None:
        terminal = self._terminals()[1]
        terminal.update(status="failed", error="13: failed before writer journal")
        health = _audit_writer_terminal_health(
            runs=[],
            dispatch_terminals=[terminal],
            official_sessions=[self.SESSION],
            shadow_url="https://shadow.example.test",
            now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(health["session_errors"][self.SESSION])
        self.assertTrue(
            any(
                "not terminal-success" in error
                for error in health["session_errors"][self.SESSION]
            )
        )

    def test_saturday_full_is_supplemental_but_failure_resets_friday(self) -> None:
        friday = "2026-08-14"
        terminal = self._terminal(
            "full-sat-0930",
            "full",
            "2026-08-15T01:30:00Z",
            "2026-08-15T03:30:00Z",
            execution="exec-saturday-full",
        )
        record = site_writer_record(
            "saturday-full",
            stage="full",
            started_at="2026-08-15T01:31:00Z",
            finished_at="2026-08-15T03:29:00Z",
            recorded_at="2026-08-15T03:29:30Z",
            manifest_sha256="a" * 64,
            target=friday,
            cloud_run_execution="exec-saturday-full",
        )
        now = datetime(2026, 8, 15, 5, 0, tzinfo=timezone.utc)
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            clean = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[friday],
                shadow_url="https://shadow.example.test",
                now=now,
            )
        self.assertEqual(clean["global_errors"], [])
        self.assertEqual(clean["session_errors"][friday], [])
        self.assertIn("saturday-full", clean["healthy_run_ids"])

        failed_terminal = dict(
            terminal, status="failed", error="13: Saturday full failed"
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            failed = _audit_writer_terminal_health(
                runs=[dict(record, status="failed")],
                dispatch_terminals=[failed_terminal],
                official_sessions=[friday],
                shadow_url="https://shadow.example.test",
                now=now,
            )
        self.assertTrue(failed["session_errors"][friday])

        with (
            patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]),
            patch("scripts.ops.gcp_shadow_acceptance._backup_errors", return_value=[]),
        ):
            result = evaluate_session(
                friday,
                runs=[record],
                dispatch_terminals=[terminal],
                backups=[],
                coverage={friday: 1900},
                shadow_url="https://shadow.example.test",
                now=now,
                official_sessions=[friday],
            )
        self.assertIn("missing terminal Cloud Run evidence for full-1825", result["errors"])
        self.assertEqual(result["dispatch_terminals"], [])

    def test_maintenance_writer_requires_a_terminal_binding(self) -> None:
        terminal = self._terminal(
            "mainforce-backfill-2330",
            "mainforce-backfill",
            "2026-08-12T15:30:00Z",
            "2026-08-12T16:00:00Z",
            execution="exec-mainforce-backfill",
        )
        record = site_writer_record(
            "mainforce-backfill",
            stage="mainforce-backfill",
            started_at="2026-08-12T15:31:00Z",
            finished_at="2026-08-12T15:59:00Z",
            recorded_at="2026-08-12T15:59:30Z",
            manifest_sha256="b" * 64,
            site_promoted=False,
            target=self.SESSION,
            cloud_run_execution="exec-mainforce-backfill",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            healthy = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[self.SESSION],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
            )
            unbound = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[],
                official_sessions=[self.SESSION],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc),
            )
        self.assertIn("mainforce-backfill", healthy["healthy_run_ids"])
        self.assertEqual(unbound["global_errors"], [])
        self.assertTrue(unbound["session_errors"][self.SESSION])

    def test_future_maintenance_target_binding_handles_preclose_and_midnight(self) -> None:
        cases = (
            (
                "kline-backfill-0230",
                "kline-backfill",
                "2026-08-18T18:30:00Z",
                "2026-08-18T19:00:00Z",
                "2026-08-18T18:31:00Z",
                "2026-08-18T18:59:00Z",
                "2026-08-18T18:59:30Z",
                "2026-08-18",
            ),
            (
                "mainforce-backfill-2330",
                "mainforce-backfill",
                "2026-08-18T15:30:00Z",
                "2026-08-18T17:00:00Z",
                "2026-08-18T15:31:00Z",
                "2026-08-18T16:59:00Z",
                "2026-08-18T16:59:30Z",
                "2026-08-18",
            ),
        )
        official = ["2026-08-18", "2026-08-19"]
        for (
            event_id,
            stage,
            scheduled_at,
            completion_time,
            started_at,
            finished_at,
            recorded_at,
            target,
        ) in cases:
            with self.subTest(event_id=event_id):
                execution = f"exec-{event_id}"
                terminal = self._terminal(
                    event_id,
                    stage,
                    scheduled_at,
                    completion_time,
                    execution=execution,
                )
                record = site_writer_record(
                    event_id,
                    stage=stage,
                    started_at=started_at,
                    finished_at=finished_at,
                    recorded_at=recorded_at,
                    manifest_sha256="b" * 64,
                    site_promoted=False,
                    target=target,
                    cloud_run_execution=execution,
                )
                with patch(
                    "scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]
                ):
                    health = _audit_writer_terminal_health(
                        runs=[record],
                        dispatch_terminals=[terminal],
                        official_sessions=official,
                        shadow_url="https://shadow.example.test",
                        now=datetime(2026, 8, 19, 20, 0, tzinfo=timezone.utc),
                    )
                self.assertEqual(health["global_errors"], [])
                self.assertEqual(health["session_errors"][target], [])
                self.assertIn(event_id, health["healthy_run_ids"])

    def test_exchange_holiday_backfill_maps_to_latest_prior_authority(self) -> None:
        friday = "2026-08-14"
        terminal = self._terminal(
            "mainforce-backfill-2330",
            "mainforce-backfill",
            "2026-08-17T15:30:00Z",
            "2026-08-17T16:00:00Z",
            execution="exec-holiday-backfill",
        )
        record = site_writer_record(
            "holiday-backfill",
            stage="mainforce-backfill",
            started_at="2026-08-17T15:31:00Z",
            finished_at="2026-08-17T15:59:00Z",
            recorded_at="2026-08-17T15:59:30Z",
            manifest_sha256="b" * 64,
            site_promoted=False,
            target=friday,
            cloud_run_execution="exec-holiday-backfill",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            health = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[friday, "2026-08-18"],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 17, 18, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(health["global_errors"], [])
        self.assertEqual(health["session_errors"][friday], [])
        self.assertIn("holiday-backfill", health["healthy_run_ids"])

    def test_legacy_completion_date_mismatch_stays_invalid_but_not_global(self) -> None:
        friday = "2026-08-14"
        later = "2026-08-18"
        terminal = self._terminal(
            "mainforce-backfill-2330",
            "mainforce-backfill",
            "2026-08-14T15:30:00Z",
            "2026-08-14T17:00:00Z",
            execution="exec-legacy-midnight",
        )
        # This is the old producer shape: no explicit expected_session caused
        # normalization to fall back to the Saturday completion date.
        record = site_writer_record(
            "legacy-midnight",
            stage="mainforce-backfill",
            started_at="2026-08-14T15:31:00Z",
            finished_at="2026-08-14T16:59:00Z",
            recorded_at="2026-08-14T16:59:30Z",
            manifest_sha256="b" * 64,
            site_promoted=False,
            target="2026-08-15",
            cloud_run_execution="exec-legacy-midnight",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            health = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[friday, later],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 18, 18, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(
            any(
                "conflicts with mapped session" in value
                for value in health["session_errors"][friday]
            )
        )
        self.assertEqual(health["session_errors"][later], [])
        self.assertNotIn("legacy-midnight", health["healthy_run_ids"])

    def test_legacy_preclose_date_mismatch_stays_invalid_but_not_global(self) -> None:
        monday = "2026-08-17"
        tuesday = "2026-08-18"
        terminal = self._terminal(
            "kline-backfill-0230",
            "kline-backfill",
            "2026-08-17T18:30:00Z",
            "2026-08-17T19:00:00Z",
            execution="exec-legacy-preclose",
        )
        # Old normalization used Tuesday's 02:59 completion date even though
        # the writer had restored Monday's latest closed authority.
        record = site_writer_record(
            "legacy-preclose",
            stage="kline-backfill",
            started_at="2026-08-17T18:31:00Z",
            finished_at="2026-08-17T18:59:00Z",
            recorded_at="2026-08-17T18:59:30Z",
            manifest_sha256="b" * 64,
            site_promoted=False,
            target=tuesday,
            cloud_run_execution="exec-legacy-preclose",
        )
        with patch("scripts.ops.gcp_shadow_acceptance._run_errors", return_value=[]):
            health = _audit_writer_terminal_health(
                runs=[record],
                dispatch_terminals=[terminal],
                official_sessions=[monday, tuesday],
                shadow_url="https://shadow.example.test",
                now=datetime(2026, 8, 18, 18, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(health["global_errors"], [])
        self.assertTrue(
            any(
                "conflicts with mapped session" in value
                for value in health["session_errors"][monday]
            )
        )
        self.assertEqual(health["session_errors"][tuesday], [])
        self.assertNotIn("legacy-preclose", health["healthy_run_ids"])


class WriterResourcePolicyTests(unittest.TestCase):
    def _deadline_record(self, stage: str, *, finished_at: str) -> dict[str, object]:
        gib = 1024**3
        memory_gb = 8 if stage == "full" else 4
        started_at = (
            "2026-08-04T10:25:00Z" if stage == "full" else "2026-08-04T08:20:00Z"
        )
        manifest = "a" * 64
        report = {
            "run_id": f"{stage}-deadline",
            "stage": stage,
            "started_at": started_at,
            "finished_at": finished_at,
            "status": "success",
            "database_promoted": True,
            "site_promoted": stage == "full",
            "publish_target": "shadow",
            "authority_commit_status": "committed",
            "candidate_manifest_sha256": manifest,
            "authority_manifest_sha256": manifest,
            "lock_wait_seconds": 0,
            "elapsed_seconds": 7500 if stage == "full" else 7200,
            "resource_usage": {
                "available": True,
                "scope": "cgroup-v2",
                "effective_memory_bytes": memory_gb * gib,
                "memory_peak_bytes": 2 * gib,
                "memory_peak_ratio": 2 / memory_gb,
                "swap_peak_bytes": 0,
                "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
                "oom_count": 0,
                "oom_kill_count": 0,
            },
            "storage_before": {"free_gb": 2, "total_gb": 10},
            "storage_after": {"free_gb": 2, "total_gb": 10},
            "stage_report": {
                "target_date": "2026-08-04",
                "validation": {"ok": True},
            },
        }
        return {
            "run_id": report["run_id"],
            "stage": stage,
            "target": "2026-08-04",
            "started_at": started_at,
            "finished_at": finished_at,
            "status": "success",
            "database_promoted": True,
            "site_promoted": stage == "full",
            "publish_target": "shadow",
            "report": report,
            "malformed": None,
            "column_mismatches": [],
        }

    def test_mainforce_and_full_deadline_boundaries_are_fail_closed(self) -> None:
        cases = (
            ("mainforce", "2026-08-04T10:20:00Z"),
            ("full", "2026-08-04T12:35:00Z"),
        )
        with (
            patch("scripts.ops.gcp_shadow_acceptance._site_errors", return_value=[]),
            patch(
                "scripts.ops.gcp_shadow_acceptance._full_manifest_errors",
                return_value=[],
            ),
        ):
            for stage, exact_finish in cases:
                with self.subTest(stage=stage):
                    exact = self._deadline_record(stage, finished_at=exact_finish)
                    self.assertNotIn(
                        "writer missed its Taipei completion deadline",
                        _run_errors(
                            exact,
                            session="2026-08-04",
                            shadow_url="https://shadow.example.test",
                            now=datetime(2026, 8, 4, 13, 0, tzinfo=timezone.utc),
                        ),
                    )
                    late_finish = (
                        datetime.fromisoformat(exact_finish.replace("Z", "+00:00"))
                        + timedelta(seconds=1)
                    ).isoformat().replace("+00:00", "Z")
                    late = self._deadline_record(stage, finished_at=late_finish)
                    self.assertIn(
                        "writer missed its Taipei completion deadline",
                        _run_errors(
                            late,
                            session="2026-08-04",
                            shadow_url="https://shadow.example.test",
                            now=datetime(2026, 8, 4, 13, 0, tzinfo=timezone.utc),
                        ),
                    )

    def test_full_requires_the_configured_eight_gibibytes(self) -> None:
        gib = 1024**3
        resource = {
            "available": True,
            "scope": "cgroup-v2",
            "effective_memory_bytes": 8 * gib,
            "memory_peak_bytes": 6 * gib,
            "memory_peak_ratio": 0.75,
            "swap_peak_bytes": 0,
            "memory_events": {"oom": 0, "oom_kill": 0, "oom_group_kill": 0},
            "oom_count": 0,
            "oom_kill_count": 0,
        }

        self.assertEqual(STAGE_POLICY["full"]["memory_gb"], 8)
        self.assertEqual(_resource_errors({"resource_usage": resource}, memory_gb=8), [])
        self.assertIn(
            "effective memory does not match the configured Cloud Run job",
            _resource_errors({"resource_usage": resource}, memory_gb=6),
        )

    def test_cloud_run_terminal_success_maxrss_upper_bound_is_accepted(self) -> None:
        gib = 1024**3
        resource = {
            "available": True,
            "scope": "process-tree-rusage-upper-bound",
            "host_memory_bytes": 8 * gib,
            "host_swap_bytes": 0,
            "effective_memory_bytes": 8 * gib,
            "memory_limit_bytes": 8 * gib,
            "memory_peak_bytes": int(6.5 * gib),
            "memory_peak_ratio": 0.8125,
            "swap_peak_bytes": 0,
            "memory_peak_semantics": (
                "parent_maxrss_plus_max_waited_child_maxrss_upper_bound"
            ),
            "process": {
                "self_peak_rss_bytes": int(0.5 * gib),
                "child_peak_rss_bytes": 6 * gib,
            },
            "terminal_success_observed": True,
            "memory_events_available": False,
            "cgroup_memory_peak_available": False,
            "memory_events": {},
            "oom_count": None,
            "oom_kill_count": None,
        }

        self.assertEqual(
            _resource_errors(
                {"status": "success", "resource_usage": resource}, memory_gb=8
            ),
            [],
        )
        over_limit = dict(resource, memory_peak_ratio=0.91)
        self.assertIn(
            "memory peak evidence is missing or exceeds 90%",
            _resource_errors(
                {"status": "success", "resource_usage": over_limit}, memory_gb=8
            ),
        )
        swapped = dict(resource, host_swap_bytes=1024)
        self.assertIn(
            "Cloud Run maxRSS fallback requires zero host swap",
            _resource_errors(
                {"status": "success", "resource_usage": swapped}, memory_gb=8
            ),
        )

    def test_mainforce_maxrss_requires_and_recomputes_supervisor_peak(self) -> None:
        gib = 1024**3
        resource = {
            "available": True,
            "scope": "process-tree-rusage-upper-bound",
            "host_memory_bytes": 4 * gib,
            "host_swap_bytes": 0,
            "effective_memory_bytes": 4 * gib,
            "memory_limit_bytes": 4 * gib,
            "memory_peak_bytes": int(2.5 * gib),
            "memory_peak_ratio": 0.625,
            "swap_peak_bytes": 0,
            "memory_peak_semantics": (
                "supervisor_maxrss_plus_parent_maxrss_plus_"
                "max_waited_child_maxrss_upper_bound"
            ),
            "process": {
                "self_peak_rss_bytes": int(0.25 * gib),
                "child_peak_rss_bytes": 2 * gib,
                "supervisor_peak_rss_bytes": int(0.25 * gib),
                # Cloud Run may legitimately run the outer Python supervisor
                # as container PID 1; capture independently proves identity.
                "supervisor_pid": 1,
            },
            "terminal_success_observed": True,
            "memory_events_available": False,
            "cgroup_memory_peak_available": False,
            "memory_events": {},
            "oom_count": None,
            "oom_kill_count": None,
        }

        self.assertEqual(
            _resource_errors(
                {"status": "success", "resource_usage": resource},
                memory_gb=4,
                require_supervisor=True,
            ),
            [],
        )
        missing = dict(resource, process={
            "self_peak_rss_bytes": int(0.25 * gib),
            "child_peak_rss_bytes": 2 * gib,
        })
        missing_errors = _resource_errors(
            {"status": "success", "resource_usage": missing},
            memory_gb=4,
            require_supervisor=True,
        )
        self.assertIn("Cloud Run mainforce supervisor maxRSS is missing", missing_errors)
        for invalid_pid in (0, -1, True):
            with self.subTest(invalid_pid=invalid_pid):
                invalid = deepcopy(resource)
                invalid["process"]["supervisor_pid"] = invalid_pid
                self.assertIn(
                    "Cloud Run mainforce supervisor maxRSS is missing",
                    _resource_errors(
                        {"status": "success", "resource_usage": invalid},
                        memory_gb=4,
                        require_supervisor=True,
                    ),
                )
        inconsistent = dict(resource, memory_peak_bytes=int(2.4 * gib))
        self.assertIn(
            "Cloud Run maxRSS fallback arithmetic is inconsistent",
            _resource_errors(
                {"status": "success", "resource_usage": inconsistent},
                memory_gb=4,
                require_supervisor=True,
            ),
        )

    def test_append_only_failed_attempt_survives_state_merge(self) -> None:
        run_id = "20260730T010203-full-42"
        report = {
            "run_id": run_id,
            "stage": "full",
            "status": "failed",
            "started_at": "2026-07-29T17:02:03Z",
            "finished_at": "2026-07-29T17:03:03Z",
            "publish_target": "shadow",
            "database_promoted": False,
            "site_promoted": False,
            "expected_session": "2026-07-29",
        }
        payload = {
            "schema_version": 1,
            "recorded_at": "2026-07-29T17:03:04Z",
            "cloud_run_execution": "twn-stock-full-failed",
            "record": report,
        }
        key = f"evidence/writer-attempts/{run_id}.json"
        store = RawStore({key: (json.dumps(payload).encode(), 1)})

        journal = _load_writer_attempts(store)
        merged = _merge_writer_runs([], journal)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["status"], "failed")
        self.assertEqual(merged[0]["target"], "2026-07-29")

    def test_writer_journal_requires_canonical_recorded_at_and_execution(self) -> None:
        run_id = "20260812T010203-full-42"
        report = {
            "run_id": run_id,
            "stage": "full",
            "status": "failed",
            "started_at": "2026-08-12T01:02:03Z",
            "finished_at": "2026-08-12T01:03:03Z",
            "publish_target": "shadow",
            "database_promoted": False,
            "site_promoted": False,
            "expected_session": "2026-08-12",
        }
        key = f"evidence/writer-attempts/{run_id}.json"
        for recorded_at, execution in (
            ("2026-08-12T01:03:04+00:00", "twn-stock-full-bad-time"),
            ("2026-08-12T01:03:04Z", "bad/execution"),
        ):
            with self.subTest(recorded_at=recorded_at, execution=execution):
                payload = {
                    "schema_version": 1,
                    "recorded_at": recorded_at,
                    "cloud_run_execution": execution,
                    "record": report,
                }
                with self.assertRaises(AuthorityError):
                    _load_writer_attempts(
                        RawStore({key: (json.dumps(payload).encode(), 1)})
                    )


class BackupCommitMarkerTests(unittest.TestCase):
    def _store(self, *, bad_digest: bool = False, marker_only: bool = False) -> RawStore:
        stamp = "20260729T174600Z"
        evidence = {
            "evidence_commit_state": "awaiting_guard",
            "final_guarded_at": "2026-07-29T17:46:00+00:00",
            "elapsed_seconds": 960,
            "resource_usage": {"available": True},
            "backup_storage": {
                "objects": [
                    {
                        "key": f"backups/releases/{stamp}/{name}",
                        "generation": index + 1,
                    }
                    for index, name in enumerate(
                        ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
                    )
                ]
            },
        }
        evidence_key = f"evidence/backups/{stamp}.json"
        evidence_raw = canonical_json(evidence)
        marker = {
            "status": "committed",
            "backup_release": stamp,
            "evidence_key": evidence_key,
            "evidence_generation": 11,
            "evidence_sha256": "0" * 64
            if bad_digest
            else hashlib.sha256(evidence_raw).hexdigest(),
            "guarded_at": evidence["final_guarded_at"],
            "elapsed_seconds": evidence["elapsed_seconds"],
            "resource_usage": evidence["resource_usage"],
        }
        rows = {f"evidence/backup-commits/{stamp}.json": (canonical_json(marker), 12)}
        if not marker_only:
            rows[evidence_key] = (evidence_raw, 11)
            for index, name in enumerate(
                ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
            ):
                rows[f"backups/releases/{stamp}/{name}"] = (b"backup", index + 1)
        return RawStore(rows)

    def test_loads_only_marker_bound_canonical_evidence(self) -> None:
        backups = _load_backups(self._store())
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0]["_commit_valid"])

    def test_rejects_digest_mismatch(self) -> None:
        with self.assertRaises(AuthorityError):
            _load_backups(self._store(bad_digest=True))

    def test_rejects_orphaned_marker(self) -> None:
        with self.assertRaises(AuthorityError):
            _load_backups(self._store(marker_only=True))


if __name__ == "__main__":
    unittest.main()
