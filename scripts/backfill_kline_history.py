#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
import math
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.config import get_settings
from backend.services.data_loader import get_finmind_api, load_kline
from backend.services.public_data_loader import _recompute_kline_indicators
from backend.services.refresh_pipeline import latest_kline_date
from backend.services.scheduled_refresh import taipei_today
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL


# A completed audit row is used to remove a symbol from future rotations, so
# first/last dates alone are not sufficient: a truncated provider response can
# contain just a few widely separated dates.  Prefer the broad-market calendar
# already present in SQLite (which naturally excludes market holidays).  The
# weekday fallback is deliberately looser because it also includes holidays.
_MIN_MARKET_CALENDAR_STOCKS = 20
_MARKET_CALENDAR_BREADTH_RATIO = 0.05
_MIN_MARKET_SESSION_COVERAGE = 0.80
_MIN_WEEKDAY_COVERAGE = 0.70
_MIN_LONG_CALENDAR_DENSITY = 0.60
_SHORT_CALENDAR_WINDOW_DAYS = 45
DEFAULT_PARTIAL_RETRY_COOLDOWN_DAYS = 21


def ensure_history_audit_table(db) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS kline_history_backfill (
              stock_id TEXT PRIMARY KEY,
              source TEXT NOT NULL,
              start_date TEXT NOT NULL,
              end_date TEXT NOT NULL,
              rows_before INTEGER NOT NULL,
              rows_after INTEGER NOT NULL,
              status TEXT NOT NULL,
              attempted_at TEXT NOT NULL
            )
            """
        )
    )
    db.commit()


def select_candidates(
    db,
    *,
    limit: int,
    target_bars: int,
    partial_retry_cooldown_days: int = 0,
    reference_date: date | None = None,
) -> list[str]:
    ensure_history_audit_table(db)
    stock_columns = {
        str(column["name"])
        for column in inspect(db.bind).get_columns("stock_basic")
    }
    # Older listings can contribute materially more missing history, so finish
    # those first during the one-time market-wide pass.  Legacy/local fixtures
    # may not have list_date; the earliest existing candle is a safe fallback.
    # This expression is applied only to never-attempted symbols, leaving the
    # oldest-attempt-first retry rotation unchanged.
    listing_priority = (
        "COALESCE(s.list_date, k.first_date, '9999-12-31')"
        if "list_date" in stock_columns
        else "COALESCE(k.first_date, '9999-12-31')"
    )
    cooldown_clause = ""
    params: dict[str, Any] = {"target_bars": target_bars, "limit": max(1, limit)}
    if partial_retry_cooldown_days > 0:
        today = reference_date or taipei_today()
        cooldown_cutoff = (today - timedelta(days=int(partial_retry_cooldown_days))).isoformat()
        cooldown_clause = (
            "AND ("
            "  a.stock_id IS NULL"
            "  OR NOT ("
            "    a.status = 'partial_retry'"
            "    AND a.rows_after <= a.rows_before"
            "    AND a.attempted_at >= :cooldown_cutoff"
            "  )"
            ")"
        )
        params["cooldown_cutoff"] = cooldown_cutoff
    rows = db.execute(
        text(
            f"""
            SELECT s.stock_id, COALESCE(k.rows_n, 0) AS rows_n
            FROM stock_basic s
            LEFT JOIN (
              SELECT stock_id, COUNT(*) AS rows_n, MIN(date) AS first_date
              FROM kline_technical
              WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
              GROUP BY stock_id
            ) k ON k.stock_id=s.stock_id
            LEFT JOIN kline_history_backfill a ON a.stock_id=s.stock_id
            WHERE {FOUR_DIGIT_STOCK_SQL.replace('stock_id', 's.stock_id')}
              AND COALESCE(k.rows_n, 0) < :target_bars
              AND (
                a.stock_id IS NULL
                OR a.status NOT IN ('complete', 'full_range_complete', 'recent_listing_complete')
              )
              {cooldown_clause}
            -- Finish the first pass across the market before retrying partial
            -- or failed symbols, otherwise one permanently unavailable symbol
            -- can occupy the same low-id batch every week. Within that first
            -- pass, older listings have the largest recoverable history and
            -- therefore run before recent listings.
            ORDER BY CASE WHEN a.stock_id IS NULL THEN 0 ELSE 1 END,
                     CASE WHEN a.stock_id IS NULL THEN {listing_priority} END,
                     COALESCE(a.attempted_at, ''), COALESCE(k.rows_n, 0), s.stock_id
            LIMIT :limit
            """
        ),
        params,
    ).fetchall()
    return [str(row[0]) for row in rows]


def _valid_rows(db, stock_id: str) -> int:
    return int(
        db.execute(
            text(
                """
                SELECT COUNT(*) FROM kline_technical
                WHERE stock_id=:sid
                  AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                  AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
                """
            ),
            {"sid": stock_id},
        ).scalar()
        or 0
    )


def _valid_rows_between(db, stock_id: str, start_date: date, end_date: date) -> int:
    return int(
        db.execute(
            text(
                """
                SELECT COUNT(*) FROM kline_technical
                WHERE stock_id=:sid AND date BETWEEN :start AND :end
                  AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                  AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
                """
            ),
            {"sid": stock_id, "start": start_date.isoformat(), "end": end_date.isoformat()},
        ).scalar()
        or 0
    )


def _market_session_dates(db, start_date: date, end_date: date) -> list[date]:
    """Return dates backed by enough stocks to act as a market calendar.

    A tiny/local database is intentionally not treated as a calendar: otherwise
    two sparse rows for one stock would become both the numerator and expected
    denominator and incorrectly look complete.
    """

    universe = int(
        db.execute(
            text(
                f"""
                SELECT COUNT(*) FROM stock_basic
                WHERE {FOUR_DIGIT_STOCK_SQL}
                """
            )
        ).scalar()
        or 0
    )
    if universe < _MIN_MARKET_CALENDAR_STOCKS:
        return []
    minimum_breadth = max(
        10,
        int(math.ceil(universe * _MARKET_CALENDAR_BREADTH_RATIO)),
    )
    rows = db.execute(
        text(
            """
            SELECT date
            FROM kline_technical
            WHERE date BETWEEN :start AND :end
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
            GROUP BY date
            HAVING COUNT(DISTINCT stock_id) >= :minimum_breadth
            ORDER BY date
            """
        ),
        {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "minimum_breadth": minimum_breadth,
        },
    ).fetchall()
    parsed: list[date] = []
    for (value,) in rows:
        try:
            parsed.append(value if isinstance(value, date) else date.fromisoformat(str(value)[:10]))
        except (TypeError, ValueError):
            continue
    return parsed


def _weekday_count(start_date: date, end_date: date) -> int:
    if end_date < start_date:
        return 0
    days = (end_date - start_date).days + 1
    full_weeks, remainder = divmod(days, 7)
    weekdays = full_weeks * 5
    for offset in range(remainder):
        if (start_date.weekday() + offset) % 7 < 5:
            weekdays += 1
    return weekdays


def _session_coverage_is_complete(
    *,
    valid_rows: int,
    start_date: date,
    end_date: date,
    market_sessions: list[date],
) -> bool:
    """Check usable-candle density without demanding an exact 2,520 rows."""

    weekdays = _weekday_count(start_date, end_date)
    if valid_rows <= 0 or weekdays <= 0:
        return False
    relevant_sessions = [d for d in market_sessions if start_date <= d <= end_date]
    span_days = (end_date - start_date).days + 1
    calendar_reaches_start = bool(
        relevant_sessions and relevant_sessions[0] <= start_date + timedelta(days=21)
    )
    calendar_is_current = bool(
        relevant_sessions and relevant_sessions[-1] >= end_date - timedelta(days=14)
    )
    # For long windows, reject a globally sparse cache as a calendar.  Short
    # windows may legitimately contain a Lunar New Year closure, so a broad
    # market calendar that reaches both ends remains authoritative there.
    calendar_has_density = (
        span_days <= _SHORT_CALENDAR_WINDOW_DAYS
        or len(relevant_sessions) >= math.ceil(weekdays * _MIN_LONG_CALENDAR_DENSITY)
    )
    if calendar_reaches_start and calendar_is_current and calendar_has_density:
        required = max(1, math.ceil(len(relevant_sessions) * _MIN_MARKET_SESSION_COVERAGE))
    else:
        required = max(1, math.ceil(weekdays * _MIN_WEEKDAY_COVERAGE))
    return valid_rows >= required


def _history_bounds(db, stock_id: str) -> tuple[date | None, date | None]:
    row = db.execute(
        text(
            """
            SELECT MIN(date), MAX(date) FROM kline_technical
            WHERE stock_id=:sid
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
            """
        ),
        {"sid": stock_id},
    ).fetchone()
    parsed: list[date | None] = []
    for value in (row or (None, None)):
        try:
            parsed.append(value if isinstance(value, date) else date.fromisoformat(str(value)[:10]))
        except (TypeError, ValueError):
            parsed.append(None)
    return parsed[0], parsed[1]


def _listing_date(db, stock_id: str) -> date | None:
    if "list_date" not in {str(column["name"]) for column in inspect(db.bind).get_columns("stock_basic")}:
        return None
    value = db.execute(
        text("SELECT list_date FROM stock_basic WHERE stock_id=:sid"),
        {"sid": stock_id},
    ).scalar()
    try:
        return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def backfill_batch(
    db,
    *,
    limit: int,
    target_bars: int,
    years: int,
    partial_retry_cooldown_days: int = DEFAULT_PARTIAL_RETRY_COOLDOWN_DAYS,
) -> dict[str, Any]:
    today = taipei_today()
    as_of = latest_kline_date(db) or today
    start = as_of - timedelta(days=max(1, years) * 366)
    stock_ids = select_candidates(
        db,
        limit=limit,
        target_bars=target_bars,
        partial_retry_cooldown_days=max(0, int(partial_retry_cooldown_days)),
        reference_date=today,
    )
    market_sessions = _market_session_dates(db, start, as_of) if stock_ids else []
    items: list[dict[str, Any]] = []
    successful: list[str] = []
    touched: list[str] = []
    rows_inserted = 0
    attempted_at = today.isoformat()
    finmind_api = get_finmind_api() if stock_ids else None
    for stock_id in stock_ids:
        before = _valid_rows(db, stock_id)
        try:
            loaded = int(load_kline(db, stock_id, start, as_of, api=finmind_api) or 0)
            after = _valid_rows(db, stock_id)
            delta_rows = max(0, after - before)
            rows_inserted += delta_rows
            if delta_rows > 0:
                touched.append(stock_id)
            first_date, last_date = _history_bounds(db, stock_id)
            list_date = _listing_date(db, stock_id)
            history_is_current = last_date is not None and last_date >= as_of - timedelta(days=14)
            full_window_rows = _valid_rows_between(db, stock_id, start, as_of)
            full_window_complete = _session_coverage_is_complete(
                valid_rows=full_window_rows,
                start_date=start,
                end_date=as_of,
                market_sessions=market_sessions,
            )
            recent_window_rows = 0
            recent_window_complete = False
            if first_date is not None and list_date is not None and list_date > start:
                # Use the first actual quote as the density boundary.  This
                # avoids penalising a legitimate delay between the official
                # listing date and first usable quote, while a sparse first +
                # latest response still fails across the remaining span.
                recent_window_rows = _valid_rows_between(db, stock_id, first_date, as_of)
                recent_window_complete = _session_coverage_is_complete(
                    valid_rows=recent_window_rows,
                    start_date=first_date,
                    end_date=as_of,
                    market_sessions=market_sessions,
                )
            if after >= target_bars and history_is_current and full_window_complete:
                status = "complete"
                successful.append(stock_id)
            elif (
                first_date is not None
                and first_date <= start + timedelta(days=60)
                and history_is_current
                and after >= min(target_bars, 1280)
                and full_window_complete
            ):
                status = "full_range_complete"
                successful.append(stock_id)
            elif (
                list_date is not None
                and list_date > start
                and first_date is not None
                and first_date <= list_date + timedelta(days=60)
                and history_is_current
                and recent_window_complete
            ):
                status = "recent_listing_complete"
                successful.append(stock_id)
            elif loaded <= 0:
                status = "failed"
            else:
                # Do not silently label an old, genuinely partial history as a
                # recent listing. It remains eligible for a later retry after
                # its cooldown window.
                status = "partial_retry"
        except Exception as exc:
            db.rollback()
            loaded = 0
            after = _valid_rows(db, stock_id)
            status = "failed"
            error = str(exc)[:240]
        else:
            error = ""
        db.execute(
            text(
                """
                INSERT INTO kline_history_backfill(
                  stock_id, source, start_date, end_date, rows_before, rows_after, status, attempted_at
                ) VALUES (:sid, 'finmind_taiwan_stock_price', :start, :end, :before, :after, :status, :attempted_at)
                ON CONFLICT(stock_id) DO UPDATE SET
                  source=excluded.source, start_date=excluded.start_date, end_date=excluded.end_date,
                  rows_before=excluded.rows_before, rows_after=excluded.rows_after,
                  status=excluded.status, attempted_at=excluded.attempted_at
                """
            ),
            {
                "sid": stock_id,
                "start": start.isoformat(),
                "end": as_of.isoformat(),
                "before": before,
                "after": after,
                "status": status,
                "attempted_at": attempted_at,
            },
        )
        db.commit()
        items.append(
            {
                "stock_id": stock_id,
                "rows_before": before,
                "rows_after": after,
                "loaded": loaded,
                "status": status,
                "error": error,
            }
        )
    if touched:
        _recompute_kline_indicators(db, list(dict.fromkeys(touched)))
    remaining = len(
        select_candidates(
            db,
            limit=100_000,
            target_bars=target_bars,
            partial_retry_cooldown_days=max(0, int(partial_retry_cooldown_days)),
            reference_date=today,
        )
    )
    return {
        "status": "completed" if stock_ids else "already_ready",
        "as_of": as_of.isoformat(),
        "start": start.isoformat(),
        "target_bars": target_bars,
        "partial_retry_cooldown_days": max(0, int(partial_retry_cooldown_days)),
        "stocks": len(stock_ids),
        "successful": len(successful),
        "rows_inserted": rows_inserted,
        "database_mutated": bool(stock_ids),
        "remaining_candidates": remaining,
        "items": items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Progressively backfill ten-year Taiwan K-line history.")
    parser.add_argument("--limit", type=int, default=240)
    parser.add_argument("--target-bars", type=int, default=2520)
    parser.add_argument("--years", type=int, default=10)
    parser.add_argument(
        "--retry-cooldown-days",
        type=int,
        default=DEFAULT_PARTIAL_RETRY_COOLDOWN_DAYS,
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    init_database_schema()
    db = SessionLocal()
    try:
        requested_limit = max(1, args.limit)
        effective_limit = requested_limit if get_settings().finmind_token else min(requested_limit, 240)
        result = backfill_batch(
            db,
            limit=effective_limit,
            target_bars=max(1280, args.target_bars),
            years=max(5, args.years),
            partial_retry_cooldown_days=max(0, int(args.retry_cooldown_days)),
        )
        result["requested_limit"] = requested_limit
        result["effective_limit"] = effective_limit
        serialized = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(serialized, encoding="utf-8")
        print(serialized)
    finally:
        db.close()


if __name__ == "__main__":
    main()
