from __future__ import annotations

import hashlib
import json
import unittest
from datetime import datetime, timezone
from typing import Any

from scripts.ops.gcp_pipeline import AuthorityError, canonical_json
from scripts.ops.gcp_shadow_acceptance import (
    STAGE_POLICY,
    _backup_errors,
    _load_backups,
    _load_writer_attempts,
    _merge_writer_runs,
    _resource_errors,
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
