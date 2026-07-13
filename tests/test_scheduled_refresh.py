from __future__ import annotations

import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.public_data_loader import select_active_stock_ids
from backend.services.sinotrade_chip_loader import SNAPSHOT_ROW_FLOOR_POLICY
from backend.services.scheduled_refresh import (
    market_session_from_calendar_rows,
    resolve_scheduled_target,
    scheduled_data_snapshot,
    validate_mainforce_snapshot,
    validate_market_close_snapshot,
)
from scripts.export_static_api import require_current_mainforce_run


class ScheduledRefreshCalendarTests(unittest.TestCase):
    def test_official_closed_marker_overrides_weekday_default(self):
        result = market_session_from_calendar_rows(
            date(2026, 2, 12),
            [{"Date": "1150212", "Name": "市場無交易，僅辦理結算交割作業"}],
        )
        self.assertFalse(result["is_trading_day"])
        self.assertEqual(result["reason"], "official_closed")

    def test_official_trading_marker_remains_open(self):
        result = market_session_from_calendar_rows(
            date(2026, 1, 2),
            [{"Date": "1150102", "Name": "國曆新年開始交易日"}],
        )
        self.assertTrue(result["is_trading_day"])
        self.assertEqual(result["reason"], "official_open")

    def test_official_makeup_holiday_is_closed(self):
        result = market_session_from_calendar_rows(
            date(2026, 2, 27),
            [
                {
                    "Date": "1150227",
                    "Name": "和平紀念日",
                    "Description": "和平紀念日於2月27日（星期五）補假",
                }
            ],
        )
        self.assertFalse(result["is_trading_day"])
        self.assertEqual(result["reason"], "official_closed")

    def test_unlisted_weekday_and_weekend_have_deterministic_fallback(self):
        self.assertTrue(
            market_session_from_calendar_rows(date(2026, 7, 13), [])["is_trading_day"]
        )
        self.assertFalse(
            market_session_from_calendar_rows(date(2026, 7, 12), [])["is_trading_day"]
        )

    def test_overnight_delay_resolves_previous_completed_session(self):
        resolver = lambda value: {
            "date": value.isoformat(),
            "is_trading_day": value.weekday() < 5,
        }
        target, status = resolve_scheduled_target(
            "mainforce",
            now=datetime(2026, 7, 20, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            session_resolver=resolver,
        )
        self.assertEqual(target, date(2026, 7, 17))
        self.assertEqual(status["stage_cutoff"], "16:00")

    def test_after_cutoff_targets_same_open_session(self):
        resolver = lambda value: {"date": value.isoformat(), "is_trading_day": True}
        target, _ = resolve_scheduled_target(
            "market-close",
            now=datetime(2026, 7, 20, 14, 20, tzinfo=ZoneInfo("Asia/Taipei")),
            session_resolver=resolver,
        )
        self.assertEqual(target, date(2026, 7, 20))


class ScheduledRefreshValidationTests(unittest.TestCase):
    def _snapshot(self) -> dict:
        return {
            "target_date": "2026-07-13",
            "stock_count": 2000,
            "latest_valid_kline_date": "2026-07-13",
            "target_kline_stocks": 1800,
            "latest_institutional_date": "2026-07-13",
            "target_institutional_stocks": 1600,
            "latest_mainforce_date": "2026-07-13",
            "target_mainforce_stocks": 1750,
            "target_mainforce_rows": 25000,
            "target_mainforce_low_density_stocks": 0,
        }

    def test_market_and_mainforce_validators_accept_current_broad_coverage(self):
        snapshot = self._snapshot()
        self.assertTrue(validate_market_close_snapshot(snapshot)["ok"])
        self.assertTrue(validate_mainforce_snapshot(snapshot)["ok"])

    def test_stale_or_narrow_sources_are_observable_failures(self):
        snapshot = self._snapshot()
        snapshot.update(
            {
                "latest_institutional_date": "2026-07-10",
                "target_institutional_stocks": 0,
                "latest_mainforce_date": "2026-07-10",
                "target_mainforce_stocks": 100,
            }
        )
        market = validate_market_close_snapshot(snapshot)
        mainforce = validate_mainforce_snapshot(snapshot)
        self.assertFalse(market["ok"])
        self.assertTrue(any("institutional date" in error for error in market["errors"]))
        self.assertFalse(mainforce["ok"])
        self.assertTrue(any("mainforce coverage" in error for error in mainforce["errors"]))

    def test_dynamic_baseline_and_current_run_source_lag_are_enforced(self):
        snapshot = self._snapshot()
        snapshot.update(
            {
                "baseline_kline_median": 1970,
                "baseline_institutional_median": 1870,
                "baseline_mainforce_median": 1960,
                "target_kline_stocks": 1971,
                "target_institutional_stocks": 1877,
                "target_mainforce_stocks": 1962,
                "target_mainforce_rows": 33000,
            }
        )
        good_run = {
            "stocks_requested": 1971,
            "stocks_loaded": 1938,
            "failed_count": 33,
            "loaded_total": 33000,
            "min_loaded_rows": 1,
            "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
            "stocks_below_required_rows": 0,
            "source_date_counts": {"2026-07-13": 1938},
        }
        self.assertTrue(validate_market_close_snapshot(snapshot)["ok"])
        self.assertTrue(validate_mainforce_snapshot(snapshot, current_run=good_run)["ok"])

        lagged = dict(good_run)
        lagged["source_date_counts"] = {"2026-07-10": 1938}
        result = validate_mainforce_snapshot(snapshot, current_run=lagged)
        self.assertFalse(result["ok"])
        self.assertTrue(any("source-date" in error for error in result["errors"]))

        wrong_policy = dict(good_run)
        wrong_policy["row_floor_policy"] = "legacy-fixed-eight"
        result = validate_mainforce_snapshot(snapshot, current_run=wrong_policy)
        self.assertFalse(result["ok"])
        self.assertTrue(any("row-floor policy" in error for error in result["errors"]))

    def test_single_low_density_stock_cannot_hide_behind_market_average(self):
        snapshot = self._snapshot()
        snapshot["target_mainforce_low_density_stocks"] = 1
        result = validate_mainforce_snapshot(snapshot)
        self.assertFalse(result["ok"])
        self.assertTrue(any("volume-aware row floor" in error for error in result["errors"]))

        current_run = {
            "stocks_requested": 1800,
            "stocks_loaded": 1750,
            "failed_count": 0,
            "stocks_empty_or_untrusted": 50,
            "loaded_total": 25000,
            "min_loaded_rows": 1,
            "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
            "stocks_below_required_rows": 1,
            "source_date_counts": {"2026-07-13": 1750},
        }
        snapshot["target_mainforce_low_density_stocks"] = 0
        result = validate_mainforce_snapshot(snapshot, current_run=current_run)
        self.assertFalse(result["ok"])
        self.assertTrue(any("required row floor" in error for error in result["errors"]))

    def test_early_close_gate_records_but_does_not_require_institutional_release(self):
        snapshot = self._snapshot()
        snapshot.update(
            {
                "latest_institutional_date": "2026-07-10",
                "target_institutional_stocks": 0,
            }
        )
        result = validate_market_close_snapshot(snapshot, require_institutional=False)
        self.assertTrue(result["ok"])
        self.assertFalse(result["thresholds"]["require_institutional"])

    def test_snapshot_counts_only_positive_complete_candles(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic(stock_id TEXT)"))
            conn.execute(
                text(
                    "CREATE TABLE kline_technical("
                    "stock_id TEXT,date TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL)"
                )
            )
            conn.execute(text("CREATE TABLE institutional_daily(stock_id TEXT,date TEXT)"))
            conn.execute(
                text(
                    "CREATE TABLE daily_chip("
                    "stock_id TEXT,date TEXT,buy INTEGER,sell INTEGER)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO stock_basic(stock_id) VALUES "
                    "('2330'),('2454'),('2603'),('8358'),('NVDA')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('2330','2026-07-13',100,101,99,100,1000),"
                    "('2454','2026-07-13',100,101,99,100,1),"
                    "('2603','2026-07-13',100,101,99,100,100),"
                    "('8358','2026-07-13',10,10,10,10,0),"
                    "('9999','2026-07-13',10,10,10,10,100),"
                    "('NVDA','2026-07-13',10,10,10,10,100)"
                )
            )
            conn.execute(text("INSERT INTO institutional_daily VALUES ('2330','2026-07-13')"))
            conn.execute(
                text(
                    "INSERT INTO daily_chip VALUES "
                    "('2330','2026-07-13',10,1),('2330','2026-07-13',10,1),"
                    "('2330','2026-07-13',10,1),('2330','2026-07-13',10,1),"
                    "('2330','2026-07-13',10,1),('2330','2026-07-13',10,1),"
                    "('2330','2026-07-13',10,1),('2330','2026-07-13',10,1),"
                    "('2454','2026-07-13',10,1),('2454','2026-07-13',0,0),"
                    "('2454','2026-07-13',0,0),('2454','2026-07-13',0,0),"
                    "('2454','2026-07-13',0,0),('2454','2026-07-13',0,0),"
                    "('2454','2026-07-13',0,0),('2454','2026-07-13',0,0),"
                    "('2603','2026-07-13',10,1),('2603','2026-07-13',0,0),"
                    "('2603','2026-07-13',0,0),('2603','2026-07-13',0,0),"
                    "('2603','2026-07-13',0,0),('2603','2026-07-13',0,0),"
                    "('2603','2026-07-13',0,0),('2603','2026-07-13',0,0)"
                )
            )

        with Session(engine) as db:
            snapshot = scheduled_data_snapshot(db, date(2026, 7, 13))
            selected = select_active_stock_ids(
                db,
                min_volume=0,
                limit=0,
                as_of=date(2026, 7, 13),
            )

        self.assertEqual(snapshot["stock_count"], 4)
        self.assertEqual(snapshot["target_kline_stocks"], 3)
        self.assertEqual(snapshot["target_institutional_stocks"], 1)
        self.assertEqual(snapshot["target_mainforce_stocks"], 2)
        self.assertEqual(snapshot["target_mainforce_rows"], 9)
        self.assertEqual(snapshot["target_mainforce_full_density_stocks"], 1)
        self.assertEqual(snapshot["target_mainforce_sparse_valid_stocks"], 1)
        self.assertEqual(snapshot["target_mainforce_low_density_stocks"], 1)
        self.assertEqual(snapshot["target_mainforce_below_required_stocks"], 1)
        self.assertEqual(selected, ["2330", "2603", "2454"])
        self.assertEqual(snapshot["target_kline_stocks"], len(selected))


class ScheduledRefreshWorkflowContractTests(unittest.TestCase):
    def test_mutating_export_requires_current_mainforce_attempt(self):
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run({}, refresh_mode="daily", skip_refresh=False)
        current = require_current_mainforce_run(
            {"mainforce": {"latest": {"stocks_requested": 1971}}},
            refresh_mode="daily",
            skip_refresh=False,
        )
        self.assertEqual(current["stocks_requested"], 1971)
        self.assertIsNone(
            require_current_mainforce_run({}, refresh_mode="warm", skip_refresh=False)
        )

    def test_lightweight_workflows_preserve_shared_cache_contract(self):
        root = Path(__file__).resolve().parents[1]
        contracts = {
            "refresh-market-close.yml": 'cron: "20 6 * * 1-5"',
            "refresh-mainforce-latest.yml": 'cron: "20 8 * * 1-5"',
        }
        for filename, cron in contracts.items():
            body = (root / ".github" / "workflows" / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename):
                self.assertIn(cron, body)
                self.assertIn("group: market-database-writer", body)
                self.assertIn("fail-on-cache-miss: true", body)
                self.assertIn("github.run_id", body)
                self.assertIn("github.run_attempt", body)
                self.assertIn("Retain recent market database caches", body)
                self.assertIn("continue-on-error: true", body)
                self.assertIn("Upload refresh diagnostics", body)
                self.assertIn("pip install -r requirements.txt", body)
                self.assertGreaterEqual(body.count("continue-on-error: true"), 2)
                self.assertIn("--attempts 2", body)
                self.assertIn("--retry-seconds 600", body)
                self.assertNotIn("export_static_api.py", body)
                self.assertNotIn("wrangler", body)

        deploy = (root / ".github" / "workflows" / "deploy-cloudflare-pages.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('cron: "10 9 * * 1-5"', deploy)
        self.assertIn("--require-production-freshness", deploy)


if __name__ == "__main__":
    unittest.main()
