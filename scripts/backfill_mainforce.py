#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import inspect as sa_inspect, text

from backend.database import SessionLocal, init_database_schema
from backend.services.data_quality import (
    MAINFORCE_HISTORY_AUDIT_LOOKBACK_SESSIONS,
    MAINFORCE_HISTORY_MIN_COVERAGE_RATIO,
    MAINFORCE_HISTORY_SEVERE_GAP_RATIO,
    _four_digit_stock_sql,
    _valid_kline_sql,
    audit_mainforce_history_coverage,
)
from backend.services.refresh_pipeline import latest_kline_date, mainforce_history_coverage
from backend.services.scheduled_refresh import taipei_today
from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history


DEFAULT_MISS_COOLDOWN_DAYS = 30
DEFAULT_GAP_LOOKBACK_SESSIONS = MAINFORCE_HISTORY_AUDIT_LOOKBACK_SESSIONS
DEFAULT_GAP_MIN_COVERAGE_RATIO = MAINFORCE_HISTORY_MIN_COVERAGE_RATIO
DEFAULT_GAP_SEVERE_RATIO = MAINFORCE_HISTORY_SEVERE_GAP_RATIO
DEFAULT_GAP_MAX_SESSIONS = 2
DEFAULT_GAP_STOCK_LIMIT = 0
DEFAULT_GAP_MAX_TASKS = 5000
OUTAGE_SUPPRESS_MIN_TASKS = 50
OUTAGE_SUPPRESS_MISS_RATIO = 0.50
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


def _has_miss_audit_table(db) -> bool:
    try:
        return bool(sa_inspect(db.get_bind()).has_table("mainforce_history_miss"))
    except Exception:
        return False


def _parse_target_dates(raw_values: Sequence[str | date] | None) -> list[date]:
    if not raw_values:
        return []
    parsed: list[date] = []
    for entry in raw_values:
        if isinstance(entry, date):
            parsed.append(entry)
            continue
        for token in str(entry or "").split(","):
            cleaned = token.strip()
            if not cleaned:
                continue
            try:
                parsed.append(date.fromisoformat(cleaned))
            except ValueError as exc:
                raise ValueError(f"invalid target date {cleaned!r}; expected YYYY-MM-DD") from exc
    return sorted(set(parsed), reverse=True)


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
    if not _has_miss_audit_table(db):
        return {}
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


def _active_miss_stocks_for_date(
    db,
    stock_ids: list[str],
    *,
    target_date: date,
    cooldown_cutoff: date,
) -> set[str]:
    if not stock_ids or not _has_miss_audit_table(db):
        return set()
    skipped: set[str] = set()
    chunk_size = 450
    for idx in range(0, len(stock_ids), chunk_size):
        chunk = stock_ids[idx : idx + chunk_size]
        placeholders = ",".join(f":s{n}" for n in range(len(chunk)))
        params: dict[str, Any] = {
            "d": target_date.isoformat(),
            "cutoff": cooldown_cutoff.isoformat(),
        }
        for n, sid in enumerate(chunk):
            params[f"s{n}"] = sid
        rows = db.execute(
            text(
                f"""
                SELECT stock_id
                FROM mainforce_history_miss
                WHERE date = :d
                  AND stock_id IN ({placeholders})
                  AND attempted_at >= :cutoff
                """
            ),
            params,
        ).fetchall()
        skipped.update(str(row[0]) for row in rows if row and row[0] is not None)
    return skipped


def _missing_stocks_for_date(db, target_date: date) -> list[str]:
    four_digit = _four_digit_stock_sql(db, "s")
    valid_kline = _valid_kline_sql("k")
    rows = db.execute(
        text(
            f"""
            SELECT k.stock_id
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id = k.stock_id
            WHERE k.date = :d
              AND {four_digit}
              AND {valid_kline}
              AND NOT EXISTS (
                SELECT 1 FROM daily_chip d
                WHERE d.stock_id = k.stock_id AND d.date = k.date
              )
            ORDER BY k.stock_id
            """
        ),
        {"d": target_date.isoformat()},
    ).fetchall()
    return [str(row[0]) for row in rows if row and row[0] is not None]


