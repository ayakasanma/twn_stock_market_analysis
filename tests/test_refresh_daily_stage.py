import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import ANY, patch

from scripts.refresh_daily_stage import run_stage


class FakeSession:
    def __init__(self):
        self.closed = False
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class RefreshDailyMainforceTests(unittest.TestCase):
    def test_mainforce_uses_one_strict_all_market_refresh_and_defers_history(self):
        target = date(2026, 8, 12)
        session = FakeSession()
        snapshot = {
            "baseline_dates": ["2026-08-11"],
            "target_mainforce_stocks": 1900,
        }
        args = SimpleNamespace(
            stage="mainforce",
            attempts=1,
            retry_seconds=0,
            min_stock_count=1800,
            min_kline_ratio=0.95,
            min_institutional_ratio=0.90,
            min_mainforce_ratio=0.95,
            min_kline_stocks=1800,
            min_institutional_stocks=1600,
            min_mainforce_stocks=1700,
        )

        with patch("scripts.refresh_daily_stage.init_database_schema"), patch(
            "scripts.refresh_daily_stage.SessionLocal", return_value=session
        ), patch(
            "scripts.refresh_daily_stage.resolve_scheduled_target",
            return_value=(target, {"is_trading_day": True}),
        ), patch(
            "scripts.refresh_daily_stage.scheduled_data_snapshot",
            return_value=snapshot,
        ), patch(
            "scripts.refresh_daily_stage.load_stock_list_free",
            return_value={"twse_tpex_total": 1950},
        ), patch(
            "scripts.refresh_daily_stage.load_twse_public_data",
            return_value={"status": "ok"},
        ), patch(
            "scripts.refresh_daily_stage.get_settings",
            return_value=SimpleNamespace(data_refresh_max_workers=4),
        ), patch(
            "scripts.refresh_daily_stage.validate_market_close_snapshot",
            return_value={"ok": True, "errors": []},
        ), patch(
            "scripts.refresh_daily_stage.refresh_mainforce_latest",
            return_value={
                "stock_ids": ["2330", "8358"],
                "latest": {"target_date": target.isoformat()},
            },
        ) as refresh, patch(
            "scripts.refresh_daily_stage.validate_mainforce_snapshot",
            return_value={"ok": True, "errors": []},
        ) as validate:
            code, report = run_stage(args)

        self.assertEqual(code, 0)
        refresh.assert_called_once_with(session, progress_cb=ANY, as_of=target)
        validate.assert_called_once()
        attempt = report["attempts"][0]
        self.assertNotIn("stock_ids", attempt["mainforce"])
        self.assertEqual(
            attempt["previous_session_catch_up"],
            {
                "status": "deferred_to_mainforce_backfill",
                "reason": "mainforce_absolute_window",
                "target_date": "2026-08-11",
            },
        )
        self.assertTrue(session.closed)
        self.assertEqual(session.rollbacks, 0)


if __name__ == "__main__":
    unittest.main()
