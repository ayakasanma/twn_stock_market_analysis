import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import call, patch

from scripts.ops.oci_bootstrap_contract import (
    fsync_promoted_authorities,
    site_authority_deployment_kinds,
    site_authority_target,
    validate_bootstrap_authority,
    validate_database_manifest_contract,
)
from scripts.ops.oci_secure_data_dirs import (
    bootstrap_marker_status,
    ensure_relative_directory,
    mark_bootstrap_complete,
    scavenge_bootstrap_releases,
)


ROOT = Path(__file__).resolve().parents[1]


def build_database(
    path: Path,
    *,
    stock_count: int = 1800,
    target: str = "2026-07-24",
    target_kline_count: int | None = None,
    include_required_kline: bool = True,
) -> list[str]:
    if stock_count < 1:
        raise ValueError("stock_count must include required stock 8358")
    stock_ids = ["8358", *(str(1000 + index) for index in range(stock_count - 1))]
    selected = stock_ids[: target_kline_count if target_kline_count is not None else stock_count]
    if not include_required_kline:
        selected = [stock_id for stock_id in selected if stock_id != "8358"]
    with closing(sqlite3.connect(path)) as connection:
        with connection:
            connection.executescript(
                """
                CREATE TABLE stock_basic(stock_id TEXT PRIMARY KEY);
                CREATE TABLE kline_technical(
                    stock_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL
                );
                """
            )
            connection.executemany(
                "INSERT INTO stock_basic(stock_id) VALUES (?)",
                ((stock_id,) for stock_id in stock_ids),
            )
            connection.executemany(
                "INSERT INTO kline_technical VALUES (?, ?, 10, 12, 9, 11, 100)",
                ((stock_id, target) for stock_id in selected),
            )
    return stock_ids


