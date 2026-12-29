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
import math
import re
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


_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_strict_iso_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not _STRICT_ISO_DATE_RE.match(s):
        raise ValueError(f"--as-of must be in strict YYYY-MM-DD format, got {raw!r}")
    try:
        return date.fromisoformat(s)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"--as-of is not a valid calendar date: {raw!r}") from exc


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if type(value).__name__ == "bool_" and getattr(type(value), "__module__", "") == "numpy":
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s)
        return default
    return default


def _sanitize_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    # Handle numpy scalars if present without requiring numpy import.
    mod = getattr(type(value), "__module__", "")
    if mod == "numpy" and hasattr(value, "item"):
        try:
            return _sanitize_json_value(value.item())
        except Exception:
            return None
    return str(value)


def _count(values: list[str]) -> dict[str, int]:
    return dict(sorted(Counter(values).items()))


def summarize_strategy_payload(
    payload: Any,
    *,
    stock_ids: list[str],
    validation: dict[str, Any] | None,
    database_name: str,
    database_size_bytes: int,
    database_sha256: str,
    database_unchanged: bool,
    validation_error: str | None = None,
    open_mode: str = "mode=ro + PRAGMA query_only=ON",
    has_nonempty_wal: bool = False,
    wal_unchanged: bool = True,
    shm_unchanged: bool = True,
) -> dict[str, Any]:
    payload_dict = payload if isinstance(payload, dict) else {}
    raw_decisions = payload_dict.get("stock_decisions")
    decisions_list = raw_decisions if isinstance(raw_decisions, list) else []
    decisions_by_stock: dict[str, dict[str, Any]] = {}
    for item in decisions_list:
        if not isinstance(item, dict):
            continue
        raw_sid = item.get("stock_id")
        if isinstance(raw_sid, str):
            sid = raw_sid.strip().upper()
        elif isinstance(raw_sid, int) and not isinstance(raw_sid, bool):
            sid = str(raw_sid)
        else:
            sid = ""
        if sid:
            decisions_by_stock[sid] = item
    decisions = list(decisions_by_stock.values())

    raw_policy = payload_dict.get("evidence_policy")
    evidence_policy = raw_policy if isinstance(raw_policy, dict) else {}
    raw_gates = evidence_policy.get("family_gates")
    family_gates = dict(raw_gates) if isinstance(raw_gates, dict) else {}

    raw_families = payload_dict.get("families")
    families_list = raw_families if isinstance(raw_families, list) else []
    families: list[dict[str, Any]] = []
    for family in families_list:
        if not isinstance(family, dict):
            continue
        raw_selections = family.get("selections")
        selections_list = raw_selections if isinstance(raw_selections, list) else []
        selections = [
            item
            for item in selections_list
            if isinstance(item, dict) and item.get("selected_strategy_id")
        ]
        family_id = str(family.get("family") or "")
        metrics = family.get("metrics")
        robustness = family.get("robustness")
        horizons = family.get("horizons")
        gate = family_gates.get(family_id)
        families.append(
            {
                "family": family_id,
                "direction": family.get("direction"),
                "status": family.get("status"),
                "latest_selected_strategy_id": (
                    selections[-1].get("selected_strategy_id") if selections else None
                ),
                "metrics": metrics if isinstance(metrics, dict) else {},
                "robustness": robustness if isinstance(robustness, dict) else {},
                "horizons": horizons if isinstance(horizons, dict) else {},
                "evidence_gate": gate if isinstance(gate, dict) else {},
            }
        )

    stock_ids_list = list(stock_ids) if isinstance(stock_ids, (list, tuple, set)) else []
    expected = {str(stock_id).strip().upper() for stock_id in stock_ids_list if str(stock_id).strip()}
    observed = set(decisions_by_stock)
    market_views = [
        item.get("market_view") if isinstance(item.get("market_view"), dict) else {}
        for item in decisions
    ]
    raw_coverage = payload_dict.get("coverage")
    summary = {
        "status": "failed" if validation_error else "passed",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "payload": {
            "status": payload_dict.get("status"),
            "model_version": payload_dict.get("model_version"),
            "as_of": payload_dict.get("as_of"),
        },
        "database": {
            "filename": database_name,
            "size_bytes": _safe_nonneg_int(database_size_bytes, default=0),
            "sha256": database_sha256,
            "open_mode": open_mode,
            "has_nonempty_wal": bool(has_nonempty_wal),
            "wal_unchanged": bool(wal_unchanged),
            "shm_unchanged": bool(shm_unchanged),
            "unchanged": bool(database_unchanged),
        },
        "universe": {
            "stock_count": len(stock_ids_list),
            "decision_count": len(decisions_by_stock),
            "missing_decision_count": len(expected - observed),
            "unexpected_decision_count": len(observed - expected),
        },
        "validation": validation if isinstance(validation, dict) else {},
        "validation_error": validation_error,
        "evidence_policy": evidence_policy,
        "decisions": {
            "current_signal_count": _safe_nonneg_int(payload_dict.get("current_count"), default=0),
            "by_decision": _count([str(item.get("decision") or "unknown") for item in decisions]),
            "by_stance": _count([str(view.get("stance") or "unknown") for view in market_views]),
            "by_confidence": _count(
                [str(view.get("confidence") or "unknown") for view in market_views]
            ),
            "by_quality": _count(
                [str(view.get("quality_status") or "normal") for view in market_views]
            ),
        },
        "coverage": raw_coverage if isinstance(raw_coverage, dict) else {},
        "families": families,
    }
    return _sanitize_json_value(summary)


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
    summary_dict = summary if isinstance(summary, dict) else {}
    validation = summary_dict.get("validation") if isinstance(summary_dict.get("validation"), dict) else {}
    universe = summary_dict.get("universe") if isinstance(summary_dict.get("universe"), dict) else {}
    evidence = summary_dict.get("evidence_policy") if isinstance(summary_dict.get("evidence_policy"), dict) else {}
    database = summary_dict.get("database") if isinstance(summary_dict.get("database"), dict) else {}
    payload_meta = summary_dict.get("payload") if isinstance(summary_dict.get("payload"), dict) else {}
    return "\n".join(
        [
            "## Strategy research validation",
            "",
            f"- Result: **{summary_dict.get('status', 'unknown')}**",
            f"- As of: `{payload_meta.get('as_of') or 'unknown'}`",
            f"- Market stocks / decisions: `{universe.get('stock_count', 0)}` / `{universe.get('decision_count', 0)}`",
            f"- Ready variants / families: `{validation.get('strategy_lab_ready_variants', 0)}` / `{validation.get('strategy_lab_family_count', 0)}`",
            f"- Actionable families: `{evidence.get('actionable_family_count', 0)}`",
            f"- Actionable long / avoid families: `{evidence.get('actionable_long_family_count', 0)}` / `{evidence.get('actionable_avoid_family_count', 0)}`",
            f"- SQLite read-only and unchanged: `{database.get('unchanged') is True}`",
            *(
                [f"- Error: `{summary_dict.get('validation_error')}`"]
                if summary_dict.get("validation_error")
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
    shm_path = database.with_name(f"{database.name}-shm")
    has_nonempty_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    open_mode = (
        "mode=ro + PRAGMA query_only=ON"
        if has_nonempty_wal
        else "mode=ro&immutable=1 + PRAGMA query_only=ON"
    )
    database_hash_before = _sha256(database)
    wal_hash_before = _sha256(wal_path) if wal_path.is_file() else None
    shm_hash_before = _sha256(shm_path) if shm_path.is_file() else None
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
    shm_hash_after = _sha256(shm_path) if shm_path.is_file() else None
    db_unchanged = database_hash_before == database_hash_after
    wal_unchanged = wal_hash_before == wal_hash_after
    shm_unchanged = shm_hash_before == shm_hash_after
    if has_nonempty_wal:
        database_unchanged = db_unchanged and wal_unchanged
    else:
        database_unchanged = db_unchanged and wal_unchanged and shm_unchanged
    if not database_unchanged and failure is None:
        failure = RuntimeError(
            "read-only strategy research changed the SQLite database or sidecar "
            f"(db_unchanged={db_unchanged}, wal_unchanged={wal_unchanged}, shm_unchanged={shm_unchanged})"
        )
    summary = summarize_strategy_payload(
        payload,
        stock_ids=stock_ids,
        validation=validation,
        database_name=database.name,
        database_size_bytes=database_size,
        database_sha256=database_hash_before,
        database_unchanged=database_unchanged,
        validation_error=str(failure)[:1000] if failure else None,
        open_mode=open_mode,
        has_nonempty_wal=has_nonempty_wal,
        wal_unchanged=wal_unchanged,
        shm_unchanged=shm_unchanged,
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
    research_date = _parse_strict_iso_date(args.as_of) if args.as_of is not None else None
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