def _session_kline_and_chip_counts(db, target_date: date) -> tuple[int, int]:
    four_digit = _four_digit_stock_sql(db, "s")
    valid_kline = _valid_kline_sql("k")
    d_iso = target_date.isoformat()
    kline_n = int(
        db.execute(
            text(
                f"""
                SELECT COUNT(DISTINCT k.stock_id)
                FROM kline_technical k
                JOIN stock_basic s ON s.stock_id = k.stock_id
                WHERE k.date = :d
                  AND {four_digit}
                  AND {valid_kline}
                """
            ),
            {"d": d_iso},
        ).scalar()
        or 0
    )
    chip_n = int(
        db.execute(
            text(
                f"""
                SELECT COUNT(DISTINCT d.stock_id)
                FROM daily_chip d
                JOIN kline_technical k ON k.stock_id = d.stock_id AND k.date = d.date
                JOIN stock_basic s ON s.stock_id = d.stock_id
                WHERE d.date = :d
                  AND {four_digit}
                  AND {valid_kline}
                  AND (COALESCE(d.buy, 0) > 0 OR COALESCE(d.sell, 0) > 0)
                """
            ),
            {"d": d_iso},
        ).scalar()
        or 0
    )
    return kline_n, chip_n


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
    valid_kline = _valid_kline_sql("k")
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
                  AND {valid_kline}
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


def _clear_recovered_misses(db, details: list[dict[str, Any]]) -> int:
    recovered_pairs = sorted(
        {
            (str(row.get("stock_id") or "").strip(), str(row.get("date") or "")[:10])
            for row in details
            if int(row.get("loaded") or 0) > 0
            and str(row.get("stock_id") or "").strip()
            and len(str(row.get("date") or "")[:10]) == 10
        }
    )
    if not recovered_pairs or not _has_miss_audit_table(db):
        return 0
    cleared = 0
    for sid, d_iso in recovered_pairs:
        res = db.execute(
            text(
                "DELETE FROM mainforce_history_miss WHERE stock_id = :sid AND date = :d"
            ),
            {"sid": sid, "d": d_iso},
        )
        if res.rowcount and res.rowcount > 0:
            cleared += int(res.rowcount)
    if cleared > 0:
        db.commit()
    return cleared


def _record_misses(
    db,
    details: list[dict[str, Any]],
    *,
    attempted_at: str,
    suppress_outage_min_tasks: int = OUTAGE_SUPPRESS_MIN_TASKS,
    suppress_outage_ratio: float = OUTAGE_SUPPRESS_MISS_RATIO,
) -> tuple[int, list[str]]:
    totals_by_date: dict[str, int] = {}
    misses_by_date: dict[str, list[dict[str, str]]] = {}
    for row in details:
        sid = str(row.get("stock_id") or "").strip()
        raw_date = str(row.get("date") or "")[:10]
        if not sid or len(raw_date) != 10:
            continue
        totals_by_date[raw_date] = totals_by_date.get(raw_date, 0) + 1
        error_text = str(row.get("error") or "").strip()
        skipped_text = str(row.get("skipped") or "").strip()
        reason = ""
        if "table is missing" in error_text.lower():
            reason = error_text[:120]
        elif skipped_text in _PERSISTENT_SKIP_REASONS:
            reason = skipped_text[:120]
        if reason:
            misses_by_date.setdefault(raw_date, []).append(
                {
                    "sid": sid,
                    "d": raw_date,
                    "reason": reason,
                    "attempted_at": attempted_at,
                }
            )

    outage_suppressed_dates: list[str] = []
    rows_to_record: list[dict[str, str]] = []
    for d_iso, miss_rows in sorted(misses_by_date.items()):
        total_n = totals_by_date.get(d_iso, len(miss_rows))
        if (
            suppress_outage_min_tasks > 0
            and total_n >= suppress_outage_min_tasks
            and (len(miss_rows) / max(1, total_n)) > suppress_outage_ratio
        ):
            outage_suppressed_dates.append(d_iso)
            continue
        rows_to_record.extend(miss_rows)

    if not rows_to_record:
        return 0, outage_suppressed_dates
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
    return len(rows_to_record), outage_suppressed_dates


