#!/usr/bin/env python3
"""Build and validate the strategy-lab payload without writing SQLite.

This command deliberately bypasses ``strategy_lab_snapshot``.  It opens the
requested database with SQLite ``mode=ro`` plus ``PRAGMA query_only=ON``, runs
the same market-wide payload builder and publication validator used by the
static exporter, and writes only JSON artifacts outside the database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.strategy_lab import build_strategy_lab_payload
from scripts.export_static_api import all_market_stock_ids, validate_strategy_lab_payload


PayloadBuilder = Callable[[Session, date | None], dict[str, Any]]
PayloadValidator = Callable[[Any, int, list[str] | None], dict[str, Any]]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_read_only_engine(database_path: str | Path):
    """Return a SQLAlchemy engine whose SQLite connections cannot write."""
    path = Path(database_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {path}")
    wal_path = path.with_name(f"{path.name}-wal")
    has_nonempty_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    uri = (
        f"{path.as_uri()}?mode=ro"
        if has_nonempty_wal
        else f"{path.as_uri()}?mode=ro&immutable=1"
    )

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
        connection.execute("PRAGMA query_only=ON")
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if not query_only or int(query_only[0] or 0) != 1:
            connection.close()
            raise RuntimeError("SQLite refused to enable query_only mode")
        return connection

    return create_engine(
        "sqlite+pysqlite://",
        creator=connect,
        poolclass=NullPool,
    )


def _count(values: list[str]) -> dict[str, int]:
    return dict(sorted(Counter(values).items()))


def summarize_strategy_payload(
    payload: dict[str, Any],
    *,
    stock_ids: list[str],
    validation: dict[str, Any] | None,
    database_name: str,
    database_size_bytes: int,
    database_sha256: str,
    database_unchanged: bool,
    validation_error: str | None = None,
) -> dict[str, Any]:
    decisions_by_stock = {
        str(item.get("stock_id") or "").strip().upper(): item
        for item in list(payload.get("stock_decisions") or [])
        if str(item.get("stock_id") or "").strip()
    }
    decisions = list(decisions_by_stock.values())
    family_gates = dict(((payload.get("evidence_policy") or {}).get("family_gates") or {}))
    families: list[dict[str, Any]] = []
    for family in list(payload.get("families") or []):
        selections = [
            item
            for item in list(family.get("selections") or [])
            if item.get("selected_strategy_id")
        ]
        family_id = str(family.get("family") or "")
        families.append(
            {
                "family": family_id,
                "direction": family.get("direction"),
                "status": family.get("status"),
                "latest_selected_strategy_id": (
                    selections[-1].get("selected_strategy_id") if selections else None
                ),
                "metrics": family.get("metrics") or {},
                "robustness": family.get("robustness") or {},
                "horizons": family.get("horizons") or {},
                "evidence_gate": family_gates.get(family_id) or {},
            }
        )

    expected = {str(stock_id).strip().upper() for stock_id in stock_ids if str(stock_id).strip()}
    observed = set(decisions_by_stock)
    market_views = [item.get("market_view") or {} for item in decisions]
    return {
        "status": "failed" if validation_error else "passed",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "payload": {
            "status": payload.get("status"),
            "model_version": payload.get("model_version"),
            "as_of": payload.get("as_of"),
        },
        "database": {
            "filename": database_name,
            "size_bytes": int(database_size_bytes),
            "sha256": database_sha256,
            "open_mode": "mode=ro + PRAGMA query_only=ON",
            "unchanged": bool(database_unchanged),
        },
        "universe": {
            "stock_count": len(stock_ids),
            "decision_count": len(decisions_by_stock),
            "missing_decision_count": len(expected - observed),
            "unexpected_decision_count": len(observed - expected),
        },
        "validation": validation or {},
        "validation_error": validation_error,
        "evidence_policy": payload.get("evidence_policy") or {},
        "decisions": {
            "current_signal_count": int(payload.get("current_count") or 0),
            "by_decision": _count([str(item.get("decision") or "unknown") for item in decisions]),
            "by_stance": _count([str(view.get("stance") or "unknown") for view in market_views]),
            "by_confidence": _count(
                [str(view.get("confidence") or "unknown") for view in market_views]
            ),
            "by_quality": _count(
                [str(view.get("quality_status") or "normal") for view in market_views]
            ),
        },
        "coverage": payload.get("coverage") or {},
        "families": families,
    }


def _write_json(path: Path, payload: Any, *, pretty: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as target:
        json.dump(
            payload,
            target,
            ensure_ascii=False,
            allow_nan=False,
            indent=2 if pretty else None,
            separators=None if pretty else (",", ":"),
        )
        target.write("\n")


def _markdown_summary(summary: dict[str, Any]) -> str:
    validation = summary.get("validation") or {}
    universe = summary.get("universe") or {}
    evidence = summary.get("evidence_policy") or {}
    database = summary.get("database") or {}
    return "\n".join(
        [
            "## Strategy research validation",
            "",
            f"- Result: **{summary.get('status', 'unknown')}**",
            f"- As of: `{(summary.get('payload') or {}).get('as_of') or 'unknown'}`",
            f"- Market stocks / decisions: `{universe.get('stock_count', 0)}` / `{universe.get('decision_count', 0)}`",
            f"- Ready variants / families: `{validation.get('strategy_lab_ready_variants', 0)}` / `{validation.get('strategy_lab_family_count', 0)}`",
            f"- Actionable families: `{evidence.get('actionable_family_count', 0)}`",
            f"- Actionable long / avoid families: `{evidence.get('actionable_long_family_count', 0)}` / `{evidence.get('actionable_avoid_family_count', 0)}`",
            f"- SQLite read-only and unchanged: `{database.get('unchanged') is True}`",
            *(
                [f"- Error: `{summary.get('validation_error')}`"]
                if summary.get("validation_error")
                else []
            ),
            "",
        ]
    )


def export_strategy_research(
    database_path: str | Path,
    output_dir: str | Path,
    *,
    as_of: date | None = None,
    min_stock_count: int = 1800,
    payload_builder: PayloadBuilder | None = None,
    payload_validator: PayloadValidator | None = None,
    github_step_summary: str | Path | None = None,
) -> dict[str, Any]:
    database = Path(database_path).expanduser().resolve()
    output = Path(output_dir).expanduser().resolve()
    if not database.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {database}")

    database_size = database.stat().st_size
    wal_path = database.with_name(f"{database.name}-wal")
    database_hash_before = _sha256(database)
    wal_hash_before = _sha256(wal_path) if wal_path.is_file() else None
    builder = payload_builder or build_strategy_lab_payload
    validator = payload_validator or validate_strategy_lab_payload
    payload: dict[str, Any] = {}
    stock_ids: list[str] = []
    validation: dict[str, Any] | None = None
    failure: BaseException | None = None
    engine = create_read_only_engine(database)
    try:
        with Session(engine) as db:
            query_only = int(db.execute(text("PRAGMA query_only")).scalar_one() or 0)
            if query_only != 1:
                raise RuntimeError("strategy research session is not query-only")
            stock_ids = all_market_stock_ids(db)
            if len(stock_ids) < max(0, int(min_stock_count)):
                raise RuntimeError(
                    "strategy research market universe failed: "
                    f"found {len(stock_ids)} stocks, require at least {int(min_stock_count)}"
                )
            payload = builder(db, as_of)
            _write_json(output / "strategy-research-full.json", payload, pretty=False)
            validation = validator(payload, len(stock_ids), stock_ids)
    except BaseException as exc:  # Preserve diagnostics before re-raising.
        failure = exc
    finally:
        engine.dispose()

    database_hash_after = _sha256(database)
    wal_hash_after = _sha256(wal_path) if wal_path.is_file() else None
    database_unchanged = (
        database_hash_before == database_hash_after
        and wal_hash_before == wal_hash_after
    )
    if not database_unchanged and failure is None:
        failure = RuntimeError("read-only strategy research changed the SQLite database")
    summary = summarize_strategy_payload(
        payload,
        stock_ids=stock_ids,
        validation=validation,
        database_name=database.name,
        database_size_bytes=database_size,
        database_sha256=database_hash_before,
        database_unchanged=database_unchanged,
        validation_error=str(failure)[:1000] if failure else None,
    )
    _write_json(output / "strategy-research-summary.json", summary, pretty=True)
    if github_step_summary:
        step_summary = Path(github_step_summary)
        step_summary.parent.mkdir(parents=True, exist_ok=True)
        with step_summary.open("a", encoding="utf-8", newline="\n") as target:
            target.write(_markdown_summary(summary))
    if failure is not None:
        raise failure
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build and validate a market-wide strategy payload from SQLite without writes."
    )
    parser.add_argument("--database", default="chip_strategy.db", help="SQLite cache to read")
    parser.add_argument(
        "--output-dir",
        default="artifacts/strategy-research",
        help="Directory for compact summary and full payload JSON",
    )
    parser.add_argument("--as-of", help="Optional YYYY-MM-DD research cutoff")
    parser.add_argument("--min-stock-count", type=int, default=1800)
    parser.add_argument("--github-step-summary", help="Optional GitHub Actions step-summary path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    research_date = date.fromisoformat(args.as_of) if args.as_of else None
    summary = export_strategy_research(
        args.database,
        args.output_dir,
        as_of=research_date,
        min_stock_count=max(0, args.min_stock_count),
        github_step_summary=args.github_step_summary,
    )
    print(
        "[strategy-research] "
        f"status={summary['status']} as_of={summary['payload'].get('as_of')} "
        f"stocks={summary['universe']['stock_count']} "
        f"decisions={summary['universe']['decision_count']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
