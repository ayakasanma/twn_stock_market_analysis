#!/usr/bin/env python3
"""Prove that a migrated authority preserves the complete prior history.

The five-session acceptance gate proves scheduler reliability.  This separate
gate compares the portable source authority with a candidate authority and
fails if any historical primary key or previously published stock-chart asset
disappears.  Rebuilt current-state caches are reported but intentionally do not
pretend to be append-only historical facts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REBUILT_CURRENT_STATE_TABLES = {
    "stock_segment_map",
    "strategy_lab_snapshot",
}
SOURCE_ARCHIVE_OBJECT_NAMES = {
    "SHA256SUMS",
    "authority.json",
    "chip_strategy.db.zst",
    "site.tar.zst",
}
HOSTED_CHECKPOINT_PREFIX_RE = re.compile(
    r"^bootstrap/hosted-checkpoints/[0-9]+-[1-9][0-9]*$"
)
STOCK_DATA_URL_RE = re.compile(
    r"^/api/stocks/[^/]+/(?:analysis|kline\?limit=(?:360|200|120)&tf=(?:D|W|M))$"
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_source_archive(
    binding: dict[str, Any] | None,
    *,
    source_database_sha256: str,
) -> dict[str, Any] | None:
    if binding is None:
        return None
    kind = str(binding.get("kind") or "")
    if kind == "portable-production-authority":
        prefix = "bootstrap/preloaded"
    elif kind == "hosted-production-authority-checkpoint":
        prefix = str(binding.get("prefix") or "")
        if not HOSTED_CHECKPOINT_PREFIX_RE.fullmatch(prefix):
            raise RuntimeError("hosted source authority prefix is invalid")
    else:
        raise RuntimeError("source authority archive kind is unsupported")
    objects = binding.get("objects")
    observed_names: set[str] = set()
    valid_objects = isinstance(objects, list) and len(objects) == len(
        SOURCE_ARCHIVE_OBJECT_NAMES
    )
    if valid_objects:
        for row in objects:
            if not isinstance(row, dict):
                valid_objects = False
                break
            key = str(row.get("key") or "")
            name = key.rsplit("/", 1)[-1]
            observed_names.add(name)
            try:
                generation = int(row.get("generation") or 0)
                size = int(row.get("size") or 0)
            except (TypeError, ValueError):
                valid_objects = False
                break
            if (
                not key.startswith(f"{prefix}/")
                or key != f"{prefix}/{name}"
                or generation <= 0
                or size <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sha256") or ""))
            ):
                valid_objects = False
                break
    valid = (
        binding.get("status") == "verified"
        and kind
        in {
            "portable-production-authority",
            "hosted-production-authority-checkpoint",
        }
        and binding.get("source_database_sha256") == source_database_sha256
        and valid_objects
        and observed_names == SOURCE_ARCHIVE_OBJECT_NAMES
    )
    if not valid:
        raise RuntimeError("source authority archive binding is incomplete or malformed")
    return binding


def open_read_only(path: Path) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    connection = sqlite3.connect(
        f"file:{resolved.as_posix()}?mode=ro&immutable=1",
        uri=True,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def user_tables(connection: sqlite3.Connection, schema: str) -> list[str]:
    schema_name = quote_identifier(schema)
    rows = connection.execute(
        f"""
        SELECT name
        FROM {schema_name}.sqlite_master
        WHERE type='table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ).fetchall()
    return [str(row[0]) for row in rows]


def table_columns(connection: sqlite3.Connection, schema: str, table: str) -> list[sqlite3.Row]:
    return connection.execute(
        f"PRAGMA {quote_identifier(schema)}.table_info({quote_identifier(table)})"
    ).fetchall()


def primary_key_columns(columns: list[sqlite3.Row]) -> list[str]:
    return [
        str(row["name"])
        for row in sorted(columns, key=lambda item: int(item["pk"] or 0))
        if int(row["pk"] or 0) > 0
    ]


def date_column(columns: list[sqlite3.Row], primary_key: list[str]) -> str | None:
    # A mutable ``updated_at`` or snapshot payload timestamp is not retained
    # history.  Only compare a temporal axis when it is part of the table key.
    names = [str(row["name"]) for row in columns if str(row["name"]) in primary_key]
    preferred = [
        "date",
        "as_of",
        "target_date",
        "snapshot_date",
        "period_end",
        "year_month",
    ]
    for name in preferred:
        if name in names:
            return name
    return next(
        (
            name
            for name in names
            if name.endswith("_date") or name.endswith("_month")
        ),
        None,
    )


def scalar(connection: sqlite3.Connection, sql: str) -> Any:
    row = connection.execute(sql).fetchone()
    return row[0] if row else None


