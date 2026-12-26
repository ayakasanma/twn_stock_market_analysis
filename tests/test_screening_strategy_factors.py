from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.screening_bulk import bulk_institutional_nets
from backend.services.screening_engine import screening_high_risk, screening_seven_factors


class ScreeningFactorTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_theme_cache (
                      stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, volume INTEGER, close REAL, kd_k REAL, kd_d REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE institutional_daily (
                      date DATE, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER,
                      PRIMARY KEY(date, stock_id, name)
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
            conn.execute(
                text(
                    """
                    CREATE TABLE custodian_shareholders (
                      date DATE, stock_id TEXT, holding_shares_level TEXT,
                      people INTEGER, percent REAL, unit INTEGER,
                      PRIMARY KEY(date, stock_id, holding_shares_level)
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES('2330', '台積電', '半導體')"))

    def test_institutional_share_counts_are_exposed_as_board_lots(self):
        as_of = date(2026, 7, 10)
        with self.engine.begin() as conn:
            for idx in range(5):
                trade_date = (as_of - timedelta(days=4 - idx)).isoformat()
                conn.execute(
                    text(
                        """
                        INSERT INTO institutional_daily(date, stock_id, name, buy, sell)
                        VALUES
                          (:d, '2330', 'Foreign_Investor', 2000, 500),
                          (:d, '2330', 'Investment_Trust', 1000, 500)
                        """
                    ),
                    {"d": trade_date},
                )
        with Session(self.engine) as db:
            nets = bulk_institutional_nets(db, as_of, (1, 5))
        self.assertEqual(nets["2330"][1], 2.0)
        self.assertEqual(nets["2330"][5], 10.0)

    def test_seven_factor_screen_includes_branch_factors_and_availability(self):
        as_of = date(2026, 7, 10)
        dates = [(as_of - timedelta(days=3 - idx)).isoformat() for idx in range(4)]
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, volume, close, kd_k, kd_d)
                    VALUES
                      (:previous, '2330', 1800, 100, 40, 50),
                      (:current, '2330', 2000, 102, 60, 50)
                    """
                ),
                {"previous": dates[-2], "current": dates[-1]},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_chip(
                      date, stock_id, securities_trader_id, securities_trader, price, buy, sell
                    ) VALUES
                      (:d, '2330', 'A', '買超分點', NULL, 600, 0),
                      (:d, '2330', 'B', '次買超', NULL, 100, 0),
                      (:d, '2330', 'C', '賣超分點', NULL, 0, 100)
                    """
                ),
                {"d": as_of.isoformat()},
            )
            for trade_date in dates:
                conn.execute(
                    text(
                        """
                        INSERT INTO institutional_daily(date, stock_id, name, buy, sell)
                        VALUES
                          (:d, '2330', 'Foreign_Investor', 2000, 500),
                          (:d, '2330', 'Investment_Trust', 1200, 200)
                        """
                    ),
                    {"d": trade_date},
                )

        with Session(self.engine) as db:
            items = screening_seven_factors(db, as_of, min_volume=1000, consecutive_days=3, use_branch=True)

        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["factors_bull"][:2], [True, True])
        self.assertEqual(item["factor_available"], [True] * 7)
        self.assertEqual(item["available_count"], 7)
        self.assertEqual(item["count_bull"], 5)
        self.assertEqual(item["top_branch_side"], "buy")
        self.assertAlmostEqual(item["top_branch_ratio"], 0.3)
        self.assertEqual([row["state"] for row in item["factor_states"][:2]], ["pass", "pass"])

    def test_high_risk_retail_factor_is_counted_but_threshold_stays_three(self):
        kline = pd.DataFrame(
            [{"stock_id": "2330", "volume": 2000, "close": 125.0, "kd_k": 80.0, "kd_d": 70.0}]
        )
        common = [
            patch("backend.services.screening_engine.bulk_kline_on_date", return_value=kline),
            patch(
                "backend.services.screening_engine.bulk_branch_nets",
                return_value={"2330": {1: -10.0, 5: -30.0, 10: -50.0}},
            ),
            patch("backend.services.screening_engine.bulk_institutional_nets", return_value={}),
            patch("backend.services.screening_engine.bulk_price_change_pct", return_value={"2330": 25.0}),
        ]
        for mocked in common:
            mocked.start()
            self.addCleanup(mocked.stop)

        with Session(self.engine) as db, patch(
            "backend.services.screening_engine.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": 20, "small_percent_change": 0.2}},
        ), patch(
            "backend.services.screening_engine.bulk_custodian_change",
            return_value={"2330": {"people": 1000, "delta": 50}},
        ):
            selected = screening_high_risk(db, date(2026, 7, 10))

        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["cond_retail_buy"])
        self.assertEqual(selected[0]["required"], 3)
        self.assertEqual(selected[0]["score"], 4)
        self.assertEqual(selected[0]["available_factor_count"], 4)

        # Two passing factors out of three available must not lower the fixed 3-factor gate.
        with Session(self.engine) as db, patch(
            "backend.services.screening_engine.bulk_custodian_structure",
            return_value={"2330": {"available": False}},
        ), patch(
            "backend.services.screening_engine.bulk_custodian_change",
            return_value={"2330": {"people": 900, "delta": -10}},
        ):
            rejected = screening_high_risk(db, date(2026, 7, 10))
        self.assertEqual(rejected, [])


if __name__ == "__main__":
    unittest.main()
