from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.sinotrade_chip_loader import (
    SNAPSHOT_ROW_FLOOR_POLICY,
    _fetch_sinotrade_mainforce_for_expected_date,
    _parse_mainforce_html,
    load_sinotrade_daily_chip,
    minimum_snapshot_rows_for_volume,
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
        self.assertEqual(result["full_density_stocks"], 1)
        self.assertEqual(result["sparse_valid_stocks"], 0)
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

    def test_transient_http_timeout_retries_only_that_stock_and_recovers(self):
        attempts_by_stock: dict[str, int] = {}
        calls: list[str] = []

        def fetch(stock_id: str):
            calls.append(stock_id)
            attempts_by_stock[stock_id] = attempts_by_stock.get(stock_id, 0) + 1
            if stock_id == "2330" and attempts_by_stock[stock_id] == 1:
                raise requests.Timeout("temporary upstream timeout")
            return self.trade_date, self._valid_rows()

        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=fetch,
        ), patch("backend.services.sinotrade_chip_loader.time.sleep") as sleep:
            result = load_sinotrade_daily_chip(
                db,
                ["2330", "2454"],
                max_workers=1,
                network_attempts=2,
            )

        # With one worker this proves the untouched 2454 first pass completes
        # before the transport-only retry batch starts for 2330.
        self.assertEqual(calls, ["2330", "2454", "2330"])
        sleep.assert_called_once_with(1.0)
        self.assertEqual(result["stocks_loaded"], 2)
        self.assertEqual(result["failed_count"], 0)
        self.assertEqual(result["maximum_network_attempts_per_stock"], 2)
        self.assertEqual(result["stocks_retried"], 1)
        self.assertEqual(result["retry_recovered_stocks"], 1)
        self.assertEqual(result["retry_failed_stocks"], 0)

    def test_repeated_timeout_still_preserves_existing_snapshot(self):
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=requests.Timeout("persistent upstream timeout"),
        ) as fetch, patch("backend.services.sinotrade_chip_loader.time.sleep"):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                max_workers=1,
                network_attempts=99,
            )
            stored = self._snapshot(db)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(
            [tuple(row) for row in stored],
            [("OLD", 50, 10), ("STALE", 20, 5)],
        )
        self.assertEqual(result["stocks_loaded"], 0)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(result["stocks_retried"], 1)
        self.assertEqual(result["retry_recovered_stocks"], 0)
        self.assertEqual(result["retry_failed_stocks"], 1)
        self.assertEqual(result["maximum_network_attempts_per_stock"], 2)

    def test_parser_and_low_density_failures_are_not_transport_retried(self):
        cases = (
            (ValueError("malformed mainforce HTML"), "error"),
            ((self.trade_date, self._valid_rows(count=1)), "skipped"),
        )
        for response, expected_kind in cases:
            kwargs = (
                {"side_effect": response}
                if isinstance(response, Exception)
                else {"return_value": response}
            )
            with self.subTest(expected_kind=expected_kind), Session(self.engine) as db, patch(
                "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
                **kwargs,
            ) as fetch, patch("backend.services.sinotrade_chip_loader.time.sleep") as sleep:
                result = load_sinotrade_daily_chip(
                    db,
                    ["2330"],
                    max_workers=1,
                    network_attempts=3,
                )

            self.assertEqual(fetch.call_count, 1)
            sleep.assert_not_called()
            self.assertEqual(result["stocks_retried"], 0)
            self.assertEqual(
                result["failed_count" if expected_kind == "error" else "skipped_count"],
                1,
            )

    def test_retry_success_still_rejects_wrong_source_date(self):
        stale_date = date(2026, 7, 10)
        responses = [
            requests.Timeout("temporary timeout"),
            (stale_date, self._valid_rows()),
        ]
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=responses,
        ) as fetch, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            return_value=(stale_date, self._valid_rows()),
        ), patch("backend.services.sinotrade_chip_loader.time.sleep"):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                expected_trade_date=self.trade_date,
                max_workers=1,
                network_attempts=2,
            )
            stored = self._snapshot(db)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["stocks_loaded"], 0)
        self.assertEqual(result["stocks_empty_or_untrusted"], 1)
        self.assertEqual(result["stocks_retried"], 1)
        self.assertEqual(result["retry_recovered_stocks"], 0)
        self.assertEqual(result["retry_failed_stocks"], 1)
        self.assertEqual(
            result["stocks_retried"],
            result["retry_recovered_stocks"] + result["retry_failed_stocks"],
        )
        self.assertEqual(result["skipped"][0]["skipped"], "untrusted_snapshot_wrong_date")
        self.assertEqual(
            [tuple(row) for row in stored],
            [("OLD", 50, 10), ("STALE", 20, 5)],
        )

    def test_volume_aware_floor_accepts_feasible_thin_snapshot(self):
        for value in (None, float("nan"), float("inf"), float("-inf"), -1, 0):
            with self.subTest(value=value):
                self.assertEqual(minimum_snapshot_rows_for_volume(value), 8)
        self.assertEqual(minimum_snapshot_rows_for_volume(0.5), 1)
        self.assertEqual(minimum_snapshot_rows_for_volume(1), 1)
        self.assertEqual(minimum_snapshot_rows_for_volume(7.9), 7)
        self.assertEqual(minimum_snapshot_rows_for_volume(8), 8)
        self.assertEqual(minimum_snapshot_rows_for_volume(100), 8)

        fetched = self._valid_rows(count=2)
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(self.trade_date, fetched),
        ):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                max_workers=1,
                minimum_rows_by_stock={"2330": 2},
            )

        self.assertEqual(result["stocks_loaded"], 1)
        self.assertEqual(result["loaded_total"], 2)
        self.assertEqual(result["min_loaded_rows"], 2)
        self.assertEqual(result["stocks_with_adaptive_floor"], 1)
        self.assertEqual(result["stocks_below_required_rows"], 0)
        self.assertEqual(result["row_floor_policy"], SNAPSHOT_ROW_FLOOR_POLICY)
        self.assertEqual(result["row_floor_counts"], {"2": 1})
        self.assertEqual(result["full_density_stocks"], 0)
        self.assertEqual(result["sparse_valid_stocks"], 1)

    def test_expected_date_rejects_stale_source_without_replacing_snapshot(self):
        stale_date = date(2026, 7, 10)
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(stale_date, self._valid_rows()),
        ), patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            return_value=(stale_date, self._valid_rows()),
        ):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                trade_date_override=self.trade_date,
                expected_trade_date=self.trade_date,
                max_workers=1,
            )
            stored = self._snapshot(db)

        self.assertEqual(
            [tuple(row) for row in stored],
            [("OLD", 50, 10), ("STALE", 20, 5)],
        )
        self.assertEqual(result["stocks_loaded"], 0)
        self.assertEqual(result["source_date_counts"], {})
        self.assertEqual(result["stocks_empty_or_untrusted"], 1)
        self.assertEqual(result["skipped"][0]["skipped"], "untrusted_snapshot_wrong_date")
        self.assertEqual(result["skipped"][0]["source_trade_date"], "2026-07-10")
        self.assertEqual(result["skipped"][0]["expected_trade_date"], "2026-07-13")

    def test_expected_date_falls_back_to_dated_page_when_latest_is_stale(self):
        stale_date = date(2026, 7, 10)
        rows = self._valid_rows()
        with patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(stale_date, rows),
        ) as latest, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            return_value=(self.trade_date, rows),
        ) as dated:
            trade_date, fetched, route = _fetch_sinotrade_mainforce_for_expected_date(
                "2330",
                self.trade_date,
            )

        self.assertEqual(trade_date, self.trade_date)
        self.assertEqual(fetched, rows)
        self.assertEqual(route, "exact_date_fallback")
        latest.assert_called_once_with("2330")
        dated.assert_called_once_with("2330", self.trade_date)

    def test_loader_reports_dated_fallback_coverage(self):
        rows = self._valid_rows()
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(date(2026, 7, 10), rows),
        ), patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce_by_date",
            return_value=(self.trade_date, rows),
        ):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                expected_trade_date=self.trade_date,
                max_workers=1,
            )

        self.assertEqual(result["stocks_loaded"], 1)
        self.assertEqual(result["source_route_counts"], {"exact_date_fallback": 1})
        self.assertEqual(result["items"][0]["source_route"], "exact_date_fallback")

    def test_manual_latest_endpoints_do_not_use_override_without_date_validation(self):
        from backend import main as api_main

        endpoints = (
            lambda db: api_main.api_load_sinotrade_mainforce(
                stock_ids="2330",
                trade_date=self.trade_date,
                db=db,
            ),
            lambda db: api_main.api_load_sinotrade_mainforce_latest(
                stock_ids="2330",
                use_page_pool=False,
                min_volume=0,
                limit=1,
                trade_date=self.trade_date,
                db=db,
            ),
        )
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint), patch(
                "backend.main.load_sinotrade_daily_chip",
                return_value={"stocks_loaded": 0},
            ) as loader:
                db = object()
                endpoint(db)
                self.assertIs(loader.call_args.args[0], db)
                self.assertEqual(loader.call_args.args[1], ["2330"])
                self.assertEqual(
                    loader.call_args.kwargs["trade_date_override"], self.trade_date
                )
                self.assertEqual(
                    loader.call_args.kwargs["expected_trade_date"], self.trade_date
                )

    def test_parser_rejects_missing_or_truncated_ranking_structure(self):
        with self.assertRaisesRegex(ValueError, "table is missing"):
            _parse_mainforce_html("<html><body>maintenance</body></html>")
        malformed = (
            "最後更新日：2026/07/13"
            "<table id='oMainTable'><tr><td class='t4t1'>only one</td></tr></table>"
        )
        with self.assertRaisesRegex(ValueError, "fewer than 10 columns"):
            _parse_mainforce_html(malformed)
        unknown_four_cell = (
            "最後更新日：2026/07/13<table id='oMainTable'><tr>"
            "<td class='t4t1'>unexpected</td><td>1</td><td>shape</td><td>2</td>"
            "</tr></table>"
        )
        with self.assertRaisesRegex(ValueError, "fewer than 10 columns"):
            _parse_mainforce_html(unknown_four_cell)

        live_shape = (
            "最後更新日：2026/07/13<table id='oMainTable'>"
            "<tr><td class='t4t1'>買方</td><td>2</td><td>0</td><td>2</td><td>50%</td>"
            "<td>賣方</td><td>0</td><td>1</td><td>1</td><td>25%</td></tr>"
            "<tr><td class='t4t1'>合計買超張數</td><td>2</td>"
            "<td>合計賣超張數</td><td>1</td></tr></table>"
        )
        parsed_date, parsed_rows = _parse_mainforce_html(live_shape)
        self.assertEqual(parsed_date, self.trade_date)
        self.assertEqual(len(parsed_rows), 2)

    def test_adaptive_floor_with_eight_rows_is_reported_as_full_density(self):
        with Session(self.engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(self.trade_date, self._valid_rows()),
        ):
            result = load_sinotrade_daily_chip(
                db,
                ["2330"],
                max_workers=1,
                minimum_rows_by_stock={"2330": 1},
            )

        self.assertEqual(result["stocks_with_adaptive_floor"], 1)
        self.assertEqual(result["full_density_stocks"], 1)
        self.assertEqual(result["sparse_valid_stocks"], 0)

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

    def test_cleanup_preserves_snapshot_that_meets_volume_aware_floor(self):
        with Session(self.engine) as db:
            for index in range(2):
                db.execute(
                    text(
                        "INSERT INTO daily_chip("
                        "date,stock_id,securities_trader_id,securities_trader,price,buy,sell"
                        ") VALUES (:date,'2604',:branch,:name,NULL,10,1)"
                    ),
                    {
                        "date": self.trade_date,
                        "branch": f"THIN{index:02d}",
                        "name": f"低量有效分點 {index}",
                    },
                )
            result = purge_low_density_daily_chip_snapshots(
                db,
                self.trade_date,
                minimum_rows_by_stock={"2604": 2},
            )
            thin_count = db.execute(
                text(
                    "SELECT COUNT(*) FROM daily_chip "
                    "WHERE stock_id='2604' AND date='2026-07-13'"
                )
            ).scalar()

        self.assertEqual(result["stocks_removed"], 2)
        self.assertEqual(result["rows_removed"], 3)
        self.assertEqual(thin_count, 2)


if __name__ == "__main__":
    unittest.main()
