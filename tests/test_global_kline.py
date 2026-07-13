import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.chip_strength import profit_ratio
from backend.services.kline_read import aggregate_kline_bars, get_kline_metadata, get_kline_series, get_stock_name
from backend.services.industry_taxonomy import stock_search_index
from backend.services.supply_chain_intelligence import _all_leaders, _latest_leaders, refresh_global_indicators


class GlobalKlineReadTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, type TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, name TEXT, precise_group TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE NOT NULL, stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume INTEGER,
                      kd_k REAL, kd_d REAL, boll_upper REAL, boll_mid REAL,
                      boll_lower REAL, ma20 REAL, ma20_slope_pct REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_kline (
                      symbol TEXT NOT NULL, date TEXT NOT NULL, name TEXT, market TEXT, currency TEXT,
                      open REAL, high REAL, low REAL, close REAL, volume REAL, ma20 REAL,
                      ret_5d REAL, ret_20d REAL, ret_60d REAL, ma60 REAL, drawdown_60d REAL,
                      consecutive_down_weeks INTEGER, trend TEXT, updated_at TEXT,
                      PRIMARY KEY(symbol, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO global_indicator_kline(
                      symbol, date, name, market, currency, open, high, low, close, volume
                    ) VALUES ('hg=f', '2026-07-13', '', 'GLOBAL', 'USD', 5, 6, 4, 5.5, 100)
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO global_indicator_kline(
                      symbol, date, name, market, currency, open, high, low, close, volume, ma20
                    ) VALUES
                      ('nvda', '2026-07-09', 'NVIDIA', 'US', 'USD', 160, 166, 159, 165, 1000, 150),
                      ('nvda', '2026-07-10', 'NVIDIA', 'US', 'USD', 165, 169, 164, 168, 1200, 151),
                      ('nvda', '2026-07-13', 'NVIDIA', 'US', 'USD', 168, 171, 167, 170, 1300, 152)
                    """
                )
            )

    def test_reads_case_insensitive_overseas_daily_and_weekly_bars(self):
        with Session(self.engine) as db:
            daily = get_kline_series(db, "NVDA", limit=2, tf="D")
            weekly = get_kline_series(db, "nvda", limit=2, tf="W")
            self.assertEqual([row["close"] for row in daily], [168, 170])
            self.assertEqual(len(weekly), 2)
            self.assertEqual(weekly[-1]["close"], 170)
            self.assertEqual(get_stock_name(db, "NVDA"), "NVIDIA")
            self.assertEqual(
                get_kline_metadata(db, "NVDA"),
                {"is_global": True, "market": "US", "currency": "USD"},
            )

    def test_taiwan_kline_ignores_null_zero_volume_and_nonpositive_placeholders_before_limit(self):
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES
                      ('2026-07-08', '1213', 10, 11, 9, 10, 100),
                      ('2026-07-09', '1213', NULL, NULL, NULL, NULL, 0),
                      ('2026-07-09', '1214', 10, 11, 9, 10, 0),
                      ('2026-07-10', '1214', 0, 11, 9, 10, 100),
                      ('2026-07-10', '1213', 11, 13, 10, 12, 100)
                    """
                )
            )
        with Session(self.engine) as db:
            daily = get_kline_series(db, "1213", limit=2, tf="D")
            placeholders = get_kline_series(db, "1214", limit=2, tf="D")
            self.assertEqual([row["date"] for row in daily], ["2026-07-08", "2026-07-10"])
            self.assertEqual(placeholders, [])
            self.assertAlmostEqual(
                profit_ratio(db, "1213", date(2026, 7, 10), lookback=20),
                10.7692,
                places=3,
            )

    def test_overseas_kline_ignores_zero_volume_placeholder(self):
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO global_indicator_kline(
                      symbol, date, name, market, currency, open, high, low, close, volume
                    ) VALUES ('nvda', '2026-07-14', 'NVIDIA', 'US', 'USD', 170, 170, 170, 170, 0)
                    """
                )
            )
        with Session(self.engine) as db:
            daily = get_kline_series(db, "NVDA", limit=1, tf="D")

        self.assertEqual(daily[0]["date"], "2026-07-13")

    def test_static_single_read_aggregation_matches_api_weekly_contract(self):
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES
                      ('2026-06-29', '2330', 10, 12, 9, 11, 100),
                      ('2026-07-03', '2330', 11, 14, 10, 13, 200),
                      ('2026-07-06', '2330', 13, 15, 12, 14, 300),
                      ('2026-07-10', '2330', 14, 17, 13, 16, 400)
                    """
                )
            )
        with Session(self.engine) as db:
            daily = get_kline_series(db, "2330", limit=100, tf="D")
            direct = get_kline_series(db, "2330", limit=2, tf="W")
            from_single_read = aggregate_kline_bars(daily, "W", limit=2)

        self.assertEqual(from_single_read, direct)

    def test_stock_search_index_exposes_overseas_symbol(self):
        with Session(self.engine) as db:
            payload = stock_search_index(db)
            row = next(item for item in payload["items"] if item["stock_id"] == "NVDA")
            self.assertEqual(row["name"], "NVIDIA")
            self.assertEqual(row["market"], "US")
            self.assertTrue(row["is_global"])
            self.assertFalse(any(item["stock_id"] == "HG=F" for item in payload["items"]))

    def test_taiwan_leaders_are_not_fetched_as_global_indicators(self):
        symbols = {row[0] for row in _all_leaders()}
        self.assertNotIn("delta", symbols)
        self.assertNotIn("3037.tw", symbols)
        self.assertIn("nvda", symbols)


