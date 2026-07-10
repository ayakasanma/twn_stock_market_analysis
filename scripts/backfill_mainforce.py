#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text

from backend.database import SessionLocal, init_database_schema
from backend.services.refresh_pipeline import latest_kline_date
from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL


def main() -> None:
    parser = argparse.ArgumentParser(description="Progressively backfill all-market broker branch history.")
    parser.add_argument("--limit", type=int, default=240)
    parser.add_argument("--history-days", type=int, default=45)
    parser.add_argument("--min-days", type=int, default=24)
    args = parser.parse_args()

    init_database_schema()
    db = SessionLocal()
    try:
        as_of = latest_kline_date(db) or date.today()
        start = as_of - timedelta(days=max(args.history_days, args.min_days) * 2)
        rotation = int(as_of.strftime("%W")) * 977 % 10000
        rows = db.execute(
            text(
                f"""
                SELECT s.stock_id, COALESCE(d.days_n, 0) AS days_n
                FROM stock_basic s
                LEFT JOIN (
                  SELECT stock_id, COUNT(DISTINCT date) AS days_n
                  FROM daily_chip
                  WHERE date>=:start
                  GROUP BY stock_id
                ) d ON d.stock_id=s.stock_id
                WHERE {FOUR_DIGIT_STOCK_SQL.replace('stock_id', 's.stock_id')}
                  AND COALESCE(d.days_n, 0)<:min_days
                ORDER BY COALESCE(d.days_n, 0),
                         ((CAST(s.stock_id AS INTEGER) + :rotation) % 10000)
                LIMIT :limit
                """
            ),
            {
                "start": str(start),
                "min_days": max(1, args.min_days),
                "rotation": rotation,
                "limit": max(1, args.limit),
            },
        ).fetchall()
        stock_ids = [str(row[0]) for row in rows]
        if not stock_ids:
            result = {"status": "already_ready", "as_of": str(as_of), "stocks": 0}
        else:
            result = load_sinotrade_daily_chip_history(
                db,
                stock_ids,
                start_date=start,
                end_date=as_of,
                weekdays_only=True,
            )
            details = result.pop("items", [])
            result.update(
                {
                    "status": "completed",
                    "as_of": str(as_of),
                    "stocks": len(stock_ids),
                    "stock_ids": stock_ids,
                    "target_min_days": args.min_days,
                    "tasks": len(details),
                    "tasks_loaded": sum(1 for row in details if int(row.get("loaded") or 0) > 0),
                    "tasks_skipped": sum(1 for row in details if row.get("skipped")),
                    "tasks_failed": sum(1 for row in details if row.get("error")),
                    "errors": [row for row in details if row.get("error")][:20],
                }
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    finally:
        db.close()


if __name__ == "__main__":
    main()
