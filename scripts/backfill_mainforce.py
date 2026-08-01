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
from backend.services.refresh_pipeline import latest_kline_date, mainforce_history_coverage
from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL


def _exit_code(result: dict) -> int:
    return 1 if int(result.get("tasks_failed") or 0) > 0 or result.get("error") else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Progressively backfill all-market broker branch history.")
    parser.add_argument("--limit", type=int, default=240)
    parser.add_argument("--history-days", type=int, default=60)
    parser.add_argument("--min-days", type=int, default=60)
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
            target_days=max(1, args.min_days),
        )
        candidates = [
            sid
            for sid in all_stock_ids
            if coverage[sid]["target_days"] > 0
            and coverage[sid]["covered_days"] < coverage[sid]["target_days"]
        ]
        candidates.sort(
            key=lambda sid: (
                -(coverage[sid]["target_days"] - coverage[sid]["covered_days"]),
                (int(sid) + rotation) % 10000,
            )
        )
        stock_ids = candidates[: max(1, args.limit)]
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
            tasks_loaded = sum(1 for row in details if int(row.get("loaded") or 0) > 0)
            tasks_skipped = sum(1 for row in details if row.get("skipped"))
            tasks_failed = sum(1 for row in details if row.get("error"))
            result.update(
                {
                    "status": (
                        "failed"
                        if tasks_failed
                        else "completed_with_source_gaps"
                        if tasks_skipped
                        else "completed"
                    ),
                    "as_of": str(as_of),
                    "stocks": len(stock_ids),
                    "stock_ids": stock_ids,
                    "target_min_days": args.min_days,
                    "tasks": len(details),
                    "tasks_loaded": tasks_loaded,
                    "tasks_skipped": tasks_skipped,
                    "tasks_failed": tasks_failed,
                    "errors": [row for row in details if row.get("error")][:20],
                }
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return _exit_code(result)
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
