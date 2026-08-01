import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.ops.reconcile_history import ReconciliationError, reconcile


def write_database(
    path: Path,
    *,
    historical_rows: list[tuple[str, str, float]],
    current_rows: list[tuple[str, str]],
    without_primary_key: bool = False,
) -> None:
    connection = sqlite3.connect(path)
    try:
        if without_primary_key:
            connection.execute("CREATE TABLE facts(value TEXT)")
            connection.execute("INSERT INTO facts VALUES('source')")
        else:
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
            connection.executemany(
                "INSERT INTO kline_technical VALUES(?, ?, ?)", historical_rows
            )
            connection.executemany(
                "INSERT INTO stock_segment_map VALUES(?, ?)", current_rows
            )
        connection.commit()
    finally:
        connection.close()


class ReconcileHistoryTests(unittest.TestCase):
    def test_inserts_only_missing_history_and_keeps_candidate_conflicts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.db"
            candidate = root / "candidate.db"
            write_database(
                source,
                historical_rows=[
                    ("2026-07-30", "0056", 35.0),
                    ("2026-07-31", "0056", 36.0),
                ],
                current_rows=[("2330", "legacy")],
            )
            write_database(
                candidate,
                historical_rows=[
                    ("2026-07-31", "0056", 99.0),
                    ("2026-08-01", "0056", 37.0),
                ],
                current_rows=[("2330", "current")],
            )

            report = reconcile(source, candidate)
            with closing(sqlite3.connect(candidate)) as connection:
                rows = connection.execute(
                    "SELECT date, close FROM kline_technical ORDER BY date"
                ).fetchall()
                segments = connection.execute(
                    "SELECT stock_id, segment_id FROM stock_segment_map ORDER BY 1, 2"
                ).fetchall()

        self.assertEqual(report["status"], "success")
        self.assertEqual(report["historical_rows_inserted"], 1)
        self.assertEqual(report["historical_missing_after"], 0)
        self.assertEqual(report["rebuilt_source_keys_not_imported"], 1)
        self.assertEqual(
            rows,
            [("2026-07-30", 35.0), ("2026-07-31", 99.0), ("2026-08-01", 37.0)],
        )
        self.assertEqual(segments, [("2330", "current")])

    def test_rolls_back_all_tables_when_later_table_is_ambiguous(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.db"
            candidate = root / "candidate.db"
            write_database(
                source,
                historical_rows=[],
                current_rows=[],
                without_primary_key=True,
            )
            write_database(
                candidate,
                historical_rows=[],
                current_rows=[],
                without_primary_key=True,
            )

            with self.assertRaises(ReconciliationError):
                reconcile(source, candidate)

    def test_rejects_source_and_candidate_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "database.db"
            write_database(database, historical_rows=[], current_rows=[])

            with self.assertRaises(ReconciliationError):
                reconcile(database, database)


if __name__ == "__main__":
    unittest.main()
