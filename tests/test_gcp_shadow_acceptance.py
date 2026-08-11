from __future__ import annotations

import hashlib
import json
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch

from scripts.ops.gcp_pipeline import AuthorityError, canonical_json
from scripts.ops.gcp_shadow_acceptance import (
    STAGE_POLICY,
    _backup_errors,
    _final_site_lineage,
    _load_backups,
    _load_writer_attempts,
    _merge_writer_runs,
    _resource_errors,
    _run_errors,
    evaluate_session,
)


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


class WriterResourcePolicyTests(unittest.TestCase):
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
        payload = {"schema_version": 1, "record": report}
        key = f"evidence/writer-attempts/{run_id}.json"
        store = RawStore({key: (json.dumps(payload).encode(), 1)})

        journal = _load_writer_attempts(store)
        merged = _merge_writer_runs([], journal)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["status"], "failed")
        self.assertEqual(merged[0]["target"], "2026-07-29")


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
