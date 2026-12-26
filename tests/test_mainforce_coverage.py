from __future__ import annotations

import unittest
from datetime import date, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.refresh_pipeline import mainforce_history_coverage


class MainforceCoverageTests(unittest.TestCase):
    def test_recent_listing_target_is_capped_at_eligible_kline_sessions(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE kline_technical(stock_id TEXT, date DATE, open REAL, high REAL, low REAL, close REAL, volume REAL)"))
            conn.execute(text("CREATE TABLE daily_chip(stock_id TEXT, date DATE)"))
            start = date(2026, 1, 1)
            kline_rows = []
            chip_rows = []
            for offset in range(60):
                trade_date = (start + timedelta(days=offset)).isoformat()
                kline_rows.append({"sid": "2317", "date": trade_date, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0})
                if offset < 20:
                    chip_rows.append({"sid": "2317", "date": trade_date})
                if offset < 10:
                    kline_rows.append({"sid": "2330", "date": trade_date, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0})
                    chip_rows.append({"sid": "2330", "date": trade_date})
            kline_rows.append({"sid": "1101", "date": start.isoformat(), "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 0.0})
            conn.execute(
                text("INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES(:sid,:date,:open,:high,:low,:close,:volume)"),
                kline_rows,
            )
            conn.execute(text("INSERT INTO daily_chip(stock_id,date) VALUES(:sid,:date)"), chip_rows)

        with Session(engine) as db:
            result = mainforce_history_coverage(
                db,
                ["2330", "2317", "1101"],
                start=start,
                target_days=45,
            )

        self.assertEqual(result["2330"], {"covered_days": 10, "eligible_days": 10, "target_days": 10})
        self.assertEqual(result["2317"], {"covered_days": 20, "eligible_days": 60, "target_days": 45})
        self.assertEqual(result["1101"], {"covered_days": 0, "eligible_days": 0, "target_days": 0})


if __name__ == "__main__":
    unittest.main()
