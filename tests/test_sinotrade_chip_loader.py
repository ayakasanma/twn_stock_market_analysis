from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.sinotrade_chip_loader import (
    load_sinotrade_daily_chip,
    purge_low_density_daily_chip_snapshots,
)


class SinotradeDailyChipLoaderTests(unittest.TestCase):
    trade_date = date(2026, 7, 13)

    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE daily_chip (
                      date DATE, stock_id TEXT, securities_trader_id TEXT,
                      securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER,
                      CHECK (securities_trader_id <> 'FAIL'),
                      PRIMARY KEY(date, stock_id, securities_trader_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_chip(
                      date, stock_id, securities_trader_id, securities_trader, price, buy, sell
                    ) VALUES
                      ('2026-07-13', '2330', 'OLD', '舊榜內分點', NULL, 50, 10),
                      ('2026-07-13', '2330', 'STALE', '已退出榜單分點', NULL, 20, 5),
                      ('2026-07-12', '2330', 'PRIOR', '前一交易日分點', NULL, 9, 1),
                      ('2026-07-13', '2317', 'OTHER', '其他股票分點', NULL, 8, 2)
                    """
                )
            )

    def _snapshot(self, db: Session, stock_id: str = "2330", snapshot_date: str = "2026-07-13"):
        return db.execute(
            text(
                """
                SELECT securities_trader_id, buy, sell
                FROM daily_chip
                WHERE stock_id = :stock_id AND date = :snapshot_date
                ORDER BY securities_trader_id
                """
            ),
            {"stock_id": stock_id, "snapshot_date": snapshot_date},
        ).fetchall()

    @staticmethod
    def _valid_rows(prefix: str = "BRANCH", count: int = 8) -> list[dict]:
        return [
            {
                "securities_trader_id": f"{prefix}{index:02d}",
                "securities_trader": f"有效分點 {index}",
                "buy": 10 + index,
                "sell": index,
            }
            for index in range(count)
        ]

    def test_success_replaces_only_the_same_stock_and_date_snapshot(self):
        fetched = [
            {
                "securities_trader_id": "NEW_BUY",
                "securities_trader": "新買方分點",
                "buy": 120,
                "sell": 10,
            },
            {
                "securities_trader_id": "NEW_SELL",
                "securities_trader": "新賣方分點",
                "buy": 5,
                "sell": 80,
            },
        ] + self._valid_rows("EXTRA", 6)
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(self.trade_date, fetched),
        ):
            result = load_sinotrade_daily_chip(db, ["2330"], max_workers=1)
            replaced = self._snapshot(db)
            prior_date = self._snapshot(db, snapshot_date="2026-07-12")
            other_stock = self._snapshot(db, stock_id="2317")

        self.assertEqual(result["loaded_total"], 8)
        self.assertEqual(result["stocks_loaded"], 1)
        self.assertEqual(result["min_loaded_rows"], 8)
        self.assertEqual(result["source_date_counts"], {"2026-07-13": 1})
        self.assertEqual(result["trade_dates"], ["2026-07-13"])
        self.assertEqual(result["stocks_empty_or_untrusted"], 0)
        self.assertEqual(result["skipped_count"], 0)
        self.assertEqual(result["skipped"], [])
        self.assertEqual(len(replaced), 8)
        self.assertIn(("NEW_BUY", 120, 10), [tuple(row) for row in replaced])
        self.assertIn(("NEW_SELL", 5, 80), [tuple(row) for row in replaced])
        self.assertNotIn("OLD", [row[0] for row in replaced])
        self.assertNotIn("STALE", [row[0] for row in replaced])
        self.assertEqual([tuple(row) for row in prior_date], [("PRIOR", 9, 1)])
        self.assertEqual([tuple(row) for row in other_stock], [("OTHER", 8, 2)])

    def test_fetch_error_empty_invalid_date_and_untrusted_items_preserve_snapshot(self):
        cases = [
            (RuntimeError("upstream unavailable"), None, "error"),
            (None, (self.trade_date, []), "empty_snapshot"),
            (None, (None, self._valid_rows()), "error"),
            (
                None,
                (
                    self.trade_date,
                    [
                        {
                            "securities_trader_id": f"ZERO{index:02d}",
                            "securities_trader": f"零量退化列 {index}",
                            "buy": 0,
                            "sell": 0,
                        }
                        for index in range(8)
                    ],
                ),
                "untrusted_snapshot_no_activity",
            ),
            (
                None,
                (self.trade_date, self._valid_rows(count=1)),
                "untrusted_snapshot_too_few_rows",
            ),
            (
                None,
                (
                    self.trade_date,
                    self._valid_rows(count=1)
                    + [
                        {
                            "securities_trader_id": f"PAD{index:02d}",
                            "securities_trader": f"零量填充 {index}",
                            "buy": 0,
                            "sell": 0,
                        }
                        for index in range(7)
                    ],
                ),
                "untrusted_snapshot_too_few_rows",
            ),
        ]

        with Session(self.engine) as db:
            expected = [("OLD", 50, 10), ("STALE", 20, 5)]
            for side_effect, return_value, expected_issue in cases:
                with self.subTest(expected_issue=expected_issue), patch(
                    "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
                    side_effect=side_effect,
                    return_value=return_value,
                ):
                    result = load_sinotrade_daily_chip(db, ["2330"], max_workers=1)
                    self.assertEqual([tuple(row) for row in self._snapshot(db)], expected)
                    self.assertEqual(result["source_date_counts"], {})
                    self.assertEqual(result["trade_dates"], [])
                    detail = result["items"][0]
                    if expected_issue == "error":
                        self.assertIn("error", detail)
                        self.assertEqual(result["failed_count"], 1)
                        self.assertEqual(result["skipped_count"], 0)
                    else:
                        self.assertEqual(detail["skipped"], expected_issue)
                        self.assertEqual(result["failed_count"], 0)
                        self.assertEqual(result["skipped_count"], 1)
                        self.assertEqual(result["stocks_empty_or_untrusted"], 1)
                        self.assertEqual(result["skipped"], [detail])

    def test_summary_keeps_source_dates_and_skips_without_details(self):
        active_rows = self._valid_rows()

        def fetch(stock_id: str):
            if stock_id == "2330":
                return date(2026, 7, 13), active_rows
            if stock_id == "2454":
                return date(2026, 7, 12), active_rows
            if stock_id == "2317":
                return date(2026, 7, 13), []
            raise RuntimeError("upstream unavailable")

        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=fetch,
        ):
            result = load_sinotrade_daily_chip(
                db,
                ["2330", "2454", "2317", "9999"],
                max_workers=4,
                include_details=False,
            )

        self.assertNotIn("items", result)
        self.assertEqual(result["loaded_total"], 16)
        self.assertEqual(result["stocks_requested"], 4)
        self.assertEqual(result["stocks_loaded"], 2)
        self.assertEqual(result["min_loaded_rows"], 8)
        self.assertEqual(
            result["source_date_counts"],
            {"2026-07-12": 1, "2026-07-13": 1},
        )
        self.assertEqual(result["trade_dates"], ["2026-07-12", "2026-07-13"])
        self.assertEqual(result["stocks_empty_or_untrusted"], 1)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual(result["skipped"][0]["stock_id"], "2317")
        self.assertEqual(result["skipped"][0]["skipped"], "empty_snapshot")
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(result["failed"][0]["stock_id"], "9999")

    def test_insert_failure_rolls_back_the_snapshot_delete(self):
        fetched = [
            {
                "securities_trader_id": "FAIL",
                "securities_trader": "觸發資料庫限制",
                "buy": 10,
                "sell": 1,
            }
        ] + self._valid_rows("SAFE", 7)
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(self.trade_date, fetched),
        ):
            result = load_sinotrade_daily_chip(db, ["2330"], max_workers=1)
            stored = self._snapshot(db)

        self.assertEqual(result["loaded_total"], 0)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(
            [tuple(row) for row in stored],
            [("OLD", 50, 10), ("STALE", 20, 5)],
        )

    def test_legacy_low_density_cleanup_keeps_complete_and_prior_snapshots(self):
        with Session(self.engine) as db:
            for index in range(8):
                db.execute(
                    text(
                        "INSERT INTO daily_chip("
                        "date,stock_id,securities_trader_id,securities_trader,price,buy,sell"
                        ") VALUES (:date,'2454',:branch,:name,NULL,10,1)"
                    ),
                    {
                        "date": self.trade_date,
                        "branch": f"FULL{index:02d}",
                        "name": f"完整分點 {index}",
                    },
                )
            for index in range(8):
                db.execute(
                    text(
                        "INSERT INTO daily_chip("
                        "date,stock_id,securities_trader_id,securities_trader,price,buy,sell"
                        ") VALUES (:date,'2603',:branch,:name,NULL,:buy,:sell)"
                    ),
                    {
                        "date": self.trade_date,
                        "branch": f"PAD{index:02d}",
                        "name": f"舊零量列 {index}",
                        "buy": 10 if index == 0 else 0,
                        "sell": 1 if index == 0 else 0,
                    },
                )
            result = purge_low_density_daily_chip_snapshots(db, self.trade_date)
            complete_count = db.execute(
                text(
                    "SELECT COUNT(*) FROM daily_chip "
                    "WHERE stock_id='2454' AND date='2026-07-13'"
                )
            ).scalar()
            prior_count = db.execute(
                text(
                    "SELECT COUNT(*) FROM daily_chip "
                    "WHERE stock_id='2330' AND date='2026-07-12'"
                )
            ).scalar()
            padded_count = db.execute(
                text(
                    "SELECT COUNT(*) FROM daily_chip "
                    "WHERE stock_id='2603' AND date='2026-07-13'"
                )
            ).scalar()

        self.assertEqual(result["stocks_removed"], 3)
        self.assertEqual(result["rows_removed"], 11)
        self.assertEqual(complete_count, 8)
        self.assertEqual(prior_count, 1)
        self.assertEqual(padded_count, 0)


if __name__ == "__main__":
    unittest.main()
