from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import ANY, patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.public_data_loader import select_active_stock_ids
from backend.services.refresh_pipeline import _revalidate_mainforce_reuse
from backend.services.sinotrade_chip_loader import SNAPSHOT_ROW_FLOOR_POLICY
from backend.services.scheduled_refresh import (
    market_session_from_calendar_rows,
    resolve_scheduled_target,
    scheduled_data_snapshot,
    validate_mainforce_snapshot,
    validate_market_close_snapshot,
)
from scripts.export_static_api import (
    _run_refresh_with_production_preflight,
    require_current_mainforce_run,
)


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

    def test_twse_2027_last_trading_day_feb01_is_open_while_settlement_and_lny_days_closed(self):
        # Official TWSE 2027 (ROC 116) OpenAPI rows (with <br>) and RWD rows (with \r\n).
        openapi_rows_2027 = [
            {"Date": "1160101", "Name": "中華民國開國紀念日", "Description": "依規定放假1日。"},
            {"Date": "1160104", "Name": "國曆新年開始交易日", "Description": "國曆新年開始交易。"},
            {
                "Date": "1160201",
                "Name": "農曆春節前最後交易日",
                "Description": "農曆春節前最後交易。<br>2月2日及2月3日市場無交易，僅辦理結算交割作業。<br>",
            },
            {"Date": "1160202", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
            {"Date": "1160203", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
            *[
                {
                    "Date": f"11602{day:02d}",
                    "Name": "農曆除夕及春節",
                    "Description": (
                        "依規定於2月4日至2月10日放假7日。"
                        "2月6日及2月7日(初一及初二)適逢例假日，於2月9日（星期二）及2月10日（星期三）補假。"
                    ),
                }
                for day in range(4, 11)
            ],
            {"Date": "1160211", "Name": "農曆春節後開始交易日", "Description": "農曆春節後開始交易。"},
            {
                "Date": "1160301",
                "Name": "和平紀念日",
                "Description": "和平紀念日為2月28日適逢星期日，於3月1日（星期一）補假1日。",
            },
            {
                "Date": "1161231",
                "Name": "117年中華民國開國紀念日",
                "Description": "中華民國開國紀念日為117年1月1日適逢星期六，於116年12月31日（星期五）補假1日。",
            },
        ]
        rwd_rows_2027 = [
            {
                **row,
                "Description": row["Description"].replace("<br>", "\r\n"),
            }
            for row in openapi_rows_2027
        ]

        for label, rows in (("openapi", openapi_rows_2027), ("rwd", rwd_rows_2027)):
            with self.subTest(format=label):
                feb01 = market_session_from_calendar_rows(date(2027, 2, 1), rows)
                self.assertTrue(feb01["is_trading_day"])
                self.assertEqual(feb01["reason"], "official_open")

                jan04 = market_session_from_calendar_rows(date(2027, 1, 4), rows)
                self.assertTrue(jan04["is_trading_day"])
                self.assertEqual(jan04["reason"], "official_open")

                feb11 = market_session_from_calendar_rows(date(2027, 2, 11), rows)
                self.assertTrue(feb11["is_trading_day"])
                self.assertEqual(feb11["reason"], "official_open")

                for closed_day in (
                    date(2027, 1, 1),
                    *(date(2027, 2, d) for d in range(2, 11)),
                    date(2027, 3, 1),
                    date(2027, 12, 31),
                ):
                    res = market_session_from_calendar_rows(closed_day, rows)
                    self.assertFalse(res["is_trading_day"], closed_day.isoformat())
                    self.assertEqual(res["reason"], "official_closed", closed_day.isoformat())

        # resolve_scheduled_target on 2027-02-01 after close and 2027-02-02 must both resolve to 2027-02-01.
        resolver = lambda d: market_session_from_calendar_rows(d, openapi_rows_2027)
        target_feb01, _ = resolve_scheduled_target(
            "market-close",
            now=datetime(2027, 2, 1, 14, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            session_resolver=resolver,
        )
        self.assertEqual(target_feb01, date(2027, 2, 1))
        target_feb02, _ = resolve_scheduled_target(
            "market-close",
            now=datetime(2027, 2, 2, 14, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            session_resolver=resolver,
        )
        self.assertEqual(target_feb02, date(2027, 2, 1))

    def test_twse_legacy_settlement_rows_and_edge_wordings(self):
        # Legacy 2022 format reused Name="農曆春節前最後交易日" on closed settlement-only days
        # whose Description explicitly names the row's own date as having no trading.
        legacy_2022 = [
            {"Date": "1110126", "Name": "農曆春節前最後交易日", "Description": "農曆春節前最後交易。"},
            {"Date": "1110127", "Name": "農曆春節前最後交易日", "Description": "1月27日市場無交易，僅辦理結算交割作業。"},
            {"Date": "1110128", "Name": "農曆春節前最後交易日", "Description": "1月28日市場無交易，僅辦理結算交割作業。"},
        ]
        self.assertTrue(market_session_from_calendar_rows(date(2022, 1, 26), legacy_2022)["is_trading_day"])
        self.assertFalse(market_session_from_calendar_rows(date(2022, 1, 27), legacy_2022)["is_trading_day"])
        self.assertFalse(market_session_from_calendar_rows(date(2022, 1, 28), legacy_2022)["is_trading_day"])

        # 2023 format matches 2027's multiline Description wording.
        rows_2023 = [
            {
                "Date": "1120117",
                "Name": "農曆春節前最後交易日",
                "Description": "農曆春節前最後交易。\r\n1月18日及1月19日市場無交易，僅辦理結算交割作業。",
            },
            {"Date": "1120118", "Name": "市場無交易，僅辦理結算交割作業", "Description": ""},
            {"Date": "1120119", "Name": "市場無交易，僅辦理結算交割作業", "Description": ""},
        ]
        self.assertTrue(market_session_from_calendar_rows(date(2023, 1, 17), rows_2023)["is_trading_day"])
        self.assertFalse(market_session_from_calendar_rows(date(2023, 1, 18), rows_2023)["is_trading_day"])
        self.assertFalse(market_session_from_calendar_rows(date(2023, 1, 19), rows_2023)["is_trading_day"])

        # Edge cases: single-sentence comma split, date ranges, same-day markers, and dateless fail-closed.
        self.assertTrue(
            market_session_from_calendar_rows(
                date(2027, 2, 1),
                [
                    {
                        "Date": "1160201",
                        "Name": "農曆春節前最後交易日",
                        "Description": "2月1日為農曆春節前最後交易日，2月2日至2月3日市場無交易。",
                    }
                ],
            )["is_trading_day"]
        )
        self.assertFalse(
            market_session_from_calendar_rows(
                date(2027, 2, 1),
                [
                    {
                        "Date": "1160201",
                        "Name": "農曆春節前最後交易日",
                        "Description": "2月1日至2月3日停止交易。",
                    }
                ],
            )["is_trading_day"]
        )
        self.assertFalse(
            market_session_from_calendar_rows(
                date(2027, 2, 1),
                [
                    {
                        "Date": "1160201",
                        "Name": "農曆春節前最後交易日",
                        "Description": "當日因颱風休市。",
                    }
                ],
            )["is_trading_day"]
        )
        self.assertFalse(
            market_session_from_calendar_rows(
                date(2027, 2, 1),
                [
                    {
                        "Date": "1160201",
                        "Name": "農曆春節前最後交易日",
                        "Description": "市場無交易，僅辦理結算交割作業。",
                    }
                ],
            )["is_trading_day"]
        )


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
    def test_mainforce_history_defaults_and_status_use_sixty_sessions(self):
        root = Path(__file__).resolve().parents[1]
        env_example = (root / ".env.example").read_text(encoding="utf-8")
        refresh_pipeline = (root / "backend" / "services" / "refresh_pipeline.py").read_text(
            encoding="utf-8"
        )
        data_status = (root / "backend" / "services" / "data_status.py").read_text(
            encoding="utf-8"
        )

        self.assertIn("DATA_REFRESH_MAINFORCE_LIMIT=0", env_example)
        self.assertIn("DATA_REFRESH_MAINFORCE_HISTORY_DAYS=60", env_example)
        self.assertIn("DATA_REFRESH_MAINFORCE_MIN_HISTORY_DAYS=60", env_example)
        self.assertIn("data_refresh_mainforce_min_history_days or 60", refresh_pipeline)
        self.assertIn("HAVING COUNT(DISTINCT date) >= 60", data_status)
        self.assertIn('"history_ready_days": 60', data_status)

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

    def test_mutating_export_accepts_only_three_way_verified_persisted_reuse(self):
        evidence = {
            "ok": True,
            "target_date": "2026-07-13",
            "market": {"ok": True},
            "mainforce": {"ok": True},
            "errors": [],
        }
        refresh_result = {
            "production_preflight": evidence,
            "mainforce_reuse_check": evidence,
            "mainforce": {
                "latest": {
                    "status": "reused_verified_snapshot",
                    "reused_verified_snapshot": True,
                    "verified_target_date": "2026-07-13",
                    "stocks_requested": 0,
                }
            },
        }
        current = require_current_mainforce_run(
            refresh_result,
            refresh_mode="daily",
            skip_refresh=False,
            final_freshness=evidence,
        )
        self.assertTrue(current["reused_verified_snapshot"])

        stale_final = {**evidence, "ok": False, "errors": ["stale"]}
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                refresh_result,
                refresh_mode="daily",
                skip_refresh=False,
                final_freshness=stale_final,
            )
        wrong_target = {**evidence, "target_date": "2026-07-14"}
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                refresh_result,
                refresh_mode="daily",
                skip_refresh=False,
                final_freshness=wrong_target,
            )
        missing_target = {**evidence, "target_date": None}
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                {**refresh_result, "production_preflight": missing_target},
                refresh_mode="daily",
                skip_refresh=False,
                final_freshness=evidence,
            )
        with self.assertRaises(RuntimeError):
            require_current_mainforce_run(
                refresh_result,
                refresh_mode="full",
                skip_refresh=False,
                final_freshness=evidence,
            )

    def test_lightweight_workflows_preserve_shared_cache_contract(self):
        root = Path(__file__).resolve().parents[1]
        contracts = {
            "refresh-market-close.yml": ('cron: "20 6 * * 1-5"', "--attempts 2"),
            "refresh-mainforce-latest.yml": ('cron: "45 8 * * 1-5"', "--attempts 5"),
        }
        for filename, (cron, expected_attempts) in contracts.items():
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
                self.assertIn(expected_attempts, body)
                self.assertIn("--retry-seconds 600", body)
                self.assertNotIn("export_static_api.py", body)

        market_close = (root / ".github" / "workflows" / "refresh-market-close.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('cron: "45 5 * * 1-5"', market_close)
        self.assertIn('cron: "5 6 * * 1-5"', market_close)
        self.assertIn("export_incremental_static.py", market_close)
        self.assertIn("--kind kline", market_close)
        self.assertIn("static-pages-dist-", market_close)
        self.assertIn('WRANGLER_VERSION: "4.112.0"', market_close)
        self.assertIn("wrangler pages deploy", market_close)
        self.assertIn("official_holiday", market_close)
        self.assertIn("already_ok", market_close)

        mainforce_latest = (
            root / ".github" / "workflows" / "refresh-mainforce-latest.yml"
        ).read_text(encoding="utf-8")
        self.assertNotIn("wrangler", mainforce_latest)
        self.assertIn("official_holiday", mainforce_latest)

        etf_refresh = (
            root / ".github" / "workflows" / "refresh-etf-holdings.yml"
        ).read_text(encoding="utf-8")
        for expected in (
            'cron: "40 12 * * 1-5"',
            'cron: "40 14 * * 1-5"',
            "group: market-database-writer",
            "fail-on-cache-miss: true",
            "refresh_etf_stage.py",
            "--kind etf",
            "static-pages-dist-",
            'WRANGLER_VERSION: "4.112.0"',
            "wrangler pages deploy",
            "official_holiday",
            "already_ok",
        ):
            self.assertIn(expected, etf_refresh)

        deploy = (root / ".github" / "workflows" / "deploy-cloudflare-pages.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('cron: "10 9 * * 1-5"', deploy)
        self.assertIn('cron: "30 1 * * 6"', deploy)
        self.assertIn("--require-production-freshness", deploy)
        self.assertIn("run-name:", deploy)
        self.assertIn("pages:${{ inputs.project_name || 'twn-stock-market-analysis' }}", deploy)
        self.assertIn('DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT: "0"', deploy)
        self.assertIn("Save successful Pages snapshot", deploy)
        self.assertIn("static-pages-dist-", deploy)
        self.assertIn('WRANGLER_VERSION: "4.112.0"', deploy)
        self.assertIn("tdcc_unchanged", deploy)

        mainforce_backfill = (
            root / ".github" / "workflows" / "backfill-mainforce.yml"
        ).read_text(encoding="utf-8")
        self.assertIn('cron: "20 14 * * 3"', mainforce_backfill)
        self.assertIn('cron: "20 18 * * 6"', mainforce_backfill)
        self.assertIn('LIMIT="60"', mainforce_backfill)
        self.assertIn('LIMIT="240"', mainforce_backfill)
        self.assertNotIn('LIMIT="24"', mainforce_backfill)
        self.assertIn("group: market-database-writer", mainforce_backfill)
        self.assertIn("fail-on-cache-miss: true", mainforce_backfill)
        self.assertIn("github.run_id", mainforce_backfill)
        self.assertIn("github.run_attempt", mainforce_backfill)
        self.assertIn("database_mutated", mainforce_backfill)
        self.assertIn("continue-on-error: true", mainforce_backfill)


class ProductionExportPreflightTests(unittest.TestCase):
    def test_daily_production_export_passes_strict_preflight_into_pipeline(self):
        evidence = {
            "ok": True,
            "target_date": "2026-07-13",
            "snapshot": {"target_mainforce_below_required_stocks": 0},
            "market": {"ok": True},
            "mainforce": {"ok": True},
            "errors": [],
        }
        with patch(
            "scripts.export_static_api.production_freshness_report",
            return_value=evidence,
        ) as preflight, patch(
            "scripts.export_static_api.run_refresh_pipeline",
            return_value={"mode": "daily"},
        ) as pipeline:
            result, observed = _run_refresh_with_production_preflight(
                object(),
                refresh_mode="daily",
                skip_refresh=False,
                require_production_freshness=True,
                progress_cb=None,
            )

        preflight.assert_called_once()
        self.assertIs(observed, evidence)
        self.assertIs(result["production_preflight"], evidence)
        self.assertIs(pipeline.call_args.kwargs["mainforce_reuse_preflight"], evidence)

    def test_preflight_exception_is_observable_and_keeps_repair_pipeline_enabled(self):
        with patch(
            "scripts.export_static_api.production_freshness_report",
            side_effect=RuntimeError("calendar unavailable"),
        ), patch(
            "scripts.export_static_api.run_refresh_pipeline",
            return_value={"mode": "daily"},
        ) as pipeline:
            result, observed = _run_refresh_with_production_preflight(
                object(),
                refresh_mode="daily",
                skip_refresh=False,
                require_production_freshness=True,
                progress_cb=None,
            )

        self.assertFalse(observed["ok"])
        self.assertIn("calendar unavailable", observed["errors"][0])
        self.assertIs(result["production_preflight"], observed)
        self.assertIs(
            pipeline.call_args.kwargs["mainforce_reuse_preflight"],
            observed,
        )

    def test_reuse_is_revalidated_after_market_and_quality_mutations(self):
        preflight = {"ok": True, "target_date": "2026-07-13", "errors": []}
        accepted_report = {
            "ok": True,
            "target_date": "2026-07-13",
            "snapshot": {"target_mainforce_below_required_stocks": 0},
            "market": {"ok": True, "errors": []},
            "mainforce": {"ok": True, "errors": []},
            "errors": [],
        }
        with patch(
            "backend.services.refresh_pipeline.production_freshness_report",
            return_value=accepted_report,
        ) as freshness_reader:
            accepted = _revalidate_mainforce_reuse(object(), preflight)

        freshness_reader.assert_called_once_with(ANY)
        self.assertTrue(accepted["ok"])

        with patch(
            "backend.services.refresh_pipeline.production_freshness_report",
            return_value={
                **accepted_report,
                "ok": False,
                "mainforce": {"ok": False, "errors": ["density failed"]},
                "errors": ["density failed"],
            },
        ):
            rejected = _revalidate_mainforce_reuse(object(), preflight)

        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["errors"], ["density failed"])

        with patch(
            "backend.services.refresh_pipeline.production_freshness_report",
            return_value={**accepted_report, "target_date": "2026-07-14"},
        ):
            drifted = _revalidate_mainforce_reuse(object(), preflight)

        self.assertFalse(drifted["ok"])
        self.assertIn("target changed", drifted["errors"][0])

    def test_watchdog_dispatches_only_existing_refresh_workflows(self):
        root = Path(__file__).resolve().parents[1]
        body = (root / ".github" / "workflows" / "daily-refresh-watchdog.yml").read_text(
            encoding="utf-8"
        )
        for cron in (
            'cron: "35 6 * * 1-5"',
            'cron: "25 9 * * 1-5"',
            'cron: "35 10 * * 1-5"',
            'cron: "5 14 * * 1-5"',
            'cron: "5 15 * * 1-5"',
        ):
            self.assertIn(cron, body)
        self.assertIn("actions: write", body)
        self.assertIn("workflow_state", body)
        self.assertIn("circuit_open", body)
        self.assertIn("MAX_DAILY_RECOVERY_DISPATCHES", body)
        self.assertIn("official_holiday", body)
        self.assertIn('group: daily-refresh-watchdog', body)
        self.assertIn('DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}', body)
        self.assertIn('--branch "${DEFAULT_BRANCH}"', body)
        self.assertIn('--ref "${DEFAULT_BRANCH}"', body)
        self.assertNotIn('GITHUB_REF_NAME', body)
        self.assertIn("Stop at the first missing", body)
        production_marker = "pages:twn-stock-market-analysis mode:"
        self.assertIn(production_marker, body)
        self.assertIn("startswith($marker)", body)
        self.assertNotIn("contains($marker)", body)
        self.assertFalse("pages:twn-stock-market-analysis-staging mode:daily".startswith(production_marker))
        self.assertIn("refresh-market-close.yml", body)
        self.assertIn("refresh-mainforce-latest.yml", body)
        self.assertIn("deploy-cloudflare-pages.yml", body)
        self.assertIn("backfill-mainforce.yml", body)
        self.assertIn('-f stock_limit=60', body)
        self.assertNotIn('-f stock_limit=24', body)
        self.assertIn("refresh_mode=daily", body)
        self.assertNotIn("export_static_api.py", body)
        self.assertNotIn("wrangler", body)

    def test_kline_history_backfill_runs_weekly_with_conditional_cache_save(self):
        root = Path(__file__).resolve().parents[1]
        history_backfill = (
            root / ".github" / "workflows" / "backfill-kline-history.yml"
        ).read_text(encoding="utf-8")
        self.assertIn('cron: "0 3 * * 6"', history_backfill)
        self.assertIn("group: market-database-writer", history_backfill)
        self.assertIn('default: "240"', history_backfill)
        self.assertIn("database_mutated", history_backfill)

    def test_oracle_shadow_cache_namespace_cannot_match_production_restore_prefix(self):
        root = Path(__file__).resolve().parents[1]
        mirror = (root / ".github" / "workflows" / "mirror-oci-caches.yml").read_text(
            encoding="utf-8"
        )
        helper = (root / "ops" / "oci" / "bin" / "mirror-authorities.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("oci-shadow-market-db", mirror)
        self.assertIn("oci-shadow-pages", mirror)
        self.assertIn("static-market-db-oci", mirror)
        self.assertIn("static-pages-dist-oci", mirror)
        self.assertFalse("oci-shadow-market-db".startswith("static-market-db-"))
        self.assertFalse("oci-shadow-pages".startswith("static-pages-dist-"))
        self.assertIn("sudo -u twnstock /usr/local/sbin/twn-stock-mirror-authorities", mirror)
        self.assertNotIn('/srv/twn-stock/db/current/chip_strategy.db', mirror)
        self.assertIn('PUBLISH_MODE=', helper)
        self.assertIn('exec 9>"${DATA_ROOT}/locks/pipeline.lock"', helper)

    def test_oracle_cutover_wrapper_is_a_single_full_production_dispatch(self):
        root = Path(__file__).resolve().parents[1]
        wrapper = (root / "ops" / "oci" / "bin" / "run-stage.sh").read_text(
            encoding="utf-8"
        )
        cutover_start = wrapper.index("  cutover)\n")
        cutover_end = wrapper.index("  verify)\n", cutover_start)
        cutover = wrapper[cutover_start:cutover_end]

        self.assertIn('if [ "${TWN_STOCK_PUBLISH}" != shadow ]; then', cutover)
        self.assertIn("oci_pipeline.py run full", cutover)
        self.assertEqual(cutover.count("--publish production"), 1)
        self.assertNotIn('--publish "${TWN_STOCK_PUBLISH}"', cutover)
        self.assertIn('if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]', wrapper)
        self.assertIn('if [ "$#" -eq 2 ] && [ "${STAGE}" != acceptance ]', wrapper)
        self.assertIn("only acceptance accepts a second mode argument", wrapper)
        self.assertIn("acceptance mode must be collect or require-ready", wrapper)

    def test_oracle_runner_secrets_and_backup_restore_are_isolated(self):
        root = Path(__file__).resolve().parents[1]
        public_env = (root / "ops" / "oci" / "pipeline.env.example").read_text(
            encoding="utf-8"
        )
        secret_env = (root / "ops" / "oci" / "secrets.env.example").read_text(
            encoding="utf-8"
        )
        bootstrap = (root / "ops" / "oci" / "bin" / "bootstrap-authorities.sh").read_text(
            encoding="utf-8"
        )
        release_sync = (root / "ops" / "oci" / "bin" / "sync-release.sh").read_text(
            encoding="utf-8"
        )
        backup = (root / "ops" / "oci" / "bin" / "backup.sh").read_text(
            encoding="utf-8"
        )
        restore_drill = (root / "ops" / "oci" / "bin" / "verify-backup.sh").read_text(
            encoding="utf-8"
        )
        cloud_init = (root / "ops" / "oci" / "terraform" / "cloud-init.yaml.tftpl").read_text(
            encoding="utf-8"
        )
        mirror = (root / "ops" / "oci" / "bin" / "mirror-authorities.sh").read_text(
            encoding="utf-8"
        )
        bootstrap_workflow = (
            root / ".github" / "workflows" / "bootstrap-oci-authorities.yml"
        ).read_text(encoding="utf-8")
        systemd_units = [
            (root / "ops" / "oci" / "systemd" / name).read_text(encoding="utf-8")
            for name in (
                "twn-stock@.service",
                "twn-stock-backup.service",
                "twn-stock-release-sync.service",
            )
        ]

        for key in ("CLOUDFLARE_API_TOKEN", "FINMIND_TOKEN", "ALERT_SMTP_PASSWORD"):
            self.assertNotIn(f"{key}=", public_env)
            self.assertIn(f"{key}=", secret_env)
        self.assertNotIn("source /etc/twn-stock/pipeline.env", bootstrap)
        self.assertIn("closed production whitelist", bootstrap)
        self.assertIn("twnrunner ALL=(twnstock) NOPASSWD: /usr/local/sbin/twn-stock-mirror-authorities", release_sync)
        self.assertNotIn("twnrunner ALL=(root) NOPASSWD: ALL", release_sync)
        self.assertIn("twn-stock-verify-backup", backup)
        self.assertIn("authority.json", backup)
        self.assertIn("database_release", backup)
        self.assertLess(backup.index("twn-stock-verify-backup"), backup.index("rclone copy"))
        self.assertLess(backup.index("rclone copy"), backup.index("oci_shadow_acceptance.py collect"))
        self.assertIn("validate_bootstrap_authority", restore_drill)
        self.assertIn("authority_database_sha256", restore_drill)
        self.assertIn("target_kline_stocks", restore_drill)
        self.assertIn('"required_stock_id": required_stock_id', restore_drill)
        self.assertIn('"required_stock_kline_count": required_stock_kline_count', restore_drill)
        self.assertNotIn(
            'payload["database_sha256"] != payload["authority_database_sha256"]',
            restore_drill,
        )
        self.assertIn("backup archive path escapes restore root", restore_drill)
        self.assertLess(
            backup.index("atomic_write_payload(latest)"),
            backup.index("atomic_write_payload(historical)"),
        )
        self.assertLess(
            backup.rindex("atomic_write_payload(historical)"),
            backup.index('-mtime +7 -exec rm -rf'),
        )
        self.assertIn("/usr/bin/timeout --signal=TERM --kill-after=30s 20m", backup)
        self.assertGreaterEqual(
            backup.count("/usr/bin/timeout --signal=TERM --kill-after=30s 5m"),
            2,
        )
        self.assertIn("previous_latest", backup)
        self.assertIn("optional R2 copy failed", backup)
        self.assertIn('"purge_exit_code": r2_purge_exit_code', backup)
        self.assertIn("Evidence must never become more durable", backup)
        release_fsync = backup.index("for member in release.iterdir()")
        first_sample = backup.index("pending_epoch, pending_at, pending_resource")
        committed_sample = backup.index("committed_epoch, committed_at, committed_resource")
        final_guard = backup.index("final_epoch, final_at, final_resource")
        self.assertLess(release_fsync, first_sample)
        self.assertLess(backup.index("atomic_write_payload(historical)"), committed_sample)
        self.assertLess(backup.rindex("atomic_write_payload(historical)"), final_guard)
        self.assertIn('payload["evidence_commit_state"] = "pending"', backup)
        self.assertIn('payload["evidence_commit_state"] = "awaiting_guard"', backup)
        durable_marker = backup.index("exclusive_write_bytes(commit_marker, encode_payload(marker_payload))")
        self.assertLess(final_guard, durable_marker)
        self.assertLess(durable_marker, backup.index('-mtime +7 -exec rm -rf'))
        self.assertIn('"evidence_sha256": hashlib.sha256(committed_bytes).hexdigest()', backup)
        self.assertIn('rclone purge "r2:${R2_BUCKET}/daily/${STAMP}"', backup)
        self.assertIn("removed_stale_backup_state", backup)
        finalizer_marker = '    "${r2_configured}" "${r2_rc}" "${r2_purge_rc}" <<\'PY\'\n'
        finalizer_start = backup.index(finalizer_marker) + len(finalizer_marker)
        finalizer_end = backup.index("\nPY\n", finalizer_start)
        compile(backup[finalizer_start:finalizer_end], "backup-finalizer", "exec")
        self.assertIn('("restore-drills", 0o750)', cloud_init)
        self.assertIn('("state/backup-verifications", 0o750)', cloud_init)
        self.assertIn("prepare-bootstrap-layout", bootstrap)
        for consumer in (
            backup,
            restore_drill,
            mirror,
            bootstrap,
            release_sync,
            bootstrap_workflow,
            *systemd_units,
        ):
            self.assertIn("validate-root", consumer)

    def test_temporary_cache_stager_runner_is_x64_ephemeral_and_fail_closed(self):
        root = Path(__file__).resolve().parents[1]
        installer = (
            root / "ops" / "oci" / "bin" / "install-cache-stager-runner.sh"
        ).read_text(encoding="utf-8")
        arm_installer = (
            root / "ops" / "oci" / "bin" / "install-github-runner.sh"
        ).read_text(encoding="utf-8")
        workflow = (
            root / ".github" / "workflows" / "stage-oci-cache-transfer.yml"
        ).read_text(encoding="utf-8")

        self.assertIn('RUNNER_VERSION="2.339.1"', installer)
        self.assertIn(
            'RUNNER_SHA256="54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"',
            installer,
        )
        self.assertIn("actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz", installer)
        self.assertNotIn("actions-runner-linux-arm64", installer)
        self.assertIn('RUNNER_USER="twnrunner"', installer)
        self.assertIn('TRANSFER_ROOT="/var/lib/twn-stock-authority-transfer"', installer)
        self.assertIn('-m 0700 "${TRANSFER_ROOT}"', installer)
        self.assertIn('${RUNNER_ROOT} must be absent before installing a fresh runner', installer)
        self.assertLess(
            installer.index('install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${RUNNER_ROOT}"'),
            installer.index("RUNTIME_OWNED=true", installer.index("cleanup()")),
        )
        self.assertIn("--ephemeral --disableupdate", installer)
        self.assertIn('--labels "oci-cache-stager"', installer)
        self.assertIn("set +x", installer)
        self.assertIn('if [ "$#" -ne 0 ]', installer)
        self.assertNotIn('${1:-}', installer)
        self.assertIn("unset RUNNER_TOKEN", installer)
        self.assertIn("export -n TOKEN", installer)
        self.assertIn("read -r -s", installer)
        self.assertIn('IFS= read -r TOKEN || [ -n "${TOKEN}" ]', installer)
        self.assertIn("UTF8_BOM=$'\\xEF\\xBB\\xBF'", installer)
        self.assertIn('TOKEN="${TOKEN#"${UTF8_BOM}"}"', installer)
        self.assertIn("tr -d '\\015'", installer)
        self.assertIn('RUNTIME_OWNED=false', installer)
        self.assertIn('CONFIG_ATTEMPTED=false', installer)
        self.assertIn('SERVICE_INSTALLED=false', installer)
        self.assertIn('${SERVICE_PATH} already exists; deregister and remove', installer)
        self.assertIn('systemctl disable --now "${SERVICE_NAME}"', installer)
        self.assertIn('systemctl is-active --quiet "${SERVICE_NAME}"', installer)
        self.assertIn('[ "${CONFIG_ATTEMPTED}" = false ]', installer)
        self.assertIn("metadata firewall retained until explicit runner teardown", installer)
        self.assertIn("must belong only to primary group", installer)
        self.assertIn('pgrep -u "${RUNNER_USER}"', installer)
        self.assertIn('export ACTIONS_RUNNER_INPUT_TOKEN="${TOKEN}"', installer)
        self.assertIn("/usr/sbin/runuser --preserve-environment", installer)
        self.assertNotIn('--token "${TOKEN}"', installer)
        self.assertIn('elif [ "${RUNTIME_OWNED}" = true ]', installer)
        self.assertIn("ExecStopPost=-/usr/bin/rm -f", installer)
        self.assertIn("iptables -I OUTPUT -d 169.254.169.254 -p tcp --dport 80", installer)
        self.assertIn("--uid-owner \"${RUNNER_USER}\" -j REJECT", installer)
        self.assertNotIn("IPAddressDeny=169.254.169.254", installer)
        self.assertIn("User=twnrunner", installer)
        self.assertIn("Group=twnrunner", installer)

        self.assertIn('test "$(/usr/bin/id -un)" = twnrunner', workflow)
        self.assertIn('test "$(/usr/bin/id -u)" -ne 0', workflow)
        self.assertIn('test "$(/usr/bin/id -gn)" = twnrunner', workflow)
        self.assertIn('test "${groups}" = twnrunner', workflow)
        self.assertIn('test ! -L "${ROOT}"', workflow)
        self.assertIn(
            'test "$(/usr/bin/stat -c \'%U:%G:%a\' "${ROOT}")" = "twnrunner:twnrunner:700"',
            workflow,
        )
        self.assertNotIn("secrets.", workflow)
        self.assertIn("actions-runner-linux-arm64", arm_installer)
        self.assertIn('--labels "oci-bootstrap"', arm_installer)

    def test_persistent_arm_runner_install_is_pinned_and_fail_closed(self):
        root = Path(__file__).resolve().parents[1]
        installer = (
            root / "ops" / "oci" / "bin" / "install-github-runner.sh"
        ).read_text(encoding="utf-8")

        self.assertIn("set +x", installer)
        self.assertIn('if [ "$#" -ne 0 ] || [ "$(id -u)" -ne 0 ]', installer)
        self.assertNotIn("${1:-}", installer)
        self.assertIn("unset RUNNER_TOKEN", installer)
        self.assertIn("export -n TOKEN", installer)
        self.assertIn("read -r -s", installer)
        self.assertIn('IFS= read -r TOKEN || [ -n "${TOKEN}" ]', installer)
        self.assertIn("UTF8_BOM=$'\\xEF\\xBB\\xBF'", installer)
        self.assertIn('TOKEN="${TOKEN#"${UTF8_BOM}"}"', installer)
        self.assertIn("tr -d '\\015'", installer)
        self.assertIn('RUNNER_VERSION="2.339.1"', installer)
        self.assertIn(
            'RUNNER_SHA256="e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0"',
            installer,
        )
        self.assertIn("curl --proto '=https' --tlsv1.2 -fL", installer)
        self.assertIn("root:root:600", installer)
        self.assertIn("--unattended --disableupdate --replace", installer)
        self.assertNotIn("--ephemeral", installer)
        self.assertNotIn("./svc.sh", installer)
        self.assertIn('SERVICE_NAME="twn-stock-github-runner.service"', installer)
        self.assertIn("User=twnrunner", installer)
        self.assertIn("Group=twnrunner", installer)
        self.assertIn("SupplementaryGroups=twnstock", installer)
        self.assertIn("UMask=0077", installer)
        self.assertIn("KillMode=control-group", installer)
        self.assertNotIn("NoNewPrivileges", installer)
        self.assertNotIn("ExecStopPost", installer)
        self.assertIn("/usr/sbin/nologin", installer)
        self.assertIn('"${BOOTSTRAP_ROOT}|root:twnstock:750"', installer)
        self.assertIn('"${BOOTSTRAP_ROOT}/import|${RUNNER_USER}:twnstock:750"', installer)
        self.assertIn("CONFIGURED=false", installer)
        self.assertIn("CONFIG_ATTEMPTED=false", installer)
        self.assertIn('pgrep -u "${RUNNER_USER}"', installer)
        self.assertIn('export ACTIONS_RUNNER_INPUT_TOKEN="${TOKEN}"', installer)
        self.assertIn("/usr/sbin/runuser --preserve-environment", installer)
        self.assertNotIn('--token "${TOKEN}"', installer)
        self.assertIn("RUNTIME_OWNED=false", installer)
        self.assertIn("SERVICE_INSTALLED=false", installer)
        self.assertIn("runner runtime was retained because registration may have reached GitHub", installer)
        self.assertIn("explicitly deregister", installer)
        self.assertIn('rm -rf -- "${RUNNER_ROOT}/_diag"', installer)
        self.assertIn('>/dev/null 2>&1', installer)

    def test_runner_token_stdin_accepts_a_final_line_without_newline(self):
        root = Path(__file__).resolve().parents[1]
        bash = shutil.which("bash")
        if not bash and os.name == "nt":
            git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
            bash = str(git_bash) if git_bash.is_file() else None
        if not bash:
            self.skipTest("bash is required for stdin transport test")
        safe_read = 'IFS= read -r TOKEN || [ -n "${TOKEN}" ]'
        for relative in (
            "ops/oci/bin/install-github-runner.sh",
            "ops/oci/bin/install-cache-stager-runner.sh",
        ):
            installer = (root / relative).read_text(encoding="utf-8")
            self.assertIn(safe_read, installer)
            self.assertIn("export -n TOKEN", installer)

        result = subprocess.run(
            [
                bash,
                "-c",
                'set -euo pipefail; TOKEN=""; '
                'IFS= read -r TOKEN || [ -n "${TOKEN}" ]; '
                'test "${TOKEN}" = "token-without-newline"',
            ],
            input="token-without-newline",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        environment = dict(os.environ)
        environment.update(TOKEN="ambient-export", RUNNER_TOKEN="registration-secret")
        result = subprocess.run(
            [
                bash,
                "-c",
                'set -euo pipefail; TOKEN="${RUNNER_TOKEN:-}"; '
                'export -n TOKEN; unset RUNNER_TOKEN; '
                'while IFS= read -r name; do unset "${name}" 2>/dev/null || true; '
                'done < <(compgen -e); '
                'test "${TOKEN}" = "registration-secret"',
            ],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_persistent_runner_workflows_gate_identity_before_sensitive_steps(self):
        root = Path(__file__).resolve().parents[1]
        bootstrap = (
            root / ".github" / "workflows" / "bootstrap-oci-authorities.yml"
        ).read_text(encoding="utf-8")
        mirror = (
            root / ".github" / "workflows" / "mirror-oci-caches.yml"
        ).read_text(encoding="utf-8")

        self.assertLess(
            bootstrap.index("Verify dedicated A1 runner isolation"),
            bootstrap.index("actions/checkout@"),
        )
        self.assertLess(
            mirror.index("Verify dedicated A1 runner isolation"),
            mirror.index("Snapshot current authorities"),
        )
        for workflow in (bootstrap, mirror):
            self.assertIn('test "$(id -un)" = twnrunner', workflow)
            self.assertIn('test "$(id -u)" -ne 0', workflow)
            self.assertIn('test "$(id -gn)" = twnrunner', workflow)
            self.assertIn('test "${groups}" = "twnrunner:twnstock"', workflow)
            self.assertIn("test ! -L", workflow)
            self.assertIn('test "$(realpath -e -- "${path}")" = "${path}"', workflow)
            self.assertIn("assert_directory /opt/actions-runner twnrunner:twnrunner:700", workflow)
        self.assertIn(
            "assert_directory /var/lib/twn-stock-bootstrap root:twnstock:750",
            bootstrap,
        )
        self.assertIn(
            "assert_directory /var/lib/twn-stock-bootstrap/import twnrunner:twnstock:750",
            bootstrap,
        )
        self.assertIn(
            "assert_directory /var/lib/twn-stock-mirror twnstock:twnstock:750",
            mirror,
        )

    def test_bootstrap_root_helper_uses_only_a_sealed_snapshot(self):
        root = Path(__file__).resolve().parents[1]
        bootstrap = (
            root / "ops" / "oci" / "bin" / "bootstrap-authorities.sh"
        ).read_text(encoding="utf-8")

        seal_start = bootstrap.index('python3 - "${IMPORT}" "${SEALED_ROOT}"')
        sealed_sources = bootstrap.index('DB_SOURCE="${SEALED_ROOT}/chip_strategy.db"')
        whitelist_parse = bootstrap.index('python3 - "${PIPELINE_SOURCE}" "${SECRETS_SOURCE}"')
        self.assertLess(seal_start, sealed_sources)
        self.assertLess(sealed_sources, whitelist_parse)
        self.assertNotIn('DB_SOURCE="${IMPORT}', bootstrap)
        self.assertNotIn('SITE_SOURCE="${IMPORT}', bootstrap)
        self.assertIn('SEALED_BASE="${ROOT}/bootstrap-sealed"', bootstrap)
        self.assertIn("prepare-bootstrap-layout", bootstrap)
        self.assertNotIn('install -d -o root -g root -m 0700 "${SEALED_BASE}"', bootstrap)
        self.assertIn('test "$(stat -c \'%U:%G:%a\' -- "${SEALED_BASE}")" = "root:root:700"', bootstrap)
        self.assertIn('expected_root = {"chip_strategy.db", "dist", "pipeline.env", "secrets.env"}', bootstrap)
        self.assertIn("os.O_NOFOLLOW", bootstrap)
        self.assertIn("os.O_NONBLOCK", bootstrap)
        self.assertIn("value.st_nlink != 1", bootstrap)
        self.assertIn("is not a regular file or directory", bootstrap)
        self.assertIn("changed while it was being sealed", bootstrap)
        self.assertIn("trap cleanup_bootstrap EXIT", bootstrap)
        self.assertIn('BOOTSTRAP_LOCK_DIR="/run/twn-stock-bootstrap"', bootstrap)
        self.assertIn('BOOTSTRAP_LOCK="${BOOTSTRAP_LOCK_DIR}/bootstrap.lock"', bootstrap)
        self.assertIn("if ! flock -n 8", bootstrap)
        marker_check = bootstrap.index("bootstrap-marker-status")
        timer_disable = bootstrap.index('systemctl disable --now "${TIMERS[@]}"')
        self.assertLess(marker_check, timer_disable)
        self.assertIn('if [ "${MARKER_RC}" -ne 3 ]', bootstrap)
        self.assertIn("mark-bootstrap-complete", bootstrap)
        self.assertIn('timers were left unchanged', bootstrap)
        self.assertIn('STAMP="bootstrap-$(date -u +%Y%m%dT%H%M%SZ)-$$"', bootstrap)
        self.assertIn("max_entries = 30_000", bootstrap)
        self.assertIn("max_site_files = 20_000", bootstrap)
        self.assertIn("max_depth = 64", bootstrap)
        self.assertIn("max_database_bytes = 8 * 1024**3", bootstrap)
        self.assertIn("max_site_bytes = 4 * 1024**3", bootstrap)
        self.assertIn("max_environment_file_bytes = 1024**2", bootstrap)
        self.assertIn("max_total_bytes = max_database_bytes + max_site_bytes", bootstrap)
        self.assertIn("min_free_bytes = 8 * 1024**3", bootstrap)
        self.assertIn("metadata_allowance_per_entry_bytes = 16 * 1024", bootstrap)
        self.assertIn("self.promotion_bytes", bootstrap)
        self.assertIn("allocated_size = ((size + fragment_size - 1)", bootstrap)
        self.assertIn("os.fstatvfs", bootstrap)
        self.assertIn("def require_promotion_headroom", bootstrap)
        self.assertIn("budget.require_promotion_headroom(destination_root_fd)", bootstrap)
        self.assertIn("PROMOTION_STARTED=true", bootstrap)
        self.assertIn("PROMOTION_COMMITTED=true", bootstrap)
        self.assertIn('rm -rf -- "${DB_RELEASE}"', bootstrap)
        self.assertIn('rm -rf -- "${SITE_RELEASE_ROOT}"', bootstrap)
        self.assertIn("authority copy would leave less than 8 GiB free", bootstrap)
        self.assertLess(
            bootstrap.index("authority copy would leave less than 8 GiB free"),
            bootstrap.index("PROMOTION_STARTED=true"),
        )
        self.assertIn("unsafe stale bootstrap snapshot", bootstrap)

    @unittest.skipUnless(os.name == "posix", "bootstrap dirfd sealing requires POSIX")
    def test_bootstrap_sealer_copies_closed_tree_and_rejects_links(self):
        root = Path(__file__).resolve().parents[1]
        bootstrap = (
            root / "ops" / "oci" / "bin" / "bootstrap-authorities.sh"
        ).read_text(encoding="utf-8")
        marker = 'python3 - "${IMPORT}" "${SEALED_ROOT}" <<\'PY\'\n'
        start = bootstrap.index(marker) + len(marker)
        program = bootstrap[start : bootstrap.index("\nPY\n\nDB_SOURCE=", start)]

        def make_source(base: Path) -> Path:
            source = base / "import"
            (source / "dist" / "static-api").mkdir(parents=True)
            (source / "chip_strategy.db").write_bytes(b"sqlite")
            (source / "pipeline.env").write_text("TWN_STOCK_PUBLISH=shadow\n", encoding="utf-8")
            (source / "secrets.env").write_text("TOKEN=value\n", encoding="utf-8")
            (source / "dist" / "static-api" / "_manifest.json").write_text(
                "{}", encoding="utf-8"
            )
            return source

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = make_source(base / "valid")
            destination = base / "sealed"
            destination.mkdir()
            result = subprocess.run(
                [sys.executable, "-", str(source), str(destination)],
                input=program,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((destination / "chip_strategy.db").read_bytes(), b"sqlite")
            self.assertEqual(
                (destination / "dist" / "static-api" / "_manifest.json").read_text(
                    encoding="utf-8"
                ),
                "{}",
            )

            source = make_source(base / "symlink")
            outside = base / "outside"
            outside.write_text("outside", encoding="utf-8")
            os.symlink(outside, source / "dist" / "escape")
            destination = base / "sealed-symlink"
            destination.mkdir()
            result = subprocess.run(
                [sys.executable, "-", str(source), str(destination)],
                input=program,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("symbolic link", result.stderr)

            source = make_source(base / "hardlink")
            first = source / "dist" / "first.json"
            second = source / "dist" / "second.json"
            first.write_text("{}", encoding="utf-8")
            os.link(first, second)
            destination = base / "sealed-hardlink"
            destination.mkdir()
            result = subprocess.run(
                [sys.executable, "-", str(source), str(destination)],
                input=program,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("hard-linked", result.stderr)

    def test_oci_bootstrap_can_restore_a_preloaded_portable_bundle(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (
            root / ".github" / "workflows" / "bootstrap-oci-authorities.yml"
        ).read_text(encoding="utf-8")
        restore = (
            root / "scripts" / "ops" / "restore_authority_bundle.py"
        ).read_text(encoding="utf-8")

        self.assertIn("authority_source:", workflow)
        self.assertIn("preloaded-bundle", workflow)
        self.assertIn("/srv/twn-stock/bootstrap-transfer/current", workflow)
        self.assertIn('root:twnstock:750', workflow)
        self.assertIn('root:twnstock:640', workflow)
        self.assertIn('realpath -e "${BUNDLE}"', workflow)
        self.assertIn("restore_authority_bundle.py", workflow)
        self.assertIn("if: inputs.authority_source == 'github-cache'", workflow)
        self.assertIn("if: inputs.authority_source == 'preloaded-bundle'", workflow)
        self.assertIn("site archive may contain only regular files/directories", restore)
        self.assertIn("static-market-db-", restore)
        self.assertIn("static-pages-dist-", restore)


if __name__ == "__main__":
    unittest.main()
