from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


_VALID_WATCHLIST_ID_RE = re.compile(r"^[0-9A-Z]{1,12}\Z")


def _normalize_stock_id(v: str) -> str:
    s = (v or "").strip().upper()
    return s if _VALID_WATCHLIST_ID_RE.match(s) else ""


def ensure_watchlist_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS watchlist (
              stock_id TEXT PRIMARY KEY,
              added_at TEXT NOT NULL
            )
            """
        )
    )
    db.commit()


def list_watchlist(db: Session) -> list[dict[str, Any]]:
    ensure_watchlist_table(db)
    rows = db.execute(
        text(
            """
            SELECT w.stock_id, w.added_at, COALESCE(s.name, '') AS name
            FROM watchlist w
            LEFT JOIN stock_basic s ON s.stock_id = w.stock_id
            ORDER BY w.added_at DESC
            """
        )
    ).fetchall()
    return [
        {"stock_id": str(r[0]), "added_at": str(r[1]), "name": str(r[2] or "")}
        for r in rows
    ]


def add_watchlist_stock(db: Session, stock_id: str) -> dict[str, Any]:
    ensure_watchlist_table(db)
    sid = _normalize_stock_id(stock_id)
    if not sid:
        return {"ok": False, "detail": "stock_id 不可為空"}
    now = datetime.now().isoformat(timespec="seconds")
    db.execute(
        text(
            """
            INSERT INTO watchlist(stock_id, added_at)
            VALUES(:sid, :ts)
            ON CONFLICT(stock_id) DO UPDATE SET added_at = excluded.added_at
            """
        ),
        {"sid": sid, "ts": now},
    )
    db.commit()
    return {"ok": True, "stock_id": sid, "added_at": now}


def remove_watchlist_stock(db: Session, stock_id: str) -> dict[str, Any]:
    ensure_watchlist_table(db)
    sid = _normalize_stock_id(stock_id)
    if not sid:
        return {"ok": False, "detail": "stock_id 不可為空"}
    r = db.execute(text("DELETE FROM watchlist WHERE stock_id=:sid"), {"sid": sid})
    db.commit()
    return {"ok": True, "stock_id": sid, "deleted": int(r.rowcount or 0)}


def clear_watchlist(db: Session) -> dict[str, Any]:
    ensure_watchlist_table(db)
    r = db.execute(text("DELETE FROM watchlist"))
    db.commit()
    return {"ok": True, "deleted": int(r.rowcount or 0)}


def import_watchlist(db: Session, stock_ids: list[str]) -> dict[str, Any]:
    ensure_watchlist_table(db)
    inserted = 0
    now = datetime.now().isoformat(timespec="seconds")
    for raw in stock_ids:
        sid = _normalize_stock_id(raw)
        if not sid:
            continue
        res = db.execute(
            text(
                """
                INSERT INTO watchlist(stock_id, added_at)
                VALUES(:sid, :ts)
                ON CONFLICT(stock_id) DO NOTHING
                """
            ),
            {"sid": sid, "ts": now},
        )
        inserted += int(res.rowcount or 0)
    db.commit()
    return {"ok": True, "imported": inserted}
