#!/usr/bin/env python3
"""Fail-closed DB/site authority contract for the initial OCI bootstrap."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import stat
import sys
from datetime import date
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.ops.oci_pipeline import read_json, validate_database, validate_site_directory


FOUR_DIGIT_STOCK = re.compile(r"^[0-9]{4}$")


STRICT_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _strict_date(value: Any) -> str:
    if not isinstance(value, str) or not STRICT_ISO_DATE.fullmatch(value):
        raise RuntimeError(f"site authority target is not a strict ISO date: {value}")
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"site authority target is not a strict ISO date: {value}") from exc


def site_authority_target(manifest: dict[str, Any]) -> str:
    """Return the newest full/incremental market target declared by the site."""

    if not isinstance(manifest, dict):
        raise RuntimeError("site manifest is not an object")
    freshness = manifest.get("production_freshness")
    if freshness is None:
        freshness = {}
    if not isinstance(freshness, dict):
        raise RuntimeError("site production_freshness is not an object")
    candidates: list[str] = []
    base_target = freshness.get("target_date")
    if base_target:
        candidates.append(_strict_date(base_target))

    updates = manifest.get("incremental_updates")
    if updates is None:
        updates = {}
    if not isinstance(updates, dict):
        raise RuntimeError("site incremental_updates is not an object")
    for kind, update in updates.items():
        if not isinstance(update, dict):
            raise RuntimeError(f"site incremental update {kind} is not an object")
        raw_target = update.get("as_of") or update.get("target_date")
        if raw_target:
            candidates.append(_strict_date(raw_target))
    if not candidates:
        raise RuntimeError("site manifest declares no authority target date")
    return max(candidates)


def site_authority_deployment_kinds(manifest: dict[str, Any], target: str) -> tuple[str, ...]:
    """Return each static contract that contributed the newest site target."""

    if not isinstance(manifest, dict):
        raise RuntimeError("site manifest is not an object")
    updates = manifest.get("incremental_updates")
    if updates is None:
        updates = {}
    if not isinstance(updates, dict):
        raise RuntimeError("site incremental_updates is not an object")
    incremental_kinds: set[str] = set()
    for kind, update in updates.items():
        if not isinstance(update, dict):
            raise RuntimeError(f"site incremental update {kind} is not an object")
        raw_target = update.get("as_of") or update.get("target_date")
        if not raw_target or _strict_date(raw_target) != target:
            continue
        if kind not in {"kline", "etf"}:
            raise RuntimeError(f"site authority target uses unsupported incremental kind: {kind}")
        incremental_kinds.add(kind)
    if incremental_kinds:
        return tuple(kind for kind in ("kline", "etf") if kind in incremental_kinds)
    return ("full",)


def validate_database_manifest_contract(
    database: Path,
    manifest: dict[str, Any],
    *,
    minimum_stock_count: int = 1800,
    required_stock_id: str = "8358",
) -> dict[str, Any]:
    """Prove that SQLite can reproduce the market target served by the site."""

    target = site_authority_target(manifest)
    uri = f"file:{database.resolve(strict=True).as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            stock_ids = [
                str(row[0])
                for row in connection.execute("SELECT stock_id FROM stock_basic").fetchall()
            ]
            four_digit_stocks = sum(bool(FOUR_DIGIT_STOCK.fullmatch(value)) for value in stock_ids)
            required_stock_bars = int(
                connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM kline_technical
                    WHERE stock_id=?
                      AND substr(date,1,10)=?
                      AND open IS NOT NULL AND typeof(open) IN ('integer', 'real') AND open>0 AND open<9e999
                      AND high IS NOT NULL AND typeof(high) IN ('integer', 'real') AND high>0 AND high<9e999
                      AND low IS NOT NULL AND typeof(low) IN ('integer', 'real') AND low>0 AND low<9e999
                      AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close>0 AND close<9e999
                      AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume>0 AND volume<9e999
                    """,
                    (required_stock_id, target),
                ).fetchone()[0]
                or 0
            )
            target_kline_stocks = int(
                connection.execute(
                    """
                    SELECT COUNT(DISTINCT k.stock_id)
                    FROM kline_technical k
                    JOIN stock_basic s ON s.stock_id=k.stock_id
                    WHERE substr(k.date,1,10)=?
                      AND LENGTH(s.stock_id)=4
                      AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                      AND k.open IS NOT NULL AND typeof(k.open) IN ('integer', 'real') AND k.open>0 AND k.open<9e999
                      AND k.high IS NOT NULL AND typeof(k.high) IN ('integer', 'real') AND k.high>0 AND k.high<9e999
                      AND k.low IS NOT NULL AND typeof(k.low) IN ('integer', 'real') AND k.low>0 AND k.low<9e999
                      AND k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close>0 AND k.close<9e999
                      AND k.volume IS NOT NULL AND typeof(k.volume) IN ('integer', 'real') AND k.volume>0 AND k.volume<9e999
                    """,
                    (target,),
                ).fetchone()[0]
                or 0
            )
    except sqlite3.Error as exc:
        raise RuntimeError("bootstrap SQLite lacks the required stock/K-line schema") from exc

    if four_digit_stocks < minimum_stock_count:
        raise RuntimeError(
            f"bootstrap SQLite has only {four_digit_stocks} four-digit stocks; "
            f"requires {minimum_stock_count}"
        )
    if required_stock_bars <= 0:
        raise RuntimeError(
            f"bootstrap SQLite has no valid {required_stock_id} K-line for site target {target}"
        )
    if target_kline_stocks < minimum_stock_count:
        raise RuntimeError(
            f"bootstrap SQLite has only {target_kline_stocks} valid K-lines for site target "
            f"{target}; requires {minimum_stock_count}"
        )
    return {
        "site_authority_target": target,
        "four_digit_stock_count": four_digit_stocks,
        "required_stock_id": required_stock_id,
        "required_stock_kline_count": required_stock_bars,
        "target_kline_stock_count": target_kline_stocks,
    }