def compare_databases(
    source_db: Path,
    candidate_db: Path,
    *,
    source_archive_verified: bool = False,
) -> dict[str, Any]:
    connection = open_read_only(candidate_db)
    source_uri = f"file:{source_db.resolve(strict=True).as_posix()}?mode=ro&immutable=1"
    connection.execute("ATTACH DATABASE ? AS source", (source_uri,))
    errors: list[str] = []
    table_reports: list[dict[str, Any]] = []
    try:
        candidate_quick_check = str(scalar(connection, "PRAGMA main.quick_check") or "")
        source_quick_check = str(scalar(connection, "PRAGMA source.quick_check") or "")
        if candidate_quick_check != "ok":
            errors.append(f"candidate SQLite quick_check failed: {candidate_quick_check}")
        if source_quick_check != "ok":
            errors.append(f"source SQLite quick_check failed: {source_quick_check}")

        source_tables = user_tables(connection, "source")
        candidate_tables = set(user_tables(connection, "main"))
        for table in source_tables:
            classification = (
                "rebuilt_current_state"
                if table in REBUILT_CURRENT_STATE_TABLES
                else "historical_preservation"
            )
            report: dict[str, Any] = {
                "table": table,
                "classification": classification,
            }
            if table not in candidate_tables:
                report["status"] = "missing_table"
                errors.append(f"candidate is missing source table {table}")
                table_reports.append(report)
                continue

            source_columns = table_columns(connection, "source", table)
            candidate_columns = table_columns(connection, "main", table)
            source_by_name = {str(row["name"]): row for row in source_columns}
            candidate_by_name = {str(row["name"]): row for row in candidate_columns}
            missing_columns = sorted(set(source_by_name) - set(candidate_by_name))
            source_pk = primary_key_columns(source_columns)
            candidate_pk = primary_key_columns(candidate_columns)
            report["primary_key"] = source_pk
            report["missing_columns"] = missing_columns
            if missing_columns:
                errors.append(f"{table}: candidate is missing columns {missing_columns}")
            if source_pk != candidate_pk:
                errors.append(
                    f"{table}: primary key changed source={source_pk} candidate={candidate_pk}"
                )

            source_count = int(
                scalar(
                    connection,
                    f"SELECT COUNT(*) FROM source.{quote_identifier(table)}",
                )
                or 0
            )
            candidate_count = int(
                scalar(
                    connection,
                    f"SELECT COUNT(*) FROM main.{quote_identifier(table)}",
                )
                or 0
            )
            report["source_rows"] = source_count
            report["candidate_rows"] = candidate_count

            missing_keys = 0
            missing_samples: list[list[Any]] = []
            if source_pk and source_pk == candidate_pk:
                select_pk = ", ".join(quote_identifier(column) for column in source_pk)
                missing_sql = (
                    f"SELECT {select_pk} FROM source.{quote_identifier(table)} "
                    f"EXCEPT SELECT {select_pk} FROM main.{quote_identifier(table)}"
                )
                missing_keys = int(
                    scalar(connection, f"SELECT COUNT(*) FROM ({missing_sql})") or 0
                )
                missing_samples = [
                    list(row)
                    for row in connection.execute(f"{missing_sql} LIMIT 5").fetchall()
                ]
            report["missing_source_primary_keys"] = missing_keys
            report["missing_source_primary_key_samples"] = missing_samples
            if missing_keys and not (
                classification == "rebuilt_current_state" and source_archive_verified
            ):
                errors.append(
                    f"{table}: {missing_keys} source primary keys are absent from both "
                    "the candidate and a verified source authority archive"
                )
            report["preservation_location"] = (
                "candidate_and_source_archive"
                if missing_keys == 0 and source_archive_verified
                else "verified_source_authority_archive"
                if missing_keys and source_archive_verified
                else "candidate"
                if missing_keys == 0
                else "missing"
            )

            temporal_column = date_column(source_columns, source_pk)
            if temporal_column and temporal_column in candidate_by_name:
                column = quote_identifier(temporal_column)
                source_temporal_sql = (
                    f"SELECT DISTINCT {column} AS value "
                    f"FROM source.{quote_identifier(table)} "
                    f"WHERE {column} IS NOT NULL"
                )
                candidate_temporal_sql = (
                    f"SELECT DISTINCT {column} AS value "
                    f"FROM main.{quote_identifier(table)} "
                    f"WHERE {column} IS NOT NULL"
                )
                missing_temporal_sql = (
                    f"{source_temporal_sql} EXCEPT {candidate_temporal_sql}"
                )
                source_temporal_count = int(
                    scalar(
                        connection,
                        f"SELECT COUNT(*) FROM ({source_temporal_sql})",
                    )
                    or 0
                )
                candidate_temporal_count = int(
                    scalar(
                        connection,
                        f"SELECT COUNT(*) FROM ({candidate_temporal_sql})",
                    )
                    or 0
                )
                missing_temporal_count = int(
                    scalar(
                        connection,
                        f"SELECT COUNT(*) FROM ({missing_temporal_sql})",
                    )
                    or 0
                )
                missing_temporal_samples = [
                    row[0]
                    for row in connection.execute(
                        f"{missing_temporal_sql} ORDER BY value LIMIT 10"
                    ).fetchall()
                ]
                source_min, source_max = connection.execute(
                    f"SELECT MIN({column}), MAX({column}) "
                    f"FROM source.{quote_identifier(table)} WHERE {column} IS NOT NULL"
                ).fetchone()
                candidate_min, candidate_max = connection.execute(
                    f"SELECT MIN({column}), MAX({column}) "
                    f"FROM main.{quote_identifier(table)} WHERE {column} IS NOT NULL"
                ).fetchone()
                report["temporal_column"] = temporal_column
                report["source_min"] = source_min
                report["source_max"] = source_max
                report["candidate_min"] = candidate_min
                report["candidate_max"] = candidate_max
                report["source_temporal_value_count"] = source_temporal_count
                report["candidate_temporal_value_count"] = candidate_temporal_count
                report["missing_source_temporal_values"] = missing_temporal_count
                report["missing_source_temporal_value_samples"] = (
                    missing_temporal_samples
                )
                if missing_temporal_count and not (
                    classification == "rebuilt_current_state"
                    and source_archive_verified
                ):
                    errors.append(
                        f"{table}: {missing_temporal_count} source "
                        f"{temporal_column} values are absent from both the candidate "
                        "and a verified source authority archive"
                    )
                if classification == "historical_preservation" and source_count:
                    if source_min is not None and (
                        candidate_min is None or str(candidate_min) > str(source_min)
                    ):
                        errors.append(
                            f"{table}: earliest {temporal_column} regressed "
                            f"{source_min} -> {candidate_min}"
                        )
                    if source_max is not None and (
                        candidate_max is None or str(candidate_max) < str(source_max)
                    ):
                        errors.append(
                            f"{table}: latest {temporal_column} regressed "
                            f"{source_max} -> {candidate_max}"
                        )

            report["status"] = (
                "preserved"
                if not missing_columns
                and source_pk == candidate_pk
                and (
                    missing_keys == 0
                    or (
                        classification == "rebuilt_current_state"
                        and source_archive_verified
                    )
                )
                else "attention"
            )
            table_reports.append(report)

        historical_temporal_reports = [
            row
            for row in table_reports
            if row["classification"] == "historical_preservation"
            and row.get("temporal_column")
        ]
        return {
            "ok": not errors,
            "source_quick_check": source_quick_check,
            "candidate_quick_check": candidate_quick_check,
            "source_table_count": len(source_tables),
            "candidate_table_count": len(candidate_tables),
            "historical_preservation_table_count": sum(
                row["classification"] == "historical_preservation"
                for row in table_reports
            ),
            "historical_temporal_table_count": len(historical_temporal_reports),
            "historical_source_temporal_value_count": sum(
                int(row.get("source_temporal_value_count") or 0)
                for row in historical_temporal_reports
            ),
            "historical_missing_source_temporal_value_count": sum(
                int(row.get("missing_source_temporal_values") or 0)
                for row in historical_temporal_reports
            ),
            "rebuilt_current_state_tables": sorted(REBUILT_CURRENT_STATE_TABLES),
            "source_archive_verified": source_archive_verified,
            "tables": table_reports,
            "errors": errors,
        }
    finally:
        connection.execute("DETACH DATABASE source")
        connection.close()


