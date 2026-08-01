#!/usr/bin/env python3
"""Copy missing append-only history from a frozen source SQLite authority.

The reconciliation is deliberately narrower than a database merge: existing
candidate rows are never updated, tables without a stable primary key fail
closed, and explicitly rebuilt current-state caches remain owned by the
candidate.  The caller must operate on an isolated candidate copy and publish
it only after the returned report and the full migration audit both pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REBUILT_CURRENT_STATE_TABLES = {
    "stock_segment_map",
    "strategy_lab_snapshot",
}


class ReconciliationError(RuntimeError):
    """The source/candidate pair cannot be reconciled without ambiguity."""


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


def _tables(connection: sqlite3.Connection, schema: str) -> list[str]:
    rows = connection.execute(
        f"""
        SELECT name
        FROM {quote_identifier(schema)}.sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ).fetchall()
    return [str(row[0]) for row in rows]


def _columns(
    connection: sqlite3.Connection,
    schema: str,
    table: str,
) -> list[sqlite3.Row]:
    return connection.execute(
        f"PRAGMA {quote_identifier(schema)}.table_info({quote_identifier(table)})"
    ).fetchall()


def _primary_key(columns: list[sqlite3.Row]) -> list[str]:
    return [
        str(row["name"])
        for row in sorted(columns, key=lambda item: int(item["pk"] or 0))
        if int(row["pk"] or 0) > 0
    ]


def _quick_check(connection: sqlite3.Connection, schema: str) -> str:
    row = connection.execute(f"PRAGMA {quote_identifier(schema)}.quick_check").fetchone()
    return str(row[0]) if row else ""


def _missing_count(
    connection: sqlite3.Connection,
    table: str,
    primary_key: list[str],
) -> int:
    match = " AND ".join(
        f"candidate.{quote_identifier(column)} IS source.{quote_identifier(column)}"
        for column in primary_key
    )
    row = connection.execute(
        f"""
        SELECT COUNT(*)
        FROM source.{quote_identifier(table)} AS source
        WHERE NOT EXISTS (
          SELECT 1
          FROM main.{quote_identifier(table)} AS candidate
          WHERE {match}
        )
        """
    ).fetchone()
    return int(row[0]) if row else 0


