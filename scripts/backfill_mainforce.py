#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text

from backend.database import SessionLocal, init_database_schema
from backend.services.refresh_pipeline import latest_kline_date, mainforce_history_coverage
from backend.services.scheduled_refresh import taipei_today
from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL


DEFAULT_MISS_COOLDOWN_DAYS = 30
_PERSISTENT_SKIP_REASONS = frozenset({"empty_snapshot", "untrusted_snapshot_no_activity"})


def ensure_miss_audit_table(db) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS mainforce_history_miss (
              stock_id TEXT NOT NULL,
              date TEXT NOT NULL,
              reason TEXT NOT NULL,
              attempted_at TEXT NOT NULL,
              PRIMARY KEY (stock_id, date)
            )
            """
        )
    )
    db.commit()


def _active_miss_dates(
    db,
    stock_ids: list[str],
    *,
    start_date: date,
    end_date: date,
    cooldown_cutoff: date,
) -> dict[str, set[date]]:
    if not stock_ids:
        return {}
    ensure_miss_audit_table(db)
    misses: dict[str, set[date]] = {}
    chunk_size = 450
    for idx in range(0, len(stock_ids), chunk_size):
        chunk = stock_ids[idx : idx + chunk_size]
        placeholders = ",".join(f":s{n}" for n in range(len(chunk)))
        params: dict[str, Any] = {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "cutoff": cooldown_cutoff.isoformat(),
        }
        for n, sid in enumerate(chunk):
            params[f"s{n}"] = sid
        rows = db.execute(
            text(
                f"""
                SELECT stock_id, date
                FROM mainforce_history_miss
                WHERE stock_id IN ({placeholders})
                  AND date BETWEEN :start AND :end
                  AND attempted_at >= :cutoff
                """
            ),
            params,
        ).fetchall()
        for sid, raw_date in rows:
            try:
                parsed = (
                    raw_date
                    if isinstance(raw_date, date)
                    else date.fromisoformat(str(raw_date)[:10])
                )
            except (TypeError, ValueError):
                continue
            misses.setdefault(str(sid), set()).add(parsed)
    return misses


def _missing_valid_kline_dates(
    db,
    stock_ids: list[str],
    *,
    start_date: date,
    end_date: date,
) -> dict[str, list[date]]:
    if not stock_ids:
        return {}
    missing: dict[str, list[date]] = {}
    chunk_size = 450
    for idx in range(0, len(stock_ids), chunk_size):
        chunk = stock_ids[idx : idx + chunk_size]
        placeholders = ",".join(f":s{n}" for n in range(len(chunk)))
        params: dict[str, Any] = {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
        }
        for n, sid in enumerate(chunk):
            params[f"s{n}"] = sid
        rows = db.execute(
            text(
                f"""
                SELECT k.stock_id, k.date
                FROM kline_technical k
                WHERE k.stock_id IN ({placeholders})
                  AND k.date BETWEEN :start AND :end
                  AND k.open IS NOT NULL AND k.high IS NOT NULL
                  AND k.low IS NOT NULL AND k.close IS NOT NULL
                  AND k.volume IS NOT NULL
                  AND k.open > 0 AND k.high > 0 AND k.low > 0
                  AND k.close > 0 AND k.volume > 0
                  AND NOT EXISTS (
                    SELECT 1 FROM daily_chip d
                    WHERE d.stock_id = k.stock_id AND d.date = k.date
                  )
                ORDER BY k.stock_id, k.date
                """
            ),
            params,
        ).fetchall()
        for sid, raw_date in rows:
            try:
                parsed = (
                    raw_date
                    if isinstance(raw_date, date)
                    else date.fromisoformat(str(raw_date)[:10])
                )
            except (TypeError, ValueError):
                continue
            missing.setdefault(str(sid), []).append(parsed)
    return missing


def _non_cooldown_spans(
    missing_dates: list[date],
    cooldown_dates: set[date],
) -> list[tuple[date, date]]:
    """Split missing dates into spans that never enclose a cooldown-missed date."""
    spans: list[tuple[date, date]] = []
    span_start: date | None = None
    span_end: date | None = None
    for day in sorted(set(missing_dates)):
        if day in cooldown_dates:
            if span_start is not None and span_end is not None:
                spans.append((span_start, span_end))
                span_start = None
                span_end = None
            continue
        if span_start is None:
            span_start = day
        span_end = day
    if span_start is not None and span_end is not None:
        spans.append((span_start, span_end))
    return spans


def _record_misses(db, details: list[dict[str, Any]], *, attempted_at: str) -> int:
    rows_to_record: list[dict[str, str]] = []
    for row in details:
        sid = str(row.get("stock_id") or "").strip()
        raw_date = str(row.get("date") or "")[:10]
        if not sid or len(raw_date) != 10:
            continue
        error_text = str(row.get("error") or "").strip()
        skipped_text = str(row.get("skipped") or "").strip()
        reason = ""
        if "table is missing" in error_text.lower():
            reason = error_text[:120]
        elif skipped_text in _PERSISTENT_SKIP_REASONS:
            reason = skipped_text[:120]
        if reason:
            rows_to_record.append(
                {
                    "sid": sid,
                    "d": raw_date,
                    "reason": reason,
                    "attempted_at": attempted_at,
                }
            )
    if not rows_to_record:
        return 0
    ensure_miss_audit_table(db)
    db.execute(
        text(
            """
            INSERT INTO mainforce_history_miss (stock_id, date, reason, attempted_at)
            VALUES (:sid, :d, :reason, :attempted_at)
            ON CONFLICT (stock_id, date) DO UPDATE SET
              reason = excluded.reason,
              attempted_at = excluded.attempted_at
            """
        ),
        rows_to_record,
    )
    db.commit()
    return len(rows_to_record)


def backfill_mainforce_batch(
    db,
    *,
    limit: int,
    history_days: int,
    min_days: int,
    miss_cooldown_days: int = DEFAULT_MISS_COOLDOWN_DAYS,
) -> dict[str, Any]:
    today = taipei_today()
    as_of = latest_kline_date(db) or today
    start = as_of - timedelta(days=max(history_days, min_days) * 2)
    # The strict latest loader is the sole authority for the current session
    # because it enforces the volume-aware row floor. Tolerant history backfill
    # must stop before `as_of` so it can never reinsert rejected current rows
    # and poison subsequent warm/incremental production gates.
    history_end = as_of - timedelta(days=1)
    if history_end < start:
        return {
            "status": "already_ready",
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": 0,
            "skipped_cooldown_stocks": 0,
            "rows_inserted": 0,
            "misses_recorded": 0,
            "database_mutated": False,
        }
    rotation = int(as_of.strftime("%W")) * 977 % 10000
    rows = db.execute(
        text(
            f"""
            SELECT s.stock_id
            FROM stock_basic s
            WHERE {FOUR_DIGIT_STOCK_SQL.replace('stock_id', 's.stock_id')}
            """
        )
    ).fetchall()
    all_stock_ids = [str(row[0]) for row in rows]
    coverage = mainforce_history_coverage(
        db,
        all_stock_ids,
        start=start,
        target_days=max(1, min_days),
    )
    raw_candidates = [
        sid
        for sid in all_stock_ids
        if coverage[sid]["target_days"] > 0
        and coverage[sid]["covered_days"] < coverage[sid]["target_days"]
    ]
    raw_candidates.sort(
        key=lambda sid: (
            -(coverage[sid]["target_days"] - coverage[sid]["covered_days"]),
            (int(sid) + rotation) % 10000,
        )
    )

    cooldown_days = max(0, int(miss_cooldown_days))
    cooldown_cutoff = today - timedelta(days=cooldown_days)
    misses_by_stock = (
        _active_miss_dates(
            db,
            raw_candidates,
            start_date=start,
            end_date=history_end,
            cooldown_cutoff=cooldown_cutoff,
        )
        if cooldown_days > 0
        else {}
    )
    missing_by_stock = _missing_valid_kline_dates(
        db,
        raw_candidates,
        start_date=start,
        end_date=history_end,
    )

    spans_by_stock: dict[str, list[tuple[date, date]]] = {}
    eligible_candidates: list[str] = []
    skipped_cooldown_stocks = 0
    for sid in raw_candidates:
        spans = _non_cooldown_spans(
            missing_by_stock.get(sid, []),
            misses_by_stock.get(sid, set()),
        )
        if spans:
            spans_by_stock[sid] = spans
            eligible_candidates.append(sid)
        elif missing_by_stock.get(sid):
            skipped_cooldown_stocks += 1

    stock_ids = eligible_candidates[: max(1, limit)]
    if not stock_ids:
        return {
            "status": "already_ready",
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": 0,
            "skipped_cooldown_stocks": skipped_cooldown_stocks,
            "rows_inserted": 0,
            "misses_recorded": 0,
            "database_mutated": False,
        }

    # Group stocks sharing the exact same single non-cooldown date span to
    # preserve loader batching while skipping every cooldown-missed date.
    grouped_spans: dict[tuple[date, date], list[str]] = {}
    for sid in stock_ids:
        for span_start, span_end in spans_by_stock[sid]:
            grouped_spans.setdefault((span_start, span_end), []).append(sid)

    all_details: list[dict[str, Any]] = []
    loaded_total = 0
    tasks_planned = 0
    tasks_skipped_existing = 0
    for (span_start, span_end), batch_sids in grouped_spans.items():
        batch_result = load_sinotrade_daily_chip_history(
            db,
            batch_sids,
            start_date=span_start,
            end_date=span_end,
            weekdays_only=True,
        )
        loaded_total += int(batch_result.get("loaded_total") or 0)
        tasks_planned += int(batch_result.get("tasks_planned") or 0)
        tasks_skipped_existing += int(batch_result.get("tasks_skipped_existing") or 0)
        all_details.extend(batch_result.get("items") or [])

    misses_recorded = (
        _record_misses(db, all_details, attempted_at=today.isoformat())
        if cooldown_days > 0
        else 0
    )
    return {
        "status": "completed",
        "as_of": str(as_of),
        "history_end_date": str(history_end),
        "stocks": len(stock_ids),
        "stock_ids": stock_ids,
        "skipped_cooldown_stocks": skipped_cooldown_stocks,
        "miss_cooldown_days": cooldown_days,
        "target_min_days": min_days,
        "loaded_total": loaded_total,
        "rows_inserted": loaded_total,
        "misses_recorded": misses_recorded,
        "database_mutated": bool(loaded_total > 0 or misses_recorded > 0),
        "tasks_planned": tasks_planned,
        "tasks_skipped_existing": tasks_skipped_existing,
        "tasks": len(all_details),
        "tasks_loaded": sum(1 for row in all_details if int(row.get("loaded") or 0) > 0),
        "tasks_skipped": sum(1 for row in all_details if row.get("skipped")),
        "tasks_failed": sum(1 for row in all_details if row.get("error")),
        "errors": [row for row in all_details if row.get("error")][:20],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Progressively backfill all-market broker branch history.")
    parser.add_argument("--limit", type=int, default=240)
    parser.add_argument("--history-days", type=int, default=60)
    parser.add_argument("--min-days", type=int, default=60)
    parser.add_argument("--miss-cooldown-days", type=int, default=DEFAULT_MISS_COOLDOWN_DAYS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    init_database_schema()
    db = SessionLocal()
    try:
        result = backfill_mainforce_batch(
            db,
            limit=args.limit,
            history_days=args.history_days,
            min_days=args.min_days,
            miss_cooldown_days=args.miss_cooldown_days,
        )
        serialized = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(serialized, encoding="utf-8")
        print(serialized)
    finally:
        db.close()


if __name__ == "__main__":
    main()
