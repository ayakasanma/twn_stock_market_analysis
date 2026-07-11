# backend/services/bulk_write.py - batch UPSERT helpers
from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session


def upsert_many(
    db: Session,
    sql: str,
    rows: Iterable[dict[str, Any]],
    batch_size: int = 5000,
    commit: bool = True,
) -> int:
    """Execute parameterized UPSERT in batches."""
    buf: list[dict[str, Any]] = []
    total = 0
    for row in rows:
        buf.append(row)
        if len(buf) >= batch_size:
            db.execute(text(sql), buf)
            total += len(buf)
            buf.clear()
    if buf:
        db.execute(text(sql), buf)
        total += len(buf)
    if commit:
        db.commit()
    return total
