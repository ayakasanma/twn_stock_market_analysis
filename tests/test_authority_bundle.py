import hashlib
import io
import json
import sqlite3
import tarfile
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.ops.restore_authority_bundle import (
    BundleError,
    decompress_zstd,
    run_zstd_test,
    safe_extract_site,
    validate_bundle,
    validate_database,
    validate_site_skeleton,
)


class AuthorityBundleTest(unittest.TestCase):
    class _FakeZstdProcess:
        def __init__(self, payload: bytes):
            self.stdout = io.BytesIO(payload)
            self.killed = False

        def kill(self):
            self.killed = True

        def poll(self):
            return 0 if self.killed else None

        def wait(self):
            return 0

    def _write_bundle(self, root: Path) -> dict[str, str]:
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "git_sha": "a" * 40,
            "run_id": "123",
            "run_attempt": "1",
            "database_cache_key": "static-market-db-100-1",
            "site_cache_key": "static-pages-dist-99-1",
        }
        files = {
            "authority.json": json.dumps(payload).encode(),
            "chip_strategy.db.zst": b"database-transport",
            "site.tar.zst": b"site-transport",
        }
        for filename, content in files.items():
            (root / filename).write_bytes(content)
        sums = "".join(
            f"{hashlib.sha256(content).hexdigest()}  {filename}\n"
            for filename, content in files.items()
        )
        (root / "SHA256SUMS").write_text(sums, encoding="utf-8")
        return payload

    def test_bundle_requires_closed_hash_verified_production_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = self._write_bundle(root)
            self.assertEqual(validate_bundle(root), expected)

            (root / "site.tar.zst").write_bytes(b"tampered")
            with self.assertRaisesRegex(BundleError, "SHA-256 mismatch"):
                validate_bundle(root)

    def test_bundle_rejects_extra_members_and_nonproduction_cache_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_bundle(root)
            (root / "unexpected").write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(BundleError, "closed four-file"):
                validate_bundle(root)

            (root / "unexpected").unlink()
            metadata = json.loads((root / "authority.json").read_text(encoding="utf-8"))
            metadata["database_cache_key"] = "oci-shadow-market-db-1"
            authority = json.dumps(metadata).encode()
            (root / "authority.json").write_bytes(authority)
            rows = (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
            rows[0] = f"{hashlib.sha256(authority).hexdigest()}  authority.json"
            (root / "SHA256SUMS").write_text("\n".join(rows) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(BundleError, "production restore key"):
                validate_bundle(root)

    def test_site_tar_extracts_only_normal_regular_members(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "site.tar"
            with tarfile.open(archive, "w") as handle:
                for name, content in (
                    ("./index.html", b"index"),
                    ("./static-api/_manifest.json", b"{}"),
                ):
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    handle.addfile(member, io.BytesIO(content))
            destination = root / "dist"
            count, size = safe_extract_site(archive, destination)
            self.assertEqual(count, 2)
            self.assertEqual(size, 7)
            self.assertEqual((destination / "index.html").read_bytes(), b"index")

    def test_site_tar_rejects_traversal_and_links(self):
        for name, member_type in (("../escape", tarfile.REGTYPE), ("link", tarfile.SYMTYPE)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                archive = root / "site.tar"
                with tarfile.open(archive, "w") as handle:
                    member = tarfile.TarInfo(name)
                    member.type = member_type
                    if member_type == tarfile.SYMTYPE:
                        member.linkname = "/etc/passwd"
                    handle.addfile(member, io.BytesIO(b"") if member_type == tarfile.REGTYPE else None)
                with self.assertRaises(BundleError):
                    safe_extract_site(archive, root / "dist")
                self.assertFalse((root / "dist").exists())
                self.assertFalse((root / "escape").exists())

    def test_zstd_restore_enforces_uncompressed_size_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "payload.zst"
            source.write_bytes(b"placeholder")
            destination = root / "payload"
            fake = self._FakeZstdProcess(b"0123456789")
            with patch("scripts.ops.restore_authority_bundle.subprocess.Popen", return_value=fake):
                with self.assertRaisesRegex(BundleError, "exceeds its safety limit"):
                    decompress_zstd(source, destination, max_bytes=5)
            self.assertTrue(fake.killed)
            self.assertFalse(destination.exists())

    def test_zstd_test_reports_a_missing_binary_as_a_bundle_error(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "payload.zst"
            payload.write_bytes(b"placeholder")
            with patch(
                "scripts.ops.restore_authority_bundle.subprocess.run",
                side_effect=FileNotFoundError("zstd"),
            ):
                with self.assertRaisesRegex(BundleError, "zstd is required"):
                    run_zstd_test(payload)

    def test_database_and_site_skeleton_keep_minimum_bootstrap_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "chip_strategy.db"
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)")
                connection.execute(
                    "CREATE TABLE kline_technical (stock_id TEXT NOT NULL, date TEXT NOT NULL)"
                )
                connection.executemany(
                    "INSERT INTO stock_basic(stock_id) VALUES (?)",
                    ((f"T{index:04d}",) for index in range(1800)),
                )
                connection.execute(
                    "INSERT INTO kline_technical(stock_id,date) VALUES ('8358','2026-07-20')"
                )
                connection.commit()
            self.assertEqual(validate_database(database)["stock_count"], 1800)

            site = root / "dist"
            (site / "static-api").mkdir(parents=True)
            (site / "index.html").write_text("ok", encoding="utf-8")
            (site / "static-api" / "_manifest.json").write_text(
                json.dumps({"exported_stock_count": 1800, "count": 1, "urls": [{}]}),
                encoding="utf-8",
            )
            self.assertEqual(validate_site_skeleton(site)["manifest_url_count"], 1)


if __name__ == "__main__":
    unittest.main()
