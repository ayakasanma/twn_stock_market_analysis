# backend/services/screen_cache.py - screening result cache
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Any, Callable, Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session


def _hash_params(params: dict[str, Any]) -> str:
    raw = json.dumps(params, sort_keys=True, default=str)
    return hashlib.md5(raw.encode()).hexdigest()[:16]


def get_cached(
    db: Session,
    screen_type: str,
    as_of: date,
    params: dict[str, Any],
) -> list[dict[str, Any]] | None:
    ph = _hash_params(params)
    row = db.execute(
        text(
            """
            SELECT payload_json FROM screen_result_cache
            WHERE screen_type=:t AND as_of=:d AND params_hash=:h
            """
        ),
        {"t": screen_type, "d": str(as_of), "h": ph},
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, list) else None
    except Exception:
        return None


def set_cached(
    db: Session,
    screen_type: str,
    as_of: date,
    params: dict[str, Any],
    payload: list[dict[str, Any]],
) -> None:
    ph = _hash_params(params)
    now_s = datetime.now().isoformat(timespec="seconds")
    db.execute(
        text(
            """
            INSERT INTO screen_result_cache(screen_type, as_of, params_hash, payload_json, updated_at)
            VALUES(:t, :d, :h, :p, :u)
            ON CONFLICT(screen_type, as_of, params_hash) DO UPDATE SET
              payload_json=excluded.payload_json,
              updated_at=excluded.updated_at
            """
        ),
        {
            "t": screen_type,
            "d": str(as_of),
            "h": ph,
            "p": json.dumps(payload, ensure_ascii=False, default=str),
            "u": now_s,
        },
    )
    db.commit()


def invalidate_as_of(db: Session, as_of: date | None = None) -> int:
    if as_of is None:
        r = db.execute(text("DELETE FROM screen_result_cache")).rowcount
    else:
        r = db.execute(
            text("DELETE FROM screen_result_cache WHERE as_of=:d"),
            {"d": str(as_of)},
        ).rowcount
    db.commit()
    return int(r or 0)


def invalidate_from_date(db: Session, start: date) -> int:
    """刪除 as_of >= start 的快取（資料補抓後避免舊空結果殘留）。"""
    r = db.execute(
        text("DELETE FROM screen_result_cache WHERE as_of >= :d"),
        {"d": str(start)},
    ).rowcount
    db.commit()
    return int(r or 0)


def invalidate_range(db: Session, start: date, end: date) -> int:
    """Delete derived screen results touched by an inclusive refresh window."""
    if end < start:
        return 0
    r = db.execute(
        text(
            "DELETE FROM screen_result_cache "
            "WHERE as_of >= :start AND as_of <= :end"
        ),
        {"start": str(start), "end": str(end)},
    ).rowcount
    db.commit()
    return int(r or 0)


def invalidate_dates(db: Session, dates: Iterable[date]) -> int:
    """Delete derived screen results for the exact dates that were written."""
    values = sorted({value for value in dates if isinstance(value, date)})
    if not values:
        return 0
    placeholders = ", ".join(f":d{index}" for index in range(len(values)))
    params = {f"d{index}": str(value) for index, value in enumerate(values)}
    r = db.execute(
        text(f"DELETE FROM screen_result_cache WHERE as_of IN ({placeholders})"),
        params,
    ).rowcount
    db.commit()
    return int(r or 0)


def has_institutional_on_date(db: Session, as_of: date) -> bool:
    row = db.execute(
        text("SELECT 1 FROM institutional_daily WHERE date = :d LIMIT 1"),
        {"d": as_of},
    ).fetchone()
    return row is not None


def cached_screen(
    db: Session,
    screen_type: str,
    as_of: date,
    params: dict[str, Any],
    compute_fn: Callable[[], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    hit = get_cached(db, screen_type, as_of, params)
    if hit is not None:
        return hit
    result = compute_fn()
    # 法人資料尚未載入時的空結果不寫入快取，避免 bootstrap 後永遠顯示「尚無標的」
    if not result and not has_institutional_on_date(db, as_of):
        return result
    set_cached(db, screen_type, as_of, params, result)
    return result