class OciBootstrapContractTests(unittest.TestCase):
    def test_direct_script_entrypoint_can_import_repo_modules_outside_repo_cwd(self):
        script = ROOT / "scripts" / "ops" / "oci_bootstrap_contract.py"
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(script), "--help"],
                cwd=directory,
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_database_must_cover_the_site_authority_target(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database)
            report = validate_database_manifest_contract(
                database,
                {"production_freshness": {"target_date": "2026-07-24"}},
            )

        self.assertEqual(report["site_authority_target"], "2026-07-24")
        self.assertEqual(report["four_digit_stock_count"], 1800)
        self.assertEqual(report["target_kline_stock_count"], 1800)
        self.assertGreater(report["required_stock_kline_count"], 0)

    def test_database_rejects_an_incomplete_four_digit_universe(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database, stock_count=1799)
            with self.assertRaisesRegex(RuntimeError, "only 1799 four-digit stocks"):
                validate_database_manifest_contract(
                    database,
                    {"production_freshness": {"target_date": "2026-07-24"}},
                )

    def test_database_rejects_missing_required_stock_kline(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database, include_required_kline=False)
            with self.assertRaisesRegex(RuntimeError, "no valid 8358 K-line"):
                validate_database_manifest_contract(
                    database,
                    {"production_freshness": {"target_date": "2026-07-24"}},
                )

    def test_database_rejects_required_stock_that_exists_only_before_target(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database, stock_count=1801, target_kline_count=1801)
            with closing(sqlite3.connect(database)) as connection:
                with connection:
                    connection.execute(
                        "UPDATE kline_technical SET date='2026-07-23' WHERE stock_id='8358'"
                    )
            with self.assertRaisesRegex(RuntimeError, "8358 K-line for site target 2026-07-24"):
                validate_database_manifest_contract(
                    database,
                    {"production_freshness": {"target_date": "2026-07-24"}},
                )

    def test_database_rejects_incomplete_target_session(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database, target_kline_count=1799)
            with self.assertRaisesRegex(RuntimeError, "only 1799 valid K-lines"):
                validate_database_manifest_contract(
                    database,
                    {"production_freshness": {"target_date": "2026-07-24"}},
                )

    def test_independently_restored_site_cannot_be_newer_than_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "market.db"
            build_database(database, target="2026-07-24")
            with self.assertRaisesRegex(RuntimeError, "site target 2026-07-25"):
                validate_database_manifest_contract(
                    database,
                    {"production_freshness": {"target_date": "2026-07-25"}},
                )

    def test_newest_incremental_target_is_the_authority(self):
        manifest = {
            "production_freshness": {"target_date": "2026-07-23"},
            "incremental_updates": {
                "kline": {"as_of": "2026-07-24"},
                "etf": {"target_date": "2026-07-22"},
            },
        }
        self.assertEqual(site_authority_target(manifest), "2026-07-24")
        self.assertEqual(site_authority_deployment_kinds(manifest, "2026-07-24"), ("kline",))

    def test_each_incremental_contract_at_the_newest_target_is_required(self):
        manifest = {
            "production_freshness": {"target_date": "2026-07-23"},
            "incremental_updates": {
                "kline": {"as_of": "2026-07-24"},
                "etf": {"as_of": "2026-07-24"},
            },
        }
        target = site_authority_target(manifest)
        self.assertEqual(site_authority_deployment_kinds(manifest, target), ("kline", "etf"))

    def test_bootstrap_revalidates_site_with_target_and_effective_kinds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "market.db"
            site = root / "site"
            (site / "static-api").mkdir(parents=True)
            build_database(database)
            (site / "static-api" / "_manifest.json").write_text(
                """{
                  "production_freshness": {"ok": true, "target_date": "2026-07-23"},
                  "incremental_updates": {
                    "kline": {"as_of": "2026-07-24"},
                    "etf": {"as_of": "2026-07-24"}
                  }
                }""",
                encoding="utf-8",
            )
            with patch(
                "scripts.ops.oci_bootstrap_contract.validate_database"
            ), patch(
                "scripts.ops.oci_bootstrap_contract.validate_site_directory",
                return_value={"ok": True},
            ) as validate_site:
                report = validate_bootstrap_authority(database, site)

        self.assertEqual(report["site"]["authority_kinds"], ["kline", "etf"])
        self.assertEqual(
            validate_site.call_args_list,
            [
                call(site, expected_session=None, deployment_kind="rollback"),
                call(site, expected_session="2026-07-24", deployment_kind="kline", allow_legacy_strategy_families=True),
                call(site, expected_session="2026-07-24", deployment_kind="etf", allow_legacy_strategy_families=True),
            ],
        )

    def test_bootstrap_rejects_a_site_without_a_successful_base_freshness_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "market.db"
            site = root / "site"
            (site / "static-api").mkdir(parents=True)
            build_database(database)
            (site / "static-api" / "_manifest.json").write_text(
                json.dumps(
                    {
                        "production_freshness": {
                            "ok": False,
                            "target_date": "2026-07-24",
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "scripts.ops.oci_bootstrap_contract.validate_database"
            ), patch(
                "scripts.ops.oci_bootstrap_contract.validate_site_directory",
                return_value={"ok": True},
            ):
                with self.assertRaisesRegex(RuntimeError, "successful production freshness"):
                    validate_bootstrap_authority(database, site)

    def test_malformed_manifest_target_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "strict ISO date"):
            site_authority_target(
                {
                    "production_freshness": {"target_date": "2026-7-24"},
                    "incremental_updates": {},
                }
            )
        with self.assertRaisesRegex(RuntimeError, "incremental_updates is not an object"):
            site_authority_target(
                {
                    "production_freshness": {"target_date": "2026-07-24"},
                    "incremental_updates": [],
                }
            )
        with self.assertRaisesRegex(RuntimeError, "production_freshness is not an object"):
            site_authority_target(
                {"production_freshness": [], "incremental_updates": {}}
            )

    def test_bootstrap_checks_linked_contract_before_and_after_promotion(self):
        helper = (ROOT / "ops" / "oci" / "bin" / "bootstrap-authorities.sh").read_text(
            encoding="utf-8"
        )
        validator = "oci_bootstrap_contract.py"
        self.assertEqual(helper.count(validator), 2)
        first = helper.index(validator)
        second = helper.index(validator, first + 1)
        self.assertLess(first, helper.index("PROMOTION_STARTED=true"))
        self.assertGreater(second, helper.index("PROMOTION_COMMITTED=true"))
        self.assertLess(second, helper.index("flock -u 9", second))
        self.assertLess(helper.index("flock 9"), first)

    def test_promoted_authority_is_fsynced_before_completion_marker(self):
        helper = (ROOT / "ops" / "oci" / "bin" / "bootstrap-authorities.sh").read_text(
            encoding="utf-8"
        )
        fsync_gate = helper.index("--fsync-promoted")
        self.assertEqual(helper.count("--fsync-promoted"), 1)
        self.assertGreater(fsync_gate, helper.index("PROMOTION_COMMITTED=true"))
        self.assertGreater(fsync_gate, helper.index("oci_pipeline.py verify --required-stage none"))
        self.assertLess(fsync_gate, helper.index("mark-bootstrap-complete"))

    @unittest.skipUnless(os.name == "posix", "dirfd O_NOFOLLOW is a Linux host contract")
    def test_secure_directory_creation_cannot_escape_through_existing_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "volume"
            outside = Path(directory) / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "state").symlink_to(outside, target_is_directory=True)
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                with self.assertRaises(OSError):
                    ensure_relative_directory(
                        root_fd,
                        "state/service-home/.config",
                        uid=os.getuid(),
                        gid=os.getgid(),
                        mode=0o750,
                    )
            finally:
                os.close(root_fd)
            self.assertFalse((outside / "service-home").exists())

    def test_bootstrap_uses_dirfd_helper_before_reusable_volume_mutations(self):
        helper = (ROOT / "ops" / "oci" / "bin" / "bootstrap-authorities.sh").read_text(
            encoding="utf-8"
        )
        layout = helper.index("prepare-bootstrap-layout")
        self.assertLess(layout, helper.index('rm -rf -- "${stale_snapshot}"'))
        self.assertIn("create-bootstrap-release", helper)
        self.assertIn("scavenge-bootstrap-releases", helper)
        self.assertIn('LOCK="${ROOT}/locks/pipeline.lock"', helper)
        self.assertIn('BOOTSTRAP_LOCK_DIR="/run/twn-stock-bootstrap"', helper)
        self.assertNotIn('install -d -o twnstock -g twnstock -m 0750 "${DB_RELEASE}"', helper)

    @unittest.skipUnless(os.name == "posix", "bootstrap release scavenging requires POSIX")
    def test_scavenger_removes_only_unreferenced_bootstrap_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path in (
                root / "db" / "releases",
                root / "site" / "releases",
                root / "bootstrap-sealed",
            ):
                path.mkdir(parents=True, exist_ok=True)
            current = "bootstrap-20260728T010000Z-10"
            stale = "bootstrap-20260728T020000Z-11"
            outside = root / "outside"
            outside.mkdir()
            (outside / "keep").write_text("safe", encoding="utf-8")
            (root / "db" / "releases" / current).mkdir()
            (root / "site" / "releases" / current / "dist").mkdir(parents=True)
            (root / "db" / "releases" / stale).symlink_to(outside, target_is_directory=True)
            (root / "site" / "releases" / stale / "dist").mkdir(parents=True)
            (root / "db" / "current").symlink_to(f"releases/{current}")
            (root / "site" / "current").symlink_to(f"releases/{current}/dist")

            report = scavenge_bootstrap_releases(root)

            self.assertEqual(
                set(report["removed"]),
                {f"db/releases/{stale}", f"site/releases/{stale}"},
            )
            self.assertTrue((root / "db" / "releases" / current).is_dir())
            self.assertTrue((root / "site" / "releases" / current / "dist").is_dir())
            self.assertEqual((outside / "keep").read_text(encoding="utf-8"), "safe")
            self.assertEqual(list((root / "bootstrap-sealed").iterdir()), [])

    @unittest.skipUnless(os.name == "posix", "bootstrap marker dirfd contract requires POSIX")
    def test_bootstrap_marker_never_follows_twnstock_state_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "volume"
            state = root / "state"
            state.mkdir(parents=True)
            outside = Path(directory) / "outside"
            outside.write_text("do-not-touch", encoding="utf-8")
            (state / "bootstrap-complete").symlink_to(outside)

            with self.assertRaisesRegex(RuntimeError, "marker identity"):
                bootstrap_marker_status(root)
            with self.assertRaises(FileExistsError):
                mark_bootstrap_complete(root)
            self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch")

    @unittest.skipUnless(os.name == "posix", "directory fsync is a Linux durability contract")
    def test_fsync_promoted_authorities_flushes_release_and_link_parent_dirs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "db" / "releases" / "bootstrap-1" / "chip_strategy.db"
            site = root / "site" / "releases" / "bootstrap-1" / "dist"
            database.parent.mkdir(parents=True)
            site.mkdir(parents=True)
            database.write_bytes(b"sqlite")
            (site / "index.html").write_text("ok", encoding="utf-8")
            (site / "static-api").mkdir()
            (site / "static-api" / "asset.json").write_text("{}", encoding="utf-8")

            report = fsync_promoted_authorities(database, site)

        self.assertEqual(report["database_files_fsynced"], 1)
        self.assertEqual(report["site_files_fsynced"], 2)
        self.assertGreaterEqual(report["directories_fsynced"], 8)


class OciCloudInitVolumeSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = (
            ROOT / "ops" / "oci" / "terraform" / "cloud-init.yaml.tftpl"
        ).read_text(encoding="utf-8")

    def test_format_requires_unambiguous_empty_and_all_zero_volume(self):
        template = self.template
        self.assertNotIn("if ! blkid", template)
        self.assertEqual(template.count("mkfs.ext4"), 1)
        for required in (
            "blkid -p -o export",
            "wipefs --noheadings --output TYPE,OFFSET",
            "blockdev --getsize64",
            'cmp --silent --bytes="$${DEVICE_BYTES}"',
            '"$${FS_TYPE}" != ext4',
            '"$${FS_LABEL}" != "$${DATA_LABEL}"',
            "blkid data-volume probe failed ambiguously",
        ):
            self.assertIn(required, template)
        self.assertLess(template.index("wipefs --noheadings"), template.index("cmp --silent"))
        self.assertLess(template.index("cmp --silent"), template.index("mkfs.ext4"))

    def test_existing_volume_requires_uuid_bound_sentinel(self):
        template = self.template
        for required in (
            'SENTINEL_CONTENT="filesystem_uuid=$${UUID}',
            "filesystem_label=$${DATA_LABEL}",
            'test -f "$${SENTINEL}"',
            'test ! -L "$${SENTINEL}"',
            'twnstock:twnstock:640',
            'cat "$${SENTINEL}"',
            "existing data-volume sentinel does not match its UUID/label",
            'findmnt -rn -o UUID --target "$${DATA_ROOT}"',
        ):
            self.assertIn(required, template)
        self.assertLess(template.index("FS_TYPE="), template.index('mount -t ext4'))
        self.assertLess(template.index('mount -t ext4'), template.index("SENTINEL_CONTENT="))
        self.assertLess(template.index("SENTINEL_CONTENT="), template.index("FSTAB_LINE="))

    def test_reused_volume_directories_and_swap_never_follow_symlinks(self):
        template = self.template
        for required in (
            "O_DIRECTORY | os.O_NOFOLLOW",
            "os.mkdir(part, 0o755, dir_fd=current_fd)",
            "os.open(part, directory_flags, dir_fd=current_fd)",
            "persistent swapfile is not a single-link regular file",
            "os.posix_fallocate",
            'f"/proc/self/fd/{descriptor}"',
            '("locks", 0o750, 0, group)',
            'for name in ("pipeline.lock", "backup.lock")',
            "persistent lock is not a single-link regular file",
        ):
            self.assertIn(required, template)
        self.assertNotIn('install -d -o twnstock -g twnstock \\\n        "$${DATA_ROOT}', template)

    def test_embedded_cloud_init_python_blocks_compile(self):
        content = self.template.split("    content: |\n", 1)[1].split("\nruncmd:\n", 1)[0]
        rendered = textwrap.dedent(content).replace("$${", "${")
        rendered = rendered.replace("${repository_url}", "git@github.com:owner/repo.git")
        python_blocks = re.findall(r"<<'PY'\n(.*?)\nPY", rendered, flags=re.DOTALL)
        self.assertGreaterEqual(len(python_blocks), 2)
        for index, block in enumerate(python_blocks):
            compile(block, f"cloud-init-python-{index}", "exec")

    @unittest.skipUnless(shutil.which("bash"), "bash is required for embedded script syntax")
    def test_rendered_bootstrap_script_has_valid_bash_syntax(self):
        content = self.template.split("    content: |\n", 1)[1].split("\nruncmd:\n", 1)[0]
        rendered = textwrap.dedent(content).replace("$${", "${")
        rendered = rendered.replace("${repository_url}", "git@github.com:owner/repo.git")
        result = subprocess.run(
            [shutil.which("bash") or "bash", "-n"],
            input=rendered,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