def backfill_mainforce_batch(
    db,
    *,
    limit: int,
    history_days: int,
    min_days: int,
    miss_cooldown_days: int = DEFAULT_MISS_COOLDOWN_DAYS,
    target_dates: Sequence[str | date] | None = None,
    gap_lookback_sessions: int = DEFAULT_GAP_LOOKBACK_SESSIONS,
    gap_min_coverage_ratio: float = DEFAULT_GAP_MIN_COVERAGE_RATIO,
    gap_severe_ratio: float = DEFAULT_GAP_SEVERE_RATIO,
    gap_max_sessions: int = DEFAULT_GAP_MAX_SESSIONS,
    gap_stock_limit: int = DEFAULT_GAP_STOCK_LIMIT,
    gap_max_tasks: int = DEFAULT_GAP_MAX_TASKS,
    ignore_cooldown: bool = False,
    audit_only: bool = False,
    min_session_kline_stocks: int | None = None,
) -> dict[str, Any]:
    today = taipei_today()
    as_of = latest_kline_date(db) or today
    start = as_of - timedelta(days=max(history_days, min_days) * 2)
    # The strict latest loader is the sole authority for the current session
    # because it enforces the volume-aware row floor. Tolerant history backfill
    # must stop before `as_of` so it can never reinsert rejected current rows
    # and poison subsequent warm/incremental production gates.
    history_end = as_of - timedelta(days=1)
    cooldown_days = 0 if ignore_cooldown else max(0, int(miss_cooldown_days))

    parsed_target_dates = _parse_target_dates(target_dates)
    for target_day in parsed_target_dates:
        if target_day >= as_of:
            raise ValueError(
                f"target date {target_day.isoformat()} must be earlier than as_of "
                f"{as_of.isoformat()}; latest session is owned by the strict mainforce loader"
            )

    audit_lookback = (
        max(1, int(gap_lookback_sessions))
        if (int(gap_lookback_sessions or 0) > 0 or audit_only)
        else 0
    )

    def _run_audit() -> dict[str, Any] | None:
        if audit_lookback <= 0:
            return None
        return audit_mainforce_history_coverage(
            db,
            lookback_sessions=audit_lookback,
            min_coverage_ratio=gap_min_coverage_ratio,
            severe_gap_ratio=gap_severe_ratio,
            min_session_kline_stocks=min_session_kline_stocks,
            as_of=as_of,
            include_as_of=False,
        )

    audit_before = _run_audit()
    detected_gap_dates = list((audit_before or {}).get("incomplete_dates") or [])

    if audit_only:
        return {
            "status": "audit_only",
            "mode": "audit_only",
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": 0,
            "stock_ids": [],
            "skipped_cooldown_stocks": 0,
            "miss_cooldown_days": cooldown_days,
            "target_min_days": min_days,
            "loaded_total": 0,
            "rows_inserted": 0,
            "misses_recorded": 0,
            "misses_cleared": 0,
            "outage_cooldown_suppressed_dates": [],
            "database_mutated": False,
            "gap_sessions_detected": detected_gap_dates,
            "gap_sessions_targeted": [],
            "gap_repair_summary": [],
            "regular_rotation_stocks": 0,
            "audit_before": audit_before,
            "audit_after": audit_before,
        }

    # Phase 1: Explicit target-date repair OR auto-detected recent historical session gaps.
    # Prioritize missing stocks on under-covered recent trading sessions directly
    # rather than filtering them out via the 60-day count check over a 120-day window.
    session_info_before = {
        str(item["date"]): item for item in (audit_before or {}).get("sessions", [])
    }
    gap_plan: list[tuple[date, str, dict[str, Any] | None]] = []
    explicit_mode = bool(parsed_target_dates)
    if explicit_mode:
        for td in parsed_target_dates:
            gap_plan.append((td, "explicit_target_date", session_info_before.get(td.isoformat())))
        effective_max_sessions = len(gap_plan)
        effective_max_tasks = 0
    elif audit_before and audit_before.get("incomplete_sessions") and int(gap_max_sessions or 0) > 0:
        for item in audit_before["incomplete_sessions"]:
            gap_plan.append(
                (date.fromisoformat(str(item["date"])), str(item["status"]), item)
            )
        effective_max_sessions = max(0, int(gap_max_sessions))
        effective_max_tasks = max(0, int(gap_max_tasks))
    else:
        effective_max_sessions = 0
        effective_max_tasks = 0

    per_session_stock_cap = max(0, int(gap_stock_limit or 0))
    gap_details: list[dict[str, Any]] = []
    gap_loaded_total = 0
    gap_tasks_planned = 0
    gap_tasks_dispatched = 0
    gap_tasks_skipped_existing = 0
    gap_skipped_cooldown_stocks = 0
    gap_stock_ids_ordered: list[str] = []
    gap_stock_ids_seen: set[str] = set()
    gap_sessions_targeted: list[str] = []
    gap_repair_summary: list[dict[str, Any]] = []
    sessions_repaired = 0

    for td, reason, s_info in gap_plan:
        if not explicit_mode:
            if sessions_repaired >= effective_max_sessions:
                break
            if effective_max_tasks > 0 and gap_tasks_dispatched >= effective_max_tasks:
                break

        d_iso = td.isoformat()
        missing_sids = _missing_stocks_for_date(db, td)
        if s_info is not None:
            kline_before = int(s_info.get("kline_stocks") or 0)
            cov_before = int(s_info.get("mainforce_stocks") or 0)
            req_stocks = int(s_info.get("required_stocks") or 0)
        else:
            kline_before, cov_before = _session_kline_and_chip_counts(db, td)
            req_stocks = None

        if ignore_cooldown or cooldown_days == 0:
            cooldown_policy = "bypassed_ignore_cooldown"
            cooldown_sids: set[str] = set()
        elif reason in {"explicit_target_date", "severe_gap"}:
            # A severe market-wide coverage hole (e.g. 29/1945 or 38/1946) or
            # explicit target-date repair must not be blocked by stale 21d/30d
            # cooldown entries from an earlier day's outage/parser bug. Keeping
            # a same-day guard still prevents multi-batch runs on the same day
            # from repeatedly retrying genuinely missing tickers.
            cooldown_policy = "same_day_only"
            cooldown_sids = _active_miss_stocks_for_date(
                db,
                missing_sids,
                target_date=td,
                cooldown_cutoff=today,
            )
        else:
            cooldown_policy = "standard_cooldown"
            cooldown_sids = _active_miss_stocks_for_date(
                db,
                missing_sids,
                target_date=td,
                cooldown_cutoff=today - timedelta(days=cooldown_days),
            )

        eligible_sids = [sid for sid in missing_sids if sid not in cooldown_sids]
        cooldown_skipped = len(missing_sids) - len(eligible_sids)
        gap_skipped_cooldown_stocks += cooldown_skipped

        if per_session_stock_cap > 0:
            eligible_sids = eligible_sids[:per_session_stock_cap]
        if not explicit_mode and effective_max_tasks > 0:
            remaining_tasks = max(0, effective_max_tasks - gap_tasks_dispatched)
            eligible_sids = eligible_sids[:remaining_tasks]

        if not eligible_sids:
            gap_repair_summary.append(
                {
                    "date": d_iso,
                    "reason": reason,
                    "cooldown_policy": cooldown_policy,
                    "kline_stocks": kline_before,
                    "required_stocks": req_stocks,
                    "coverage_before": cov_before,
                    "coverage_after": cov_before,
                    "missing_before": len(missing_sids),
                    "cooldown_skipped": cooldown_skipped,
                    "stocks_targeted": 0,
                    "tasks_planned": 0,
                    "tasks_loaded": 0,
                    "tasks_skipped": 0,
                    "tasks_failed": 0,
                    "rows_inserted": 0,
                }
            )
            continue

        batch_result = load_sinotrade_daily_chip_history(
            db,
            eligible_sids,
            start_date=td,
            end_date=td,
            weekdays_only=True,
        )
        batch_items = list(batch_result.get("items") or [])
        batch_loaded = int(batch_result.get("loaded_total") or 0)
        batch_planned = int(batch_result.get("tasks_planned") or 0)
        batch_skipped_existing = int(batch_result.get("tasks_skipped_existing") or 0)

        gap_loaded_total += batch_loaded
        gap_tasks_planned += batch_planned
        gap_tasks_dispatched += max(batch_planned, len(eligible_sids))
        gap_tasks_skipped_existing += batch_skipped_existing
        gap_details.extend(batch_items)
        gap_sessions_targeted.append(d_iso)
        sessions_repaired += 1

        for sid in eligible_sids:
            if sid not in gap_stock_ids_seen:
                gap_stock_ids_seen.add(sid)
                gap_stock_ids_ordered.append(sid)

        gap_repair_summary.append(
            {
                "date": d_iso,
                "reason": reason,
                "cooldown_policy": cooldown_policy,
                "kline_stocks": kline_before,
                "required_stocks": req_stocks,
                "coverage_before": cov_before,
                "coverage_after": None,
                "missing_before": len(missing_sids),
                "cooldown_skipped": cooldown_skipped,
                "stocks_targeted": len(eligible_sids),
                "tasks_planned": batch_planned,
                "tasks_loaded": sum(1 for row in batch_items if int(row.get("loaded") or 0) > 0),
                "tasks_skipped": sum(1 for row in batch_items if row.get("skipped")),
                "tasks_failed": sum(1 for row in batch_items if row.get("error")),
                "rows_inserted": batch_loaded,
            }
        )

    if explicit_mode or sessions_repaired > 0:
        misses_cleared = _clear_recovered_misses(db, gap_details)
        misses_recorded, outage_suppressed = (
            _record_misses(db, gap_details, attempted_at=today.isoformat())
            if cooldown_days > 0
            else (0, [])
        )
        database_mutated = bool(
            gap_loaded_total > 0 or misses_recorded > 0 or misses_cleared > 0
        )
        audit_after = _run_audit() if database_mutated else audit_before
        session_info_after = {
            str(item["date"]): item for item in (audit_after or {}).get("sessions", [])
        }
        for summary in gap_repair_summary:
            if summary["coverage_after"] is not None:
                continue
            d_iso = summary["date"]
            after_item = session_info_after.get(d_iso)
            if after_item is not None:
                summary["coverage_after"] = int(after_item.get("mainforce_stocks") or 0)
            else:
                _, cov_after = _session_kline_and_chip_counts(db, date.fromisoformat(d_iso))
                summary["coverage_after"] = cov_after

        mode_label = "explicit_target_dates" if explicit_mode else "gap_repair"
        return {
            "status": "completed" if sessions_repaired > 0 else "already_ready",
            "mode": mode_label,
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": len(gap_stock_ids_ordered),
            "stock_ids": gap_stock_ids_ordered,
            "skipped_cooldown_stocks": gap_skipped_cooldown_stocks,
            "miss_cooldown_days": cooldown_days,
            "target_min_days": min_days,
            "loaded_total": gap_loaded_total,
            "rows_inserted": gap_loaded_total,
            "misses_recorded": misses_recorded,
            "misses_cleared": misses_cleared,
            "outage_cooldown_suppressed_dates": outage_suppressed,
            "database_mutated": database_mutated,
            "tasks_planned": gap_tasks_planned,
            "tasks_skipped_existing": gap_tasks_skipped_existing,
            "tasks": len(gap_details),
            "tasks_loaded": sum(1 for row in gap_details if int(row.get("loaded") or 0) > 0),
            "tasks_skipped": sum(1 for row in gap_details if row.get("skipped")),
            "tasks_failed": sum(1 for row in gap_details if row.get("error")),
            "errors": [row for row in gap_details if row.get("error")][:20],
            "gap_sessions_detected": detected_gap_dates,
            "gap_sessions_targeted": gap_sessions_targeted,
            "gap_repair_summary": gap_repair_summary,
            "regular_rotation_stocks": 0,
            "audit_before": audit_before,
            "audit_after": audit_after,
        }

    # Phase 2: Regular 60-day per-stock progressive history rotation when no
    # recent market-wide historical gaps need immediate repair.
    if history_end < start:
        return {
            "status": "already_ready",
            "mode": "already_ready",
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": 0,
            "stock_ids": [],
            "skipped_cooldown_stocks": 0,
            "rows_inserted": 0,
            "misses_recorded": 0,
            "misses_cleared": 0,
            "outage_cooldown_suppressed_dates": [],
            "database_mutated": False,
            "gap_sessions_detected": detected_gap_dates,
            "gap_sessions_targeted": [],
            "gap_repair_summary": gap_repair_summary,
            "regular_rotation_stocks": 0,
            "audit_before": audit_before,
            "audit_after": audit_before,
        }

    rotation = int(as_of.strftime("%W")) * 977 % 10000
    four_digit = _four_digit_stock_sql(db, "s")
    rows = db.execute(
        text(
            f"""
            SELECT s.stock_id
            FROM stock_basic s
            WHERE {four_digit}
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
            "mode": "already_ready",
            "as_of": str(as_of),
            "history_end_date": str(history_end),
            "stocks": 0,
            "stock_ids": [],
            "skipped_cooldown_stocks": skipped_cooldown_stocks,
            "miss_cooldown_days": cooldown_days,
            "target_min_days": min_days,
            "loaded_total": 0,
            "rows_inserted": 0,
            "misses_recorded": 0,
            "misses_cleared": 0,
            "outage_cooldown_suppressed_dates": [],
            "database_mutated": False,
            "gap_sessions_detected": detected_gap_dates,
            "gap_sessions_targeted": [],
            "gap_repair_summary": gap_repair_summary,
            "regular_rotation_stocks": 0,
            "audit_before": audit_before,
            "audit_after": audit_before,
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

    misses_cleared = _clear_recovered_misses(db, all_details)
    misses_recorded, outage_suppressed = (
        _record_misses(db, all_details, attempted_at=today.isoformat())
        if cooldown_days > 0
        else (0, [])
    )
    database_mutated = bool(loaded_total > 0 or misses_recorded > 0 or misses_cleared > 0)
    audit_after = _run_audit() if database_mutated else audit_before
    return {
        "status": "completed",
        "mode": "rotation",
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
        "misses_cleared": misses_cleared,
        "outage_cooldown_suppressed_dates": outage_suppressed,
        "database_mutated": database_mutated,
        "tasks_planned": tasks_planned,
        "tasks_skipped_existing": tasks_skipped_existing,
        "tasks": len(all_details),
        "tasks_loaded": sum(1 for row in all_details if int(row.get("loaded") or 0) > 0),
        "tasks_skipped": sum(1 for row in all_details if row.get("skipped")),
        "tasks_failed": sum(1 for row in all_details if row.get("error")),
        "errors": [row for row in all_details if row.get("error")][:20],
        "gap_sessions_detected": detected_gap_dates,
        "gap_sessions_targeted": [],
        "gap_repair_summary": gap_repair_summary,
        "regular_rotation_stocks": len(stock_ids),
        "audit_before": audit_before,
        "audit_after": audit_after,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit and progressively backfill all-market broker branch history."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=240,
        help="Stock batch limit for regular 60-day progressive history rotation.",
    )
    parser.add_argument("--history-days", type=int, default=60)
    parser.add_argument("--min-days", type=int, default=60)
    parser.add_argument("--miss-cooldown-days", type=int, default=DEFAULT_MISS_COOLDOWN_DAYS)
    parser.add_argument(
        "--target-dates",
        action="append",
        default=[],
        help="Explicit historical trading dates to repair (YYYY-MM-DD, comma-separated or repeatable; must be < as_of).",
    )
    parser.add_argument(
        "--gap-lookback-sessions",
        type=int,
        default=DEFAULT_GAP_LOOKBACK_SESSIONS,
        help="Recent historical trading sessions to audit for market-wide coverage gaps (0 disables auto gap repair).",
    )
    parser.add_argument(
        "--gap-min-coverage-ratio",
        type=float,
        default=DEFAULT_GAP_MIN_COVERAGE_RATIO,
        help="Minimum coverage ratio for recent historical sessions before flagging a gap.",
    )
    parser.add_argument(
        "--gap-severe-ratio",
        type=float,
        default=DEFAULT_GAP_SEVERE_RATIO,
        help="Coverage ratio below which a recent session is treated as a severe market-wide gap bypassing stale cooldowns.",
    )
    parser.add_argument(
        "--gap-max-sessions",
        type=int,
        default=DEFAULT_GAP_MAX_SESSIONS,
        help="Maximum auto-detected incomplete recent sessions to repair per run.",
    )
    parser.add_argument(
        "--gap-stock-limit",
        type=int,
        default=DEFAULT_GAP_STOCK_LIMIT,
        help="Optional per-session stock cap during gap repair (0 = all missing stocks within task budget).",
    )
    parser.add_argument(
        "--gap-max-tasks",
        type=int,
        default=DEFAULT_GAP_MAX_TASKS,
        help="Maximum stock-date tasks for auto-detected gap repair per run (0 = unlimited).",
    )
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Bypass mainforce_history_miss cooldown entries for targeted/gap dates.",
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Audit recent historical mainforce session coverage without fetching or mutating SQLite.",
    )
    parser.add_argument(
        "--fail-on-gap",
        action="store_true",
        help="Exit non-zero if incomplete historical mainforce sessions remain after audit/repair.",
    )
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
            target_dates=args.target_dates,
            gap_lookback_sessions=args.gap_lookback_sessions,
            gap_min_coverage_ratio=args.gap_min_coverage_ratio,
            gap_severe_ratio=args.gap_severe_ratio,
            gap_max_sessions=args.gap_max_sessions,
            gap_stock_limit=args.gap_stock_limit,
            gap_max_tasks=args.gap_max_tasks,
            ignore_cooldown=args.ignore_cooldown,
            audit_only=args.audit_only,
        )
        serialized = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(serialized, encoding="utf-8")
        print(serialized)
        audit_after = result.get("audit_after") or {}
        if args.fail_on_gap and int(audit_after.get("incomplete_session_count") or 0) > 0:
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