def reconcile(source_db: Path, candidate_db: Path) -> dict[str, Any]:
    source = source_db.resolve(strict=True)
    candidate = candidate_db.resolve(strict=True)
    if source == candidate:
        raise ReconciliationError("source and candidate databases must be distinct")
    if source.is_symlink() or candidate.is_symlink():
        raise ReconciliationError("source and candidate databases must be regular paths")

    source_sha256 = sha256_file(source)
    candidate_sha256_before = sha256_file(candidate)
    source_uri = f"file:{source.as_posix()}?mode=ro&immutable=1"
    candidate_uri = f"file:{candidate.as_posix()}?mode=rw"
    connection = sqlite3.connect(candidate_uri, uri=True, timeout=60)
    connection.row_factory = sqlite3.Row
    reports: list[dict[str, Any]] = []
    try:
        connection.execute("PRAGMA busy_timeout=60000")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("ATTACH DATABASE ? AS source", (source_uri,))
        if _quick_check(connection, "main") != "ok":
            raise ReconciliationError("candidate SQLite quick_check failed before reconciliation")
        if _quick_check(connection, "source") != "ok":
            raise ReconciliationError("source SQLite quick_check failed")

        source_tables = _tables(connection, "source")
        candidate_tables = set(_tables(connection, "main"))
        missing_tables = sorted(set(source_tables) - candidate_tables)
        if missing_tables:
            raise ReconciliationError(f"candidate is missing source tables: {missing_tables}")

        connection.execute("BEGIN IMMEDIATE")
        connection.execute("PRAGMA defer_foreign_keys=ON")
        try:
            for table in source_tables:
                classification = (
                    "rebuilt_current_state"
                    if table in REBUILT_CURRENT_STATE_TABLES
                    else "historical_preservation"
                )
                source_columns = _columns(connection, "source", table)
                candidate_columns = _columns(connection, "main", table)
                source_names = [str(row["name"]) for row in source_columns]
                candidate_names = [str(row["name"]) for row in candidate_columns]
                missing_columns = sorted(set(source_names) - set(candidate_names))
                source_pk = _primary_key(source_columns)
                candidate_pk = _primary_key(candidate_columns)
                if missing_columns:
                    raise ReconciliationError(
                        f"{table}: candidate is missing source columns {missing_columns}"
                    )
                if not source_pk or source_pk != candidate_pk:
                    raise ReconciliationError(
                        f"{table}: stable primary key mismatch "
                        f"source={source_pk} candidate={candidate_pk}"
                    )

                missing_before = _missing_count(connection, table, source_pk)
                inserted = 0
                if classification == "historical_preservation" and missing_before:
                    columns = ", ".join(quote_identifier(name) for name in source_names)
                    selected = ", ".join(
                        f"source.{quote_identifier(name)}" for name in source_names
                    )
                    match = " AND ".join(
                        f"candidate.{quote_identifier(column)} "
                        f"IS source.{quote_identifier(column)}"
                        for column in source_pk
                    )
                    connection.execute(
                        f"""
                        INSERT INTO main.{quote_identifier(table)} ({columns})
                        SELECT {selected}
                        FROM source.{quote_identifier(table)} AS source
                        WHERE NOT EXISTS (
                          SELECT 1
                          FROM main.{quote_identifier(table)} AS candidate
                          WHERE {match}
                        )
                        """
                    )
                    inserted = int(connection.execute("SELECT changes()").fetchone()[0])
                    if inserted != missing_before:
                        raise ReconciliationError(
                            f"{table}: inserted {inserted} rows but expected {missing_before}"
                        )

                missing_after = _missing_count(connection, table, source_pk)
                if classification == "historical_preservation" and missing_after:
                    raise ReconciliationError(
                        f"{table}: {missing_after} historical source keys remain absent"
                    )
                reports.append(
                    {
                        "table": table,
                        "classification": classification,
                        "primary_key": source_pk,
                        "missing_before": missing_before,
                        "inserted": inserted,
                        "missing_after": missing_after,
                    }
                )

            foreign_key_errors = connection.execute("PRAGMA main.foreign_key_check").fetchall()
            if foreign_key_errors:
                raise ReconciliationError(
                    f"candidate foreign_key_check failed with {len(foreign_key_errors)} rows"
                )
            if _quick_check(connection, "main") != "ok":
                raise ReconciliationError("candidate SQLite quick_check failed after reconciliation")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        connection.execute("PRAGMA main.wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        raise ReconciliationError(f"SQLite reconciliation failed: {exc}") from exc
    finally:
        connection.close()

    historical = [
        row for row in reports if row["classification"] == "historical_preservation"
    ]
    rebuilt = [row for row in reports if row["classification"] == "rebuilt_current_state"]
    return {
        "schema_version": 1,
        "status": "success",
        "generated_at": utc_now(),
        "source_database": str(source),
        "source_database_sha256": source_sha256,
        "candidate_database": str(candidate),
        "candidate_database_sha256_before": candidate_sha256_before,
        "candidate_database_sha256_after": sha256_file(candidate),
        "historical_table_count": len(historical),
        "rebuilt_current_state_table_count": len(rebuilt),
        "historical_missing_before": sum(int(row["missing_before"]) for row in historical),
        "historical_rows_inserted": sum(int(row["inserted"]) for row in historical),
        "historical_missing_after": sum(int(row["missing_after"]) for row in historical),
        "rebuilt_source_keys_not_imported": sum(int(row["missing_after"]) for row in rebuilt),
        "tables": reports,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--candidate-db", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = reconcile(args.source_db, args.candidate_db)
    except (OSError, ReconciliationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    raw = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.write_text(raw, encoding="utf-8")
    print(raw, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
