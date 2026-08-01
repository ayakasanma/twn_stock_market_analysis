from __future__ import annotations

import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import ANY, patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip_history
from backend.services.refresh_pipeline import (
    _latest_mainforce_worker_count,
    refresh_mainforce,
    refresh_mainforce_latest,
)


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

    def test_latest_worker_count_respects_configuration_and_caps_at_six(self):
        self.assertEqual(_latest_mainforce_worker_count(4), 4)
        self.assertEqual(_latest_mainforce_worker_count(6), 6)
        self.assertEqual(_latest_mainforce_worker_count(12), 6)
        self.assertEqual(_latest_mainforce_worker_count(0), 1)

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

    def test_missing_historical_table_is_an_explicit_source_gap(self):
        trade_date = date(2026, 7, 6)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES(:date, '2330', 100, 101, 99, 100, 1000)"
                ),
                {"date": trade_date},
            )

        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            side_effect=ValueError("Sinotrade mainforce table is missing"),
        ):
            result = load_sinotrade_daily_chip_history(
                db,
                ["2330"],
                trade_date,
                trade_date,
            )
            stored = db.execute(text("SELECT * FROM daily_chip")).fetchall()

        self.assertEqual(result["loaded_total"], 0)
        self.assertEqual(stored, [])
        self.assertEqual(
            result["items"],
            [
                {
                    "stock_id": "2330",
                    "date": "2026-07-06",
                    "loaded": 0,
                    "skipped": "upstream_history_unavailable",
                    "items": [],
                }
            ],
        )

    def test_full_refresh_history_never_reinserts_current_session(self):
        as_of = date(2026, 7, 13)
        settings = SimpleNamespace(
            data_refresh_mainforce_min_history_days=24,
            data_refresh_mainforce_history_days=60,
            data_refresh_mainforce_backfill_limit=1,
        )
        with Session(self.engine) as db, patch(
            "backend.services.refresh_pipeline.get_settings",
            return_value=settings,
        ), patch(
            "backend.services.refresh_pipeline.refresh_mainforce_latest",
            return_value={"latest": {}, "stock_ids": ["2330"]},
        ), patch(
            "backend.services.refresh_pipeline.latest_kline_date",
            return_value=as_of,
        ), patch(
            "backend.services.refresh_pipeline.mainforce_history_coverage",
            return_value={
                "2330": {"covered_days": 0, "eligible_days": 24, "target_days": 24}
            },
        ), patch(
            "backend.services.refresh_pipeline.load_sinotrade_daily_chip_history",
            return_value={"loaded_total": 0, "items": []},
        ) as history_loader:
            result = refresh_mainforce(db)

        self.assertEqual(result["history_end_date"], "2026-07-12")
        self.assertLess(history_loader.call_args.kwargs["end_date"], as_of)

    def test_verified_latest_reuse_skips_http_but_preserves_history_candidates(self):
        as_of = date(2026, 7, 13)
        settings = SimpleNamespace(
            data_refresh_mainforce_min_volume=0,
            data_refresh_mainforce_limit=0,
            data_refresh_mainforce_min_history_days=24,
            data_refresh_mainforce_history_days=60,
            data_refresh_mainforce_backfill_limit=2,
        )
        reuse = {
            "ok": True,
            "target_date": as_of.isoformat(),
            "snapshot": {
                "target_mainforce_stocks": 3,
                "target_mainforce_rows": 48,
                "target_mainforce_full_density_stocks": 3,
                "target_mainforce_sparse_valid_stocks": 0,
                "target_mainforce_below_required_stocks": 0,
            },
            "mainforce": {
                "thresholds": {"row_floor_policy": "min(8,max(1,floor(kline_volume_lots)))"}
            },
        }
        coverage = {
            "2330": {"covered_days": 2, "eligible_days": 24, "target_days": 24},
            "2454": {"covered_days": 3, "eligible_days": 24, "target_days": 24},
            "2603": {"covered_days": 24, "eligible_days": 24, "target_days": 24},
        }
        history_result = {"loaded_total": 12, "items": [{"stock_id": "2330"}]}
        with Session(self.engine) as db, patch(
            "backend.services.refresh_pipeline.get_settings",
            return_value=settings,
        ), patch(
            "backend.services.refresh_pipeline.select_active_stock_ids",
            return_value=["2330", "2454", "2603"],
        ), patch(
            "backend.services.refresh_pipeline.refresh_mainforce_latest",
        ) as latest_loader, patch(
            "backend.services.refresh_pipeline.mainforce_history_coverage",
            return_value=coverage,
        ), patch(
            "backend.services.refresh_pipeline.load_sinotrade_daily_chip_history",
            return_value=history_result,
        ) as history_loader:
            result = refresh_mainforce(db, verified_latest_snapshot=reuse)

        latest_loader.assert_not_called()
        history_loader.assert_called_once_with(
            ANY,
            ["2330", "2454"],
            start_date=date(2026, 3, 15),
            end_date=date(2026, 7, 12),
            weekdays_only=True,
        )
        self.assertEqual(result["latest"]["status"], "reused_verified_snapshot")
        self.assertEqual(result["latest"]["stocks_requested"], 0)
        self.assertEqual(result["history"], history_result)
        self.assertEqual(result["history_incomplete_before"], 2)
        self.assertEqual(result["history_backfill_stocks"], 2)
        self.assertEqual(result["history_end_date"], "2026-07-12")

    def test_rejected_reuse_evidence_falls_back_to_existing_latest_loader(self):
        as_of = date(2026, 7, 13)
        settings = SimpleNamespace(
            data_refresh_mainforce_min_history_days=24,
            data_refresh_mainforce_history_days=60,
            data_refresh_mainforce_backfill_limit=0,
        )
        with Session(self.engine) as db, patch(
            "backend.services.refresh_pipeline.get_settings",
            return_value=settings,
        ), patch(
            "backend.services.refresh_pipeline.refresh_mainforce_latest",
            return_value={"latest": {"stocks_requested": 1}, "stock_ids": ["2330"]},
        ) as latest_loader, patch(
            "backend.services.refresh_pipeline.latest_kline_date",
            return_value=as_of,
        ), patch(
            "backend.services.refresh_pipeline.mainforce_history_coverage",
            return_value={
                "2330": {"covered_days": 24, "eligible_days": 24, "target_days": 24}
            },
        ):
            result = refresh_mainforce(
                db,
                verified_latest_snapshot={
                    "ok": False,
                    "target_date": as_of.isoformat(),
                    "errors": ["institutional coverage failed"],
                },
            )

        latest_loader.assert_called_once_with(db, progress_cb=None)
        self.assertEqual(result["latest"]["stocks_requested"], 1)
        self.assertEqual(result["history_backfill_stocks"], 0)

    def test_latest_refresh_passes_volume_aware_floor_to_cleanup_and_loader(self):
        as_of = date(2026, 7, 13)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) "
                    "VALUES (:date,'2330',10,10,10,10,1),"
                    "(:date,'2454',10,10,10,10,100)"
                ),
                {"date": as_of},
            )
        settings = SimpleNamespace(
            data_refresh_mainforce_min_volume=0,
            data_refresh_mainforce_limit=0,
            data_refresh_max_workers=4,
        )
        with Session(self.engine) as db, patch(
            "backend.services.refresh_pipeline.get_settings",
            return_value=settings,
        ), patch(
            "backend.services.refresh_pipeline.select_active_stock_ids",
            return_value=["2330", "2454"],
        ), patch(
            "backend.services.refresh_pipeline.purge_low_density_daily_chip_snapshots",
            return_value={"stocks_removed": 0},
        ) as cleanup, patch(
            "backend.services.refresh_pipeline.load_sinotrade_daily_chip",
            return_value={"stocks_requested": 2},
        ) as latest_loader:
            refresh_mainforce_latest(db, as_of=as_of)

        expected = {"2330": 1, "2454": 8}
        self.assertEqual(cleanup.call_args.kwargs["minimum_rows_by_stock"], expected)
        self.assertEqual(
            latest_loader.call_args.kwargs["minimum_rows_by_stock"], expected
        )
        self.assertEqual(
            latest_loader.call_args.kwargs["expected_trade_date"], as_of
        )
        self.assertEqual(latest_loader.call_args.kwargs["max_workers"], 4)


if __name__ == "__main__":
    unittest.main()
