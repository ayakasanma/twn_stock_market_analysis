import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.ops.audit_full_history_migration import audit


def write_database(path: Path, *, omit_old_kline: bool = False) -> None:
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
            INSERT INTO stock_segment_map VALUES('2330', 'semiconductor');
            """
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
            "kline_technical: 1 source primary keys disappeared",
            report["database"]["errors"],
        )
        self.assertEqual(len(report["site"]["missing_source_stock_data_urls"]), 4)


if __name__ == "__main__":
    unittest.main()