def static_api_directory(site: Path) -> Path:
    resolved = site.resolve(strict=True)
    candidate = resolved / "static-api"
    return candidate if candidate.is_dir() else resolved


def read_manifest(site: Path) -> tuple[Path, dict[str, Any]]:
    directory = static_api_directory(site)
    manifest_path = directory / "_manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("urls"), list):
        raise RuntimeError(f"invalid static manifest: {manifest_path}")
    return directory, payload


def manifest_entries(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for raw in payload.get("urls") or []:
        if not isinstance(raw, dict) or not raw.get("url") or not raw.get("file"):
            continue
        entries[str(raw["url"])] = raw
    return entries


def compare_sites(source_site: Path, candidate_site: Path) -> dict[str, Any]:
    source_dir, source_manifest = read_manifest(source_site)
    candidate_dir, candidate_manifest = read_manifest(candidate_site)
    source_entries = manifest_entries(source_manifest)
    candidate_entries = manifest_entries(candidate_manifest)
    source_stock_urls = sorted(url for url in source_entries if STOCK_DATA_URL_RE.fullmatch(url))
    missing_urls = sorted(set(source_stock_urls) - set(candidate_entries))
    missing_files: list[str] = []
    empty_files: list[str] = []
    for url in source_stock_urls:
        entry = candidate_entries.get(url)
        if not entry:
            continue
        path = candidate_dir / str(entry["file"])
        if not path.is_file():
            missing_files.append(url)
        elif path.stat().st_size <= 0:
            empty_files.append(url)
    errors = [
        *([f"{len(missing_urls)} previously published stock assets disappeared"] if missing_urls else []),
        *([f"{len(missing_files)} candidate manifest files are missing"] if missing_files else []),
        *([f"{len(empty_files)} candidate manifest files are empty"] if empty_files else []),
    ]
    return {
        "ok": not errors,
        "source_manifest_url_count": len(source_entries),
        "candidate_manifest_url_count": len(candidate_entries),
        "source_stock_data_url_count": len(source_stock_urls),
        "candidate_stock_data_url_count": sum(
            bool(STOCK_DATA_URL_RE.fullmatch(url)) for url in candidate_entries
        ),
        "missing_source_stock_data_urls": missing_urls,
        "missing_candidate_files": missing_files,
        "empty_candidate_files": empty_files,
        "source_manifest": str(source_dir / "_manifest.json"),
        "candidate_manifest": str(candidate_dir / "_manifest.json"),
        "source_manifest_sha256": sha256_file(source_dir / "_manifest.json"),
        "candidate_manifest_sha256": sha256_file(candidate_dir / "_manifest.json"),
        "errors": errors,
    }


def audit(
    source_db: Path,
    candidate_db: Path,
    source_site: Path,
    candidate_site: Path,
    *,
    source_archive: dict[str, Any] | None = None,
    authority_pointer: dict[str, Any] | None = None,
    authority_pointer_generation: int | None = None,
) -> dict[str, Any]:
    source_database_sha256 = sha256_file(source_db)
    candidate_database_sha256 = sha256_file(candidate_db)
    archive = validate_source_archive(
        source_archive,
        source_database_sha256=source_database_sha256,
    )
    database = compare_databases(
        source_db,
        candidate_db,
        source_archive_verified=archive is not None,
    )
    site = compare_sites(source_site, candidate_site)
    errors = [*database["errors"], *site["errors"]]
    authority: dict[str, Any] | None = None
    if authority_pointer is not None:
        artifacts = authority_pointer.get("artifacts") or {}
        database_artifact = artifacts.get("database") or {}
        site_artifact = artifacts.get("site") or {}
        authority = {
            "release_id": authority_pointer.get("release_id"),
            "pointer_generation": authority_pointer_generation,
            "expected_session": authority_pointer.get("expected_session"),
            "manifest_sha256": authority_pointer.get("manifest_sha256"),
            "database_object_sha256": database_artifact.get("sha256"),
            "site_object_sha256": site_artifact.get("sha256"),
        }
        if (
            not authority["release_id"]
            or not isinstance(authority_pointer_generation, int)
            or authority_pointer_generation <= 0
            or not re.fullmatch(r"[0-9a-f]{64}", str(authority["database_object_sha256"] or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(authority["site_object_sha256"] or ""))
            or authority["manifest_sha256"] != site["candidate_manifest_sha256"]
        ):
            errors.append("authority pointer does not bind the audited candidate bytes")
    return {
        "schema_version": 2,
        "generated_at": utc_now(),
        "status": "success" if not errors else "failed",
        "source": {
            "database": str(source_db.resolve()),
            "database_sha256": source_database_sha256,
            "site": str(source_site.resolve()),
        },
        "candidate": {
            "database": str(candidate_db.resolve()),
            "database_sha256": candidate_database_sha256,
            "site": str(candidate_site.resolve()),
        },
        "source_archive": archive,
        "authority": authority,
        "database": database,
        "site": site,
        "errors": errors,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--candidate-db", type=Path, required=True)
    parser.add_argument("--source-site", type=Path, required=True)
    parser.add_argument("--candidate-site", type=Path, required=True)
    parser.add_argument(
        "--source-archive-metadata",
        type=Path,
        help="JSON binding for the verified GCS bootstrap/preloaded authority",
    )
    parser.add_argument(
        "--authority-pointer",
        type=Path,
        help="current authority pointer JSON whose artifacts produced the candidate",
    )
    parser.add_argument("--authority-pointer-generation", type=int)
    parser.add_argument("--out", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        source_archive = (
            json.loads(args.source_archive_metadata.read_text(encoding="utf-8"))
            if args.source_archive_metadata
            else None
        )
        authority_pointer = (
            json.loads(args.authority_pointer.read_text(encoding="utf-8"))
            if args.authority_pointer
            else None
        )
        report = audit(
            args.source_db,
            args.candidate_db,
            args.source_site,
            args.candidate_site,
            source_archive=source_archive,
            authority_pointer=authority_pointer,
            authority_pointer_generation=args.authority_pointer_generation,
        )
    except (OSError, RuntimeError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