class GlobalKlineRefreshTests(unittest.TestCase):
    def test_latest_leaders_binds_fallback_market(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_kline (
                      symbol TEXT, date TEXT, close REAL, ret_20d REAL, ret_60d REAL,
                      trend TEXT, drawdown_60d REAL, consecutive_down_weeks INTEGER, market TEXT,
                      PRIMARY KEY(symbol, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_snapshot (
                      symbol TEXT, date TEXT, name TEXT, change_pct REAL, currency TEXT,
                      market_time TEXT, headlines_json TEXT,
                      PRIMARY KEY(symbol, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO global_indicator_kline VALUES
                      ('tsm', '2026-07-10', 300, 5, 10, 'up', -2, 0, NULL)
                    """
                )
            )
        with Session(engine) as db:
            leaders = _latest_leaders(db, ["semiconductor_foundry"])
            row = next(item for item in leaders if item["symbol"] == "TSM")
            self.assertEqual(row["market"], "US")

    def test_first_refresh_persists_full_ohlcv_history(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_snapshot (
                      date TEXT, symbol TEXT, name TEXT, price REAL, change_pct REAL, currency TEXT,
                      market_time TEXT, headlines_json TEXT, updated_at TEXT,
                      PRIMARY KEY(date, symbol)
                    )
                    """
                )
            )
        history = {
            "currency": "USD",
            "rows": [
                {"timestamp": 1783900800, "open": 160.0, "high": 166.0, "low": 159.0, "close": 165.0, "volume": 1000.0},
                {"timestamp": 1783987200, "open": 165.0, "high": 171.0, "low": 164.0, "close": 170.0, "volume": 1200.0},
            ],
        }
        with Session(engine) as db, patch(
            "backend.services.supply_chain_intelligence._all_leaders",
            return_value=[("nvda", "NVIDIA", "NVIDIA stock", "US")],
        ), patch(
            "backend.services.supply_chain_intelligence._yahoo_history",
            return_value=history,
        ) as mocked_history, patch(
            "backend.services.supply_chain_intelligence._news",
            return_value=[],
        ):
            result = refresh_global_indicators(db, max_workers=1)
            mocked_history.assert_called_once_with("nvda", history_range="5y")
            self.assertEqual(result["kline_upserted"], 2)
            row = db.execute(
                text("SELECT name, market, currency, open, high, low, close, volume FROM global_indicator_kline ORDER BY date DESC LIMIT 1")
            ).fetchone()
            self.assertEqual(tuple(row), ("NVIDIA", "US", "USD", 165.0, 171.0, 164.0, 170.0, 1200.0))


if __name__ == "__main__":
    unittest.main()
