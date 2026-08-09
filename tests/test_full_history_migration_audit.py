import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.ops.audit_full_history_migration import audit


def write_database(
    path: Path,
    *,
    omit_old_kline: bool = False,
    omit_segment: bool = False,
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE kline_technical(
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              close REAL,
              PRIMARY KEY(date, stock_id)
            );
            CREATE TABLE stock_segment_map(
              stock_id TEXT NOT NULL,
              segment_id TEXT NOT NULL,
              PRIMARY KEY(stock_id, segment_id)
            );
            """
        )
        if not omit_segment:
            connection.execute(
                "INSERT INTO stock_segment_map VALUES('2330', 'semiconductor')"
            )
        if not omit_old_kline:
            connection.execute(
                "INSERT INTO kline_technical VALUES('2026-07-20', '0056', 35.0)"
            )
        connection.execute(
            "INSERT INTO kline_technical VALUES('2026-07-30', '0056', 38.0)"
        )
        connection.commit()
    finally:
        connection.close()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def source_archive_binding(source_db: Path) -> dict:
    names = ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
    return {
        "status": "verified",
        "kind": "portable-production-authority",
        "source_database_sha256": file_sha256(source_db),
        "objects": [
            {
                "key": f"bootstrap/preloaded/{name}",
                "generation": index + 1,
                "sha256": f"{index + 1:064x}",
                "size": index + 1,
            }
            for index, name in enumerate(names)
        ],
    }


def hosted_checkpoint_binding(source_db: Path) -> dict:
    names = ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
    prefix = "bootstrap/hosted-checkpoints/30706977380-1"
    return {
        "status": "verified",
        "kind": "hosted-production-authority-checkpoint",
        "prefix": prefix,
        "source_database_sha256": file_sha256(source_db),
        "objects": [
            {
                "key": f"{prefix}/{name}",
                "generation": index + 11,
                "sha256": f"{index + 11:064x}",
                "size": index + 11,
            }
            for index, name in enumerate(names)
        ],
    }


def write_site(path: Path, *, include_0056: bool) -> None:
    static = path / "static-api"
    static.mkdir(parents=True)
    entries = []
    if include_0056:
        for timeframe, limit in (("D", 360), ("W", 200), ("M", 120)):
            url = f"/api/stocks/0056/kline?limit={limit}&tf={timeframe}"
            filename = f"0056-{timeframe}.json"
            (static / filename).write_text('{"count":1}', encoding="utf-8")
            entries.append({"url": url, "file": filename, "source": "computed"})
        (static / "0056-analysis.json").write_text('{"stock_id":"0056"}', encoding="utf-8")
        entries.append(
            {
                "url": "/api/stocks/0056/analysis",
                "file": "0056-analysis.json",
                "source": "computed",
            }
        )
    (static / "_manifest.json").write_text(
        json.dumps({"urls": entries}),
        encoding="utf-8",
    )


class FullHistoryMigrationAuditTests(unittest.TestCase):
    def test_append_only_history_and_prior_stock_assets_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_db = root / "source.db"
            candidate_db = root / "candidate.db"
            write_database(source_db, omit_old_kline=True)
            write_database(candidate_db)
            source_site = root / "source-site"
            candidate_site = root / "candidate-site"
            write_site(source_site, include_0056=True)
            write_site(candidate_site, include_0056=True)

            report = audit(source_db, candidate_db, source_site, candidate_site)

        self.assertEqual(report["status"], "success")
        self.assertEqual(report["database"]["errors"], [])
        self.assertEqual(report["site"]["missing_source_stock_data_urls"], [])
        kline = next(
            row
            for row in report["database"]["tables"]
            if row["table"] == "kline_technical"
        )
        self.assertEqual(kline["source_temporal_value_count"], 1)
        self.assertEqual(kline["candidate_temporal_value_count"], 2)
        self.assertEqual(kline["missing_source_temporal_values"], 0)
        self.assertEqual(
            report["database"]["historical_missing_source_temporal_value_count"],
            0,
        )

    def test_missing_historical_key_and_prior_stock_assets_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_db = root / "source.db"
            candidate_db = root / "candidate.db"
            write_database(source_db)
            write_database(candidate_db, omit_old_kline=True)
            source_site = root / "source-site"
            candidate_site = root / "candidate-site"
            write_site(source_site, include_0056=True)
            write_site(candidate_site, include_0056=False)

            report = audit(source_db, candidate_db, source_site, candidate_site)

        self.assertEqual(report["status"], "failed")
        self.assertIn(
            "kline_technical: 1 source primary keys are absent from both "
            "the candidate and a verified source authority archive",
            report["database"]["errors"],
        )
        kline = next(
            row
            for row in report["database"]["tables"]
            if row["table"] == "kline_technical"
        )
        self.assertEqual(kline["missing_source_temporal_values"], 1)
        self.assertEqual(
            kline["missing_source_temporal_value_samples"], ["2026-07-20"]
        )
        self.assertEqual(len(report["site"]["missing_source_stock_data_urls"]), 4)

    def test_rebuilt_cache_key_requires_verified_source_authority_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_db = root / "source.db"
            candidate_db = root / "candidate.db"
            write_database(source_db)
            write_database(candidate_db, omit_segment=True)
            source_site = root / "source-site"
            candidate_site = root / "candidate-site"
            write_site(source_site, include_0056=True)
            write_site(candidate_site, include_0056=True)

            without_archive = audit(
                source_db, candidate_db, source_site, candidate_site
            )
            with_archive = audit(
                source_db,
                candidate_db,
                source_site,
                candidate_site,
                source_archive=source_archive_binding(source_db),
            )

        self.assertEqual(without_archive["status"], "failed")
        self.assertEqual(with_archive["status"], "success")
        segment = next(
            row
            for row in with_archive["database"]["tables"]
            if row["table"] == "stock_segment_map"
        )
        self.assertEqual(
            segment["preservation_location"],
            "verified_source_authority_archive",
        )

    def test_rebuilt_cache_key_accepts_verified_hosted_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_db = root / "source.db"
            candidate_db = root / "candidate.db"
            write_database(source_db)
            write_database(candidate_db, omit_segment=True)
            source_site = root / "source-site"
            candidate_site = root / "candidate-site"
            write_site(source_site, include_0056=True)
            write_site(candidate_site, include_0056=True)

            report = audit(
                source_db,
                candidate_db,
                source_site,
                candidate_site,
                source_archive=hosted_checkpoint_binding(source_db),
            )

        self.assertEqual(report["status"], "success")
        self.assertEqual(
            report["source_archive"]["kind"],
            "hosted-production-authority-checkpoint",
        )

    def test_authority_pointer_binds_candidate_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_db = root / "source.db"
            candidate_db = root / "candidate.db"
            write_database(source_db)
            write_database(candidate_db)
            source_site = root / "source-site"
            candidate_site = root / "candidate-site"
            write_site(source_site, include_0056=True)
            write_site(candidate_site, include_0056=True)
            manifest = candidate_site / "static-api" / "_manifest.json"
            pointer = {
                "release_id": "20260730T233417Z-full-5a38ee55",
                "expected_session": "2026-07-30",
                "manifest_sha256": file_sha256(manifest),
                "artifacts": {
                    "database": {"sha256": "a" * 64},
                    "site": {"sha256": "b" * 64},
                },
            }

            report = audit(
                source_db,
                candidate_db,
                source_site,
                candidate_site,
                authority_pointer=pointer,
                authority_pointer_generation=7,
            )

        self.assertEqual(report["status"], "success")
        self.assertEqual(report["schema_version"], 2)
        self.assertEqual(report["authority"]["pointer_generation"], 7)


if __name__ == "__main__":
    unittest.main()
