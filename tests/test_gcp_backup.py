from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.ops.gcp_backup import (
    _format_precise_utc,
    _parse_sums,
    _prune_gcs_backups,
    _write_sums,
)
from scripts.ops.gcp_pipeline import AuthorityError, canonical_json


class RetentionStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[bytes, int]] = {}

    def add_json(self, key: str, value: dict[str, Any], generation: int) -> None:
        self.rows[key] = (canonical_json(value), generation)

    def list_objects(self, prefix: str) -> list[tuple[str, int]]:
        return sorted((key, row[1]) for key, row in self.rows.items() if key.startswith(prefix))

    def read_json(self, key: str) -> tuple[dict[str, Any], int]:
        import json

        raw, generation = self.rows[key]
        return json.loads(raw), generation

    def delete(self, key: str, *, if_generation_match: int | None = None) -> None:
        if self.rows[key][1] != if_generation_match:
            raise AssertionError("generation mismatch")
        del self.rows[key]


class BackupManifestTests(unittest.TestCase):
    def test_authority_snapshot_timestamp_keeps_subsecond_precision(self) -> None:
        value = datetime(2026, 8, 12, 1, 30, 20, 329214, tzinfo=timezone.utc)
        self.assertEqual(_format_precise_utc(value), "2026-08-12T01:30:20.329214Z")

    def test_closed_manifest_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "authority.json").write_bytes(b"authority")
            (root / "chip_strategy.db.zst").write_bytes(b"database")
            (root / "site.tar.zst").write_bytes(b"site")
            _write_sums(root)
            parsed = _parse_sums(root / "SHA256SUMS")
            self.assertEqual(
                set(parsed), {"authority.json", "chip_strategy.db.zst", "site.tar.zst"}
            )

    def test_manifest_rejects_extra_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sums = Path(temporary) / "SHA256SUMS"
            sums.write_text(f"{'0' * 64}  unexpected.json\n", encoding="utf-8")
            with self.assertRaises(AuthorityError):
                _parse_sums(sums)

    def test_retention_keeps_latest_backup_per_target(self) -> None:
        store = RetentionStore()
        stamps = (
            ("20260729T010000Z", "2026-07-28"),
            ("20260729T020000Z", "2026-07-28"),
            ("20260730T010000Z", "2026-07-29"),
        )
        for offset, (stamp, target) in enumerate(stamps, 1):
            evidence_key = f"evidence/backups/{stamp}.json"
            store.add_json(
                f"evidence/backup-commits/{stamp}.json",
                {
                    "status": "committed",
                    "backup_release": stamp,
                    "evidence_key": evidence_key,
                },
                offset,
            )
            store.add_json(evidence_key, {"authority_target_date": target}, offset + 10)
            for index, name in enumerate(
                ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
            ):
                store.rows[f"backups/releases/{stamp}/{name}"] = (b"backup", 100 + offset * 10 + index)

        result = _prune_gcs_backups(store, current_stamp="20260730T010000Z")
        self.assertEqual(result["deleted_object_count"], 4)
        self.assertFalse(
            any(key.startswith("backups/releases/20260729T010000Z/") for key in store.rows)
        )
        self.assertTrue(
            any(key.startswith("backups/releases/20260729T020000Z/") for key in store.rows)
        )


if __name__ == "__main__":
    unittest.main()
