from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history


class SinotradeHistoryLoaderTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL,
                      close REAL, volume REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE daily_chip (
                      date DATE, stock_id TEXT, securities_trader_id TEXT,
                      securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER,
                      PRIMARY KEY(date, stock_id, securities_trader_id)
                    )
                    """
                )
            )

    def test_fetches_only_valid_kline_sessions_not_already_loaded(self):
        monday = date(2026, 7, 6)
        tuesday = date(2026, 7, 7)
        wednesday = date(2026, 7, 8)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES(:mon, '2330', 100, 101, 99, 100, 1000),
                          (:tue, '2330', 101, 102, 100, 101, 1200),
                          (:wed, '2330', 101, 101, 101, 101, 0)
                    """
                ),
                {"mon": monday, "tue": tuesday, "wed": wednesday},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_chip(
                      date, stock_id, securities_trader_id, securities_trader, price, buy, sell
                    ) VALUES(:tue, '2330', 'OLD', '既有分點', NULL, 1, 0)
                    """
                ),
                {"tue": tuesday},
            )

        fetched = [
            {
                "securities_trader_id": "NEW",
                "securities_trader": "新分點",
                "buy": 20,
                "sell": 5,
            }
        ]
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            return_value=(monday, fetched),
        ) as fetch:
            result = load_sinotrade_daily_chip_history(db, ["2330"], monday, wednesday)
            stored = db.execute(
                text("SELECT date, securities_trader_id FROM daily_chip ORDER BY date, securities_trader_id")
            ).fetchall()

        fetch.assert_called_once_with("2330", monday)
        self.assertEqual(result["days"], 2)
        self.assertEqual(result["tasks_planned"], 1)
        self.assertEqual(result["tasks_skipped_existing"], 1)
        self.assertEqual(result["loaded_total"], 1)
        self.assertEqual([(str(row[0]), row[1]) for row in stored], [("2026-07-06", "NEW"), ("2026-07-07", "OLD")])

    def test_empty_zero_and_invalid_snapshots_remain_unknown(self):
        trade_date = date(2026, 7, 6)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES(:date, '2330', 100, 101, 99, 100, 1000),
                          (:date, '2317', 100, 101, 99, 100, 1000),
                          (:date, '2454', 100, 101, 99, 100, 1000)
                    """
                ),
                {"date": trade_date},
            )

        def fetch(stock_id: str, requested_date: date):
            self.assertEqual(requested_date, trade_date)
            if stock_id == "2330":
                return trade_date, []
            if stock_id == "2317":
                return trade_date, [
                    {
                        "securities_trader_id": "ZERO",
                        "securities_trader": "零量退化列",
                        "buy": 0,
                        "sell": 0,
                    }
                ]
            return trade_date, [
                {
                    "securities_trader_id": "INVALID",
                    "securities_trader": "非法負量列",
                    "buy": -1,
                    "sell": 2,
                }
            ]

        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            side_effect=fetch,
        ):
            result = load_sinotrade_daily_chip_history(
                db,
                ["2330", "2317", "2454"],
                trade_date,
                trade_date,
            )
            stored = db.execute(text("SELECT * FROM daily_chip")).fetchall()

        issues = {row["stock_id"]: row.get("skipped") for row in result["items"]}
        self.assertEqual(result["tasks_planned"], 3)
        self.assertEqual(result["loaded_total"], 0)
        self.assertEqual(stored, [])
        self.assertEqual(
            issues,
            {
                "2330": "empty_snapshot",
                "2317": "untrusted_snapshot_no_activity",
                "2454": "untrusted_snapshot_invalid_volume",
            },
        )


if __name__ == "__main__":
    unittest.main()
