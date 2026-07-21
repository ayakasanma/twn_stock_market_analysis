import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts.ops.oci_pipeline import smoke_pages, sqlite_backup, validate_database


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

    def test_smoke_pages_rejects_small_manifest(self):
        with patch(
            "scripts.ops.oci_pipeline._fetch_json",
            return_value={"exported_stock_count": 1, "urls": []},
        ):
            with self.assertRaisesRegex(RuntimeError, "1,800"):
                smoke_pages("https://example.invalid", attempts=1)


if __name__ == "__main__":
    unittest.main()