def validate_bootstrap_authority(database: Path, site: Path) -> dict[str, Any]:
    validate_database(database)
    baseline_site_contract = validate_site_directory(
        site,
        expected_session=None,
        deployment_kind="rollback",
    )
    manifest_path = site / "static-api" / "_manifest.json"
    manifest = read_json(manifest_path)
    freshness = manifest.get("production_freshness")
    if not isinstance(freshness, dict) or freshness.get("ok") is not True:
        raise RuntimeError("bootstrap site base has no successful production freshness gate")
    _strict_date(freshness.get("target_date"))
    database_contract = validate_database_manifest_contract(database, manifest)
    target = str(database_contract["site_authority_target"])
    deployment_kinds = site_authority_deployment_kinds(manifest, target)
    authority_site_contracts = {
        kind: validate_site_directory(
            site,
            expected_session=target,
            deployment_kind=kind,
            # This path validates the sealed historical source snapshot, not
            # a newly published candidate. Its family set predates model v9.
            allow_legacy_strategy_families=True,
        )
        for kind in deployment_kinds
    }
    return {
        "status": "success",
        "database": database_contract,
        "site": {
            "baseline": baseline_site_contract,
            "authority_target": target,
            "authority_kinds": list(deployment_kinds),
            "authority_contracts": authority_site_contracts,
        },
    }


def _fsync_regular_file(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RuntimeError(f"bootstrap durability path is not a regular file: {path}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise RuntimeError(f"bootstrap durability path is not a directory: {path}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_tree(root: Path) -> tuple[int, int]:
    file_count = 0
    directory_count = 0
    for current, directories, files in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for name in files:
            _fsync_regular_file(current_path / name)
            file_count += 1
        for name in directories:
            child = current_path / name
            if child.is_symlink():
                raise RuntimeError(f"bootstrap durability tree contains a symlink: {child}")
        _fsync_directory(current_path)
        directory_count += 1
    return file_count, directory_count


def fsync_promoted_authorities(database: Path, site: Path) -> dict[str, int]:
    """Durably flush promoted authority bytes and every relevant directory entry."""

    database_release = database.resolve(strict=True)
    site_release = site.resolve(strict=True)
    if database_release.name != "chip_strategy.db" or not database_release.is_file():
        raise RuntimeError("promoted bootstrap database path is invalid")
    if not site_release.is_dir():
        raise RuntimeError("promoted bootstrap site path is invalid")
    if (
        database_release.parent.parent.name != "releases"
        or database_release.parent.parent.parent.name != "db"
        or site_release.parent.parent.name != "releases"
        or site_release.parent.parent.parent.name != "site"
        or database_release.parent.parent.parent.parent
        != site_release.parent.parent.parent.parent
    ):
        raise RuntimeError("promoted bootstrap paths are outside the authority release roots")

    _fsync_regular_file(database_release)
    site_files, site_directories = _fsync_tree(site_release)
    durability_directories = (
        database_release.parent,
        database_release.parent.parent,
        database_release.parent.parent.parent,
        site_release.parent,
        site_release.parent.parent,
        site_release.parent.parent.parent,
    )
    seen: set[Path] = {site_release}
    extra_directories = 0
    for directory in durability_directories:
        if directory in seen:
            continue
        _fsync_directory(directory)
        seen.add(directory)
        extra_directories += 1
    return {
        "database_files_fsynced": 1,
        "site_files_fsynced": site_files,
        "directories_fsynced": site_directories + extra_directories,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument(
        "--fsync-promoted",
        action="store_true",
        help="fsync the activated authority bytes and release/symlink parent directories",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = validate_bootstrap_authority(args.database, args.site)
    if args.fsync_promoted:
        report["durability"] = fsync_promoted_authorities(args.database, args.site)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
