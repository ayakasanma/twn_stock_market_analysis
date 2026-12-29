#!/usr/bin/env python3
"""Restore a portable production authority bundle into bootstrap staging.

The bundle is transport evidence, not an authority by itself.  This helper
checks its closed file set, hashes, provenance metadata, zstd streams, SQLite
health, and tar members before writing an unprivileged runner workspace.  The
root bootstrap helper still applies the full database/site contract before any
authority symlink or timer can advance.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO


BUNDLE_FILES = {
    "SHA256SUMS",
    "authority.json",
    "chip_strategy.db.zst",
    "site.tar.zst",
}
HASHED_FILES = {
    "authority.json",
    "chip_strategy.db.zst",
    "site.tar.zst",
}
SHA256_LINE = re.compile(r"^([0-9a-f]{64})  ([A-Za-z0-9_.-]+)$")
GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
RUN_NUMBER = re.compile(r"^[1-9][0-9]*$")
MAX_SITE_FILES = 20_000
MAX_SITE_BYTES = 4 * 1024 * 1024 * 1024
MAX_DATABASE_BYTES = 8 * 1024 * 1024 * 1024
MAX_SITE_TAR_BYTES = 4 * 1024 * 1024 * 1024


class BundleError(RuntimeError):
    """Raised when a transport bundle is not safe to restore."""


def _reject_nonstandard_json_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def _loads_strict_json(raw: str) -> object:
    return json.loads(raw, parse_constant=_reject_nonstandard_json_constant)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256s(path: Path) -> dict[str, str]:
    records: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise BundleError("SHA256SUMS is unreadable UTF-8") from exc
    for number, line in enumerate(lines, 1):
        match = SHA256_LINE.fullmatch(line)
        if not match:
            raise BundleError(f"invalid SHA256SUMS record at line {number}")
        digest, filename = match.groups()
        if filename in records:
            raise BundleError(f"duplicate SHA256SUMS record for {filename}")
        records[filename] = digest
    if set(records) != HASHED_FILES:
        raise BundleError("SHA256SUMS must cover exactly the three authority payloads")
    return records


def validate_authority_metadata(path: Path) -> dict[str, str]:
    try:
        payload = _loads_strict_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise BundleError("authority.json is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise BundleError("authority.json must be an object")
    required = {
        "created_at",
        "git_sha",
        "run_id",
        "run_attempt",
        "database_cache_key",
        "site_cache_key",
    }
    if not required.issubset(payload):
        raise BundleError("authority.json is missing required provenance fields")
    values = {key: str(payload[key]) for key in required}
    if not GIT_SHA.fullmatch(values["git_sha"]):
        raise BundleError("authority git_sha must be a full lowercase commit SHA")
    if not RUN_NUMBER.fullmatch(values["run_id"]) or not RUN_NUMBER.fullmatch(
        values["run_attempt"]
    ):
        raise BundleError("authority run identifiers must be positive integers")
    if not values["database_cache_key"].startswith("static-market-db-"):
        raise BundleError("authority database cache is not a production restore key")
    if not values["site_cache_key"].startswith("static-pages-dist-"):
        raise BundleError("authority site cache is not a production restore key")
    try:
        created_at = datetime.fromisoformat(values["created_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise BundleError("authority created_at is invalid") from exc
    if created_at.tzinfo is None:
        raise BundleError("authority created_at must include a timezone")
    if created_at.astimezone(timezone.utc) > datetime.now(timezone.utc):
        raise BundleError("authority created_at may not be in the future")
    return values


def validate_bundle(bundle: Path) -> dict[str, str]:
    if bundle.is_symlink() or not bundle.is_dir():
        raise BundleError("bundle root must be a real directory")
    entries = {entry.name for entry in bundle.iterdir()}
    if entries != BUNDLE_FILES:
        raise BundleError("bundle must contain only the closed four-file contract")
    for filename in BUNDLE_FILES:
        path = bundle / filename
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
            raise BundleError(f"bundle member {filename} must be a nonempty regular file")
    hashes = parse_sha256s(bundle / "SHA256SUMS")
    for filename, expected in hashes.items():
        if sha256_file(bundle / filename) != expected:
            raise BundleError(f"SHA-256 mismatch for {filename}")
    return validate_authority_metadata(bundle / "authority.json")


def run_zstd_test(path: Path) -> None:
    try:
        subprocess.run(
            ["zstd", "-q", "-t", str(path)],
            check=True,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise BundleError("zstd is required to restore the authority bundle") from exc
    except subprocess.CalledProcessError as exc:
        raise BundleError(f"invalid zstd stream: {path.name}") from exc


def decompress_zstd(source: Path, destination: Path, *, max_bytes: int) -> int:
    process: subprocess.Popen[bytes] | None = None
    total = 0
    try:
        with destination.open("xb") as output:
            process = subprocess.Popen(
                ["zstd", "-q", "-d", "-c", str(source)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            if process.stdout is None:
                raise BundleError("zstd decompressor did not expose a stream")
            with process.stdout:
                for chunk in iter(lambda: process.stdout.read(1024 * 1024), b""):
                    total += len(chunk)
                    if total > max_bytes:
                        process.kill()
                        raise BundleError(f"decompressed {source.name} exceeds its safety limit")
                    output.write(chunk)
            if process.wait() != 0:
                raise BundleError(f"failed to decompress {source.name}")
    except FileNotFoundError as exc:
        raise BundleError("zstd is required to restore the authority bundle") from exc
    except Exception:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        destination.unlink(missing_ok=True)
        raise
    return total


def normalized_tar_path(name: str) -> PurePosixPath | None:
    if "\x00" in name or "\\" in name or name.startswith("/"):
        raise BundleError("site archive contains an absolute or NUL path")
    while name.startswith("./"):
        name = name[2:]
    if name in {"", "."}:
        return None
    path = PurePosixPath(name)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise BundleError("site archive path escapes or is not normalized")
    return path


def copy_member(source: BinaryIO, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output:
        shutil.copyfileobj(source, output, length=1024 * 1024)


def safe_extract_site(archive: Path, destination: Path) -> tuple[int, int]:
    if destination.exists() or destination.is_symlink():
        raise BundleError("site restore destination must not already exist")
    destination.mkdir(mode=0o700)
    seen: set[PurePosixPath] = set()
    file_count = 0
    total_bytes = 0
    try:
        with tarfile.open(archive, mode="r:") as handle:
            for member in handle:
                relative = normalized_tar_path(member.name)
                if relative is None:
                    if member.isdir():
                        continue
                    raise BundleError("site archive root member must be a directory")
                if relative in seen:
                    raise BundleError(f"duplicate site archive member: {relative}")
                seen.add(relative)
                target = destination.joinpath(*relative.parts)
                if member.isdir():
                    if target.is_symlink():
                        raise BundleError(f"site archive directory collides with symlink: {relative}")
                    if target.exists():
                        if not target.is_dir():
                            raise BundleError(f"site archive directory collides with file: {relative}")
                        continue
                    target.mkdir(parents=True, exist_ok=False)
                    continue
                if not member.isfile():
                    raise BundleError("site archive may contain only regular files/directories")
                if target.exists() or target.is_symlink():
                    raise BundleError(f"site archive file collides with existing path: {relative}")
                file_count += 1
                total_bytes += int(member.size)
                if file_count > MAX_SITE_FILES or total_bytes > MAX_SITE_BYTES:
                    raise BundleError("site archive exceeds the Pages bootstrap safety budget")
                source = handle.extractfile(member)
                if source is None:
                    raise BundleError(f"site archive member is unreadable: {relative}")
                with source:
                    copy_member(source, target)
        if file_count <= 0:
            raise BundleError("site archive contains no files")
        return file_count, total_bytes
    except BundleError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    except (tarfile.TarError, OSError) as exc:
        shutil.rmtree(destination, ignore_errors=True)
        raise BundleError(f"site archive extraction failed: {exc}") from exc
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def validate_database(path: Path) -> dict[str, int]:
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            quick_check = connection.execute("PRAGMA quick_check").fetchone()
            if not quick_check or quick_check[0] != "ok":
                raise BundleError("restored SQLite quick_check failed")
            stocks = int(connection.execute("SELECT COUNT(*) FROM stock_basic").fetchone()[0])
            required_bars = int(
                connection.execute(
                    "SELECT COUNT(*) FROM kline_technical WHERE stock_id='8358'"
                ).fetchone()[0]
            )
    except sqlite3.Error as exc:
        raise BundleError("restored SQLite is unreadable or lacks required tables") from exc
    if stocks < 1800 or required_bars <= 0:
        raise BundleError("restored SQLite fails the 1,800-stock/8358 bootstrap gate")
    return {"stock_count": stocks, "required_stock_bars": required_bars}


def validate_site_skeleton(site: Path) -> dict[str, int]:
    index = site / "index.html"
    manifest_path = site / "static-api" / "_manifest.json"
    if not index.is_file() or index.is_symlink():
        raise BundleError("restored site lacks a regular index.html")
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise BundleError("restored site lacks a regular static manifest")
    try:
        manifest = _loads_strict_json(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise BundleError("restored site manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise BundleError("restored site manifest must be an object")
    raw_exported = manifest.get("exported_stock_count")
    raw_count = manifest.get("count")
    if (
        isinstance(raw_exported, bool)
        or not isinstance(raw_exported, int)
        or isinstance(raw_count, bool)
        or not isinstance(raw_count, int)
    ):
        raise BundleError("restored site manifest counts are invalid")
    exported = raw_exported
    declared_count = raw_count
    urls = manifest.get("urls")
    if (
        exported < 1800
        or not isinstance(urls, list)
        or len(urls) <= 0
        or declared_count != len(urls)
    ):
        raise BundleError("restored site fails the manifest bootstrap gate")
    return {"exported_stock_count": exported, "manifest_url_count": len(urls)}


def restore_bundle(bundle: Path, database: Path, site: Path) -> dict[str, object]:
    if bundle.is_symlink():
        raise BundleError("bundle root must not be a symbolic link")
    absolute_bundle = bundle.absolute()
    try:
        bundle = bundle.resolve(strict=True)
    except OSError as exc:
        raise BundleError(f"bundle root is missing or unreadable: {bundle}") from exc
    if bundle != absolute_bundle:
        raise BundleError("bundle path may not traverse a symbolic link")
    database = database.resolve(strict=False)
    site = site.resolve(strict=False)
    if database.exists() or database.is_symlink():
        raise BundleError("database restore destination must not already exist")
    if site.exists() or site.is_symlink():
        raise BundleError("site restore destination must not already exist")
    database.parent.mkdir(parents=True, exist_ok=True)
    site.parent.mkdir(parents=True, exist_ok=True)
    metadata = validate_bundle(bundle)
    run_zstd_test(bundle / "chip_strategy.db.zst")
    run_zstd_test(bundle / "site.tar.zst")

    temporary_root = Path(tempfile.mkdtemp(prefix=".authority-restore-", dir=database.parent))
    temporary_db = temporary_root / "chip_strategy.db"
    temporary_tar = temporary_root / "site.tar"
    temporary_site = temporary_root / "dist"
    try:
        decompress_zstd(
            bundle / "chip_strategy.db.zst",
            temporary_db,
            max_bytes=MAX_DATABASE_BYTES,
        )
        decompress_zstd(
            bundle / "site.tar.zst",
            temporary_tar,
            max_bytes=MAX_SITE_TAR_BYTES,
        )
        database_quality = validate_database(temporary_db)
        site_files, site_bytes = safe_extract_site(temporary_tar, temporary_site)
        site_quality = validate_site_skeleton(temporary_site)
        os.replace(temporary_db, database)
        os.replace(temporary_site, site)
    finally:
        shutil.rmtree(temporary_root, ignore_errors=True)
    return {
        "status": "restored",
        "authority": metadata,
        "database": database_quality,
        "site": {
            **site_quality,
            "regular_file_count": site_files,
            "uncompressed_bytes": site_bytes,
        },
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--site", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        report = restore_bundle(args.bundle, args.database, args.site)
    except BundleError as exc:
        raise SystemExit(f"authority bundle restore rejected: {exc}") from exc
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
