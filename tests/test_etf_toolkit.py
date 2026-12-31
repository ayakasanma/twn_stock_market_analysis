from __future__ import annotations

import json
import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.db_migrations import ensure_etf_tables
from backend.services.etf_holdings_loader import ETF_MASTER_MIN_ROWS, load_etf_list
from backend.services.etf_toolkit import (
    HISTORY_CUTOFF_BUFFER_DAYS,
    _float_or_none,
    _performance_payload,
    etf_price_freshness_report,
    etf_toolkit_payload,
    load_etf_dividend_calendar,
    parse_twse_etf_dividend_html,
    refresh_etf_price_history,
)
from backend.services.refresh_pipeline import refresh_etf_holdings
from scripts.export_static_api import export_etf_static_assets, require_current_etf_toolkit_run


DIVIDEND_HTML = """
<html><body><table id="myTable"><tbody>
  <tr>
    <td>00999A</td><td>主動測試</td><td>115年07月21日</td>
    <td>115年07月27日</td><td>115年08月10日</td><td>1.35</td>
    <td><a>詳細資料</a></td><td>115</td>
  </tr>
  <tr>
    <td>2330</td><td>台積電</td><td>115年07月15日</td>
    <td>115年07月20日</td><td>115年08月01日</td><td>5</td>
    <td><a>詳細資料</a></td><td>115</td>
  </tr>
</tbody></table></body></html>
"""


class EtfToolkitTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            ensure_etf_tables(conn)
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical(
                      date TEXT NOT NULL, stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume REAL,
                      kd_k REAL, kd_d REAL, boll_upper REAL, boll_mid REAL,
                      boll_lower REAL, ma20 REAL, ma20_slope_pct REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
        self.db = Session(self.engine)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _seed_two_etfs(self, *, days: int = 385, start: date = date(2025, 7, 1)) -> date:
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00999A','主動測試','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1000000),
                  ('0056','被動測試','測試','國內成分證券指數股票型基金',0,1,'2007-01-01',2000000)
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_holdings(date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES
                  ('2026-07-18','00999A','2330','台積電',60,1000),
                  ('2026-07-18','00999A','2317','鴻海',40,1000),
                  ('2026-07-17','0056','2330','台積電',25,1000),
                  ('2026-07-17','0056','2881','富邦金',25,1000)
                """
            )
        )
        rows = []
        for index in range(days):
            day = start + timedelta(days=index)
            rows.extend(
                [
                    {
                        "date": day.isoformat(),
                        "stock_id": "00999A",
                        "open": 20 + index * 0.02,
                        "high": 21 + index * 0.02,
                        "low": 19 + index * 0.02,
                        "close": 20 + index * 0.02,
                        "volume": 1000,
                    },
                    {
                        "date": day.isoformat(),
                        "stock_id": "0056",
                        "open": 30 + index * 0.01,
                        "high": 31 + index * 0.01,
                        "low": 29 + index * 0.01,
                        "close": 30 + index * 0.01,
                        "volume": 2000,
                    },
                ]
            )
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,:stock_id,:open,:high,:low,:close,:volume)
                """
            ),
            rows,
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES
                  ('2026-04-20','00999A','主動測試','2026-04-25','2026-05-10',0.5,2026,'https://twse.test','2026-07-19'),
                  ('2026-01-20','00999A','主動測試','2026-01-25','2026-02-10',0.4,2026,'https://twse.test','2026-07-19')
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_sync_state(
                  source_key,coverage_start,coverage_end,row_count,source_row_count,
                  tracked_etf_count,covered_etf_count,tracked_etf_ids_json,source_url,updated_at
                ) VALUES(
                  'twse_etfortune_dividend','2021-01-01','2027-12-31',2,2,2,2,
                  '["0056", "00999A"]','https://twse.test','2026-07-19'
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_coverage(
                  etf_id,coverage_start,coverage_end,event_count,source_url,updated_at
                ) VALUES
                  ('00999A','2021-01-01','2027-12-31',2,'https://twse.test','2026-07-19'),
                  ('0056','2021-01-01','2027-12-31',0,'https://twse.test','2026-07-19')
                """
            )
        )
        self.db.commit()
        return start + timedelta(days=days - 1)

    def test_toolkit_builds_performance_similarity_calendar_and_calculator(self):
        last_date = self._seed_two_etfs()
        payload = etf_toolkit_payload(self.db, as_of=last_date)

        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["availability"]["performance"], "ready")
        by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        self.assertEqual(by_id["00999A"]["basis"], "cash_distribution_total_return")
        self.assertEqual(by_id["00999A"]["freshness"]["status"], "current")
        self.assertIsNotNone(by_id["00999A"]["returns"]["1y"]["total_return_pct"])
        self.assertIsNotNone(by_id["00999A"]["price_annualized_volatility_pct"])
        self.assertIsNotNone(by_id["00999A"]["total_return_annualized_volatility_pct"])
        self.assertIsNotNone(by_id["00999A"]["price_max_drawdown_pct"])
        self.assertIsNotNone(by_id["00999A"]["total_return_max_drawdown_pct"])
        self.assertLess(len(by_id["00999A"]["weekly_series"]), 70)
        self.assertEqual(len(by_id["00999A"]["weekly_series"][0]), 3)

        self.assertEqual(payload["similarity"]["pair_count"], 1)
        pair = payload["similarity"]["pairs"][0]
        self.assertEqual(pair["weighted_overlap_pct"], 50.0)
        self.assertEqual(pair["holding_jaccard_pct"], 33.33)
        self.assertEqual(pair["common_holding_count"], 1)
        common = pair["top_common_holdings"][0]
        self.assertEqual(common["left_weight_pct"], 60.0)
        self.assertEqual(common["right_weight_pct"], 50.0)
        self.assertEqual(common["left_normalized_weight_pct"], 60.0)
        self.assertEqual(common["raw_left_weight_pct"], 60.0)
        self.assertEqual(common["raw_right_weight_pct"], 25.0)

        calculator = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}
        self.assertEqual(calculator["00999A"]["distribution_events_365d"], 2)
        self.assertEqual(calculator["00999A"]["distribution_frequency"], "semiannual")
        self.assertIsNotNone(calculator["00999A"]["trailing_cash_distribution_yield_pct"])
        self.assertFalse(calculator["00999A"]["auto_fill_return"])
        self.assertIsNone(calculator["00999A"]["suggested_annual_return_pct"])
        self.assertEqual(calculator["00999A"]["default_annual_return_pct"], 6.0)
        self.assertIsNotNone(calculator["00999A"]["reference_annual_return_pct"])
        self.assertEqual(calculator["00999A"]["dividend_data_status"], "ready")
        self.assertTrue(calculator["00999A"]["inputs_editable"])

    def test_retirement_auto_fill_requires_three_years(self):
        last_date = self._seed_two_etfs(days=1200, start=date(2023, 4, 1))
        payload = etf_toolkit_payload(self.db, as_of=last_date)
        calculator = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}
        self.assertTrue(calculator["00999A"]["auto_fill_return"])
        self.assertGreaterEqual(calculator["00999A"]["history_days"], 1095)
        self.assertIsNotNone(calculator["00999A"]["suggested_annual_return_pct"])

    def test_ytd_uses_previous_year_last_close_and_requires_it(self):
        covered = _performance_payload(
            [
                ("2025-12-31", 100.0),
                ("2026-01-02", 110.0),
                ("2026-01-09", 112.0),
                ("2026-01-16", 114.0),
                ("2026-01-23", 116.0),
                ("2026-01-30", 118.0),
                ("2026-02-02", 120.0),
            ],
            {},
            dividend_coverage_start="2025-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertEqual(covered["returns"]["ytd"]["price_pct"], 20.0)
        no_prior = _performance_payload(
            [
                ("2026-01-02", 110.0),
                ("2026-01-09", 112.0),
                ("2026-01-16", 114.0),
                ("2026-01-23", 116.0),
                ("2026-01-30", 118.0),
                ("2026-02-02", 120.0),
            ],
            {},
            dividend_coverage_start="2026-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertIsNone(no_prior["returns"]["ytd"]["price_pct"])
        self.assertIsNone(no_prior["returns"]["ytd"]["total_return_pct"])

    def test_new_etf_without_per_etf_dividend_authority_is_not_marked_covered(self):
        last_date = self._seed_two_etfs()
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '00998A','新主動 ETF','測試','國內成分證券指數股票型基金（主動式）',1,1,
                  '2026-01-01',100000
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,'00998A',10,11,9,10.5,100)
                """
            ),
            {"date": last_date.isoformat()},
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        self.assertEqual(by_id["00998A"]["basis"], "unadjusted_price_return")
        self.assertEqual(by_id["00998A"]["dividend_coverage"]["status"], "missing")
        self.assertFalse(by_id["00998A"]["cash_distribution_adjusted"])
        self.assertEqual(payload["dividend_calendar"]["status"], "partial")
        coverage = {
            item["etf_id"]: item for item in payload["dividend_calendar"]["coverage_by_etf"]
        }
        self.assertEqual(coverage["00998A"]["label"], "資料待補")

    def test_empty_cache_returns_explicit_unavailable_contract(self):
        payload = etf_toolkit_payload(self.db, as_of=date(2026, 7, 19))
        self.assertEqual(payload["availability"]["performance"], "unavailable")
        self.assertEqual(payload["performance"]["items"], [])
        self.assertEqual(payload["similarity"]["pairs"], [])

    def test_parse_and_load_official_dividend_rows_filters_to_tracked_etfs(self):
        parsed = parse_twse_etf_dividend_html(DIVIDEND_HTML)
        self.assertEqual(parsed[0]["ex_date"], "2026-07-21")
        self.assertEqual(parsed[0]["payment_date"], "2026-08-10")
        self.assertEqual(parsed[0]["cash_distribution"], 1.35)
        self.assertEqual(parsed[0]["announced_year"], 2026)

        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1)
                """
            )
        )
        self.db.commit()
        response = Mock()
        response.text = DIVIDEND_HTML
        response.raise_for_status.return_value = None
        with patch("backend.services.etf_toolkit.requests.get", return_value=response):
            report = load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
            )
        self.assertEqual(report["source_rows"], 2)
        self.assertEqual(report["rows_loaded"], 1)
        self.assertEqual(report["covered_etfs"], 1)
        rows = self.db.execute(text("SELECT etf_id,payment_date FROM etf_dividend_calendar")).fetchall()
        self.assertEqual(rows, [("00999A", "2026-08-10")])
        coverage = self.db.execute(
            text("SELECT etf_id,event_count FROM etf_dividend_coverage")
        ).fetchall()
        self.assertEqual(coverage, [("00999A", 1)])
        state = self.db.execute(
            text(
                """
                SELECT tracked_etf_count,covered_etf_count,tracked_etf_ids_json
                FROM etf_dividend_sync_state
                """
            )
        ).fetchone()
        self.assertEqual(state, (1, 1, '["00999A"]'))

        empty_response = Mock()
        empty_response.text = "<html><body>layout changed</body></html>"
        empty_response.raise_for_status.return_value = None
        with patch("backend.services.etf_toolkit.requests.get", return_value=empty_response), self.assertRaises(
            ValueError
        ):
            load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
                max_fetch_attempts=1,
            )
        preserved = self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar_one()
        self.assertEqual(preserved, 1)

        self.db.execute(
            text(
                """
                UPDATE etf_dividend_sync_state
                SET source_row_count=200
                WHERE source_key='twse_etfortune_dividend'
                """
            )
        )
        self.db.commit()
        with patch("backend.services.etf_toolkit.requests.get", return_value=response), self.assertRaisesRegex(
            ValueError, "source is incomplete"
        ):
            load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
            )
        preserved = self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar_one()
        self.assertEqual(preserved, 1)

    def test_dividend_fetch_retries_transient_http_failure_before_writing_authority(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1)
                """
            )
        )
        self.db.commit()
        transient = Mock()
        transient.raise_for_status.side_effect = requests.HTTPError("502 Server Error")
        recovered = Mock()
        recovered.text = DIVIDEND_HTML
        recovered.raise_for_status.return_value = None

        with patch(
            "backend.services.etf_toolkit.requests.get",
            side_effect=[transient, recovered],
        ) as get_mock, patch("backend.services.etf_toolkit.time.sleep") as sleep_mock:
            report = load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
                retry_backoff_seconds=0.25,
            )

        self.assertEqual(get_mock.call_count, 2)
        self.assertEqual(get_mock.call_args_list[0].args[0], "https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList")
        self.assertEqual(get_mock.call_args_list[1].args[0], "https://www.twse.com.tw/zh/ETFortune-institute/dividendList")
        sleep_mock.assert_called_once_with(0.25)
        self.assertEqual(report["fetch"]["attempts_completed"], 2)
        self.assertEqual(report["fetch"]["retry_count"], 1)
        self.assertEqual(report["fetch"]["source_url"], get_mock.call_args_list[1].args[0])
        self.assertEqual(report["source_url"], get_mock.call_args_list[1].args[0])
        self.assertEqual(
            self.db.execute(text("SELECT DISTINCT source_url FROM etf_dividend_coverage")).scalar_one(),
            report["source_url"],
        )
        payload = etf_toolkit_payload(self.db, as_of=date(2026, 7, 19))
        self.assertEqual(payload["dividend_calendar"]["source_url"], report["source_url"])
        self.assertEqual(
            next(source["url"] for source in payload["sources"] if source["name"] == "TWSE ETF e添富"),
            report["source_url"],
        )
        self.assertEqual(report["fetch"]["retry_errors"][0]["error_type"], "HTTPError")
        self.assertIn("502", report["fetch"]["retry_errors"][0]["error"])
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_coverage")).scalar_one(),
            1,
        )

    def test_dividend_fetch_exhaustion_remains_fail_closed_and_preserves_cache(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1)
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,cash_distribution,source_url,updated_at
                ) VALUES('2025-01-10','00999A','主動測試',0.2,'https://twse.test','2025-01-01')
                """
            )
        )
        self.db.commit()
        unavailable = Mock()
        unavailable.raise_for_status.side_effect = requests.HTTPError("502 Server Error")

        with patch(
            "backend.services.etf_toolkit.requests.get",
            return_value=unavailable,
        ) as get_mock, self.assertRaisesRegex(RuntimeError, "after 2 attempts"):
            load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
                max_fetch_attempts=2,
                retry_backoff_seconds=0,
            )

        self.assertEqual(get_mock.call_count, 2)
        self.assertNotEqual(get_mock.call_args_list[0].args[0], get_mock.call_args_list[1].args[0])
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar_one(),
            1,
        )
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_coverage")).scalar_one(),
            0,
        )

    def test_first_dividend_sync_rejects_partial_source_before_writing_authority(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1)
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,cash_distribution,source_url,updated_at
                ) VALUES('2025-01-10','00999A','主動測試',0.2,'https://twse.test','2025-01-01')
                """
            )
        )
        self.db.commit()
        response = Mock()
        response.text = DIVIDEND_HTML
        response.raise_for_status.return_value = None

        with patch("backend.services.etf_toolkit.requests.get", return_value=response), self.assertRaisesRegex(
            ValueError, "source is incomplete"
        ):
            load_etf_dividend_calendar(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 19),
            )

        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar_one(),
            1,
        )
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_dividend_coverage")).scalar_one(),
            0,
        )

    def test_dividend_duplicate_prefers_ex_year_cash_row_and_rejects_cash_conflict(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00927','群益半導體收益','國內成分證券指數股票型基金',0,1,'2022-01-01',1)
                """
            )
        )
        self.db.commit()
        complete = {
            "etf_id": "00927",
            "etf_name": "群益半導體收益",
            "ex_date": "2025-01-22",
            "record_date": "2025-01-28",
            "payment_date": "2025-02-21",
            "cash_distribution": 0.37,
            "announced_year": 2025,
        }
        incomplete = {
            **complete,
            "record_date": "2025-02-08",
            "cash_distribution": None,
            "announced_year": 2024,
        }
        response = Mock()
        response.text = "official fixture"
        response.raise_for_status.return_value = None
        with patch("backend.services.etf_toolkit.requests.get", return_value=response), patch(
            "backend.services.etf_toolkit.parse_twse_etf_dividend_html",
            return_value=[incomplete, complete],
        ):
            report = load_etf_dividend_calendar(
                self.db,
                etf_ids=["00927"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
            )
        self.assertEqual(report["rows_loaded"], 1)
        stored = self.db.execute(
            text(
                """
                SELECT record_date,cash_distribution,announced_year
                FROM etf_dividend_calendar WHERE etf_id='00927'
                """
            )
        ).fetchone()
        self.assertEqual(stored, ("2025-01-28", 0.37, 2025))

        conflicting = {**complete, "cash_distribution": 0.38}
        with patch("backend.services.etf_toolkit.requests.get", return_value=response), patch(
            "backend.services.etf_toolkit.parse_twse_etf_dividend_html",
            return_value=[complete, conflicting],
        ), self.assertRaisesRegex(ValueError, "conflicting duplicate"):
            load_etf_dividend_calendar(
                self.db,
                etf_ids=["00927"],
                as_of=date(2026, 7, 19),
                min_source_rows=1,
                min_source_etfs=1,
            )
        preserved = self.db.execute(
            text("SELECT cash_distribution FROM etf_dividend_calendar WHERE etf_id='00927'")
        ).scalar_one()
        self.assertEqual(preserved, 0.37)

    def test_etf_master_stages_complete_source_and_preserves_cache_on_partial_retry(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(etf_id,name,fund_type,is_active,is_domestic,updated_at)
                VALUES('STALE','stale','stock',0,1,'2025-01-01')
                """
            )
        )
        self.db.commit()
        complete = [
            {
                "基金代號": f"T{index:04d}",
                "基金簡稱": f"ETF {index}",
                "基金中文名稱": f"ETF {index}",
                "基金類型": "國內成分證券交易所交易基金(股票)",
                "是否包含國外成分股": "否",
                "上市日期": "1140101",
                "發行單位數/轉換數": str(1_000_000 + index),
            }
            for index in range(ETF_MASTER_MIN_ROWS)
        ]
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = complete
        with patch("backend.services.etf_holdings_loader.requests.get", return_value=response):
            report = load_etf_list(self.db)
        self.assertEqual(report["etf_count"], ETF_MASTER_MIN_ROWS)
        self.assertEqual(report["stale_rows_pruned"], 1)
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_basic")).scalar_one(),
            ETF_MASTER_MIN_ROWS,
        )

        response.json.return_value = complete[:1]
        with patch("backend.services.etf_holdings_loader.requests.get", return_value=response), self.assertRaisesRegex(
            ValueError, "ETF master is incomplete"
        ):
            load_etf_list(self.db)
        self.assertEqual(
            self.db.execute(text("SELECT COUNT(*) FROM etf_basic")).scalar_one(),
            ETF_MASTER_MIN_ROWS,
        )

    def test_active_etf_price_refresh_accepts_suffix_identifier(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1)
                """
            )
        )
        self.db.commit()
        rows = [
            {
                "date": date(2026, 7, 17),
                "stock_id": "00999A",
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10.5,
                "volume": 100,
            }
        ]
        with patch("backend.services.public_data_loader._fetch_twse_stock_day", return_value=rows), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=1
        ):
            report = refresh_etf_price_history(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 17),
                max_workers=1,
            )
        self.assertEqual(report["status"], "success")
        self.assertTrue(report["coverage_ok"])
        self.assertEqual(report["etf_loaded"], 1)
        self.assertEqual(report["rows_upserted"], 1)
        stored = self.db.execute(
            text("SELECT stock_id,close,volume FROM kline_technical WHERE stock_id='00999A'")
        ).fetchone()
        self.assertEqual(stored, ("00999A", 10.5, 100.0))

        freshness = etf_price_freshness_report(
            self.db,
            etf_ids=["00999A"],
            target_date=date(2026, 7, 20),
        )
        self.assertFalse(freshness["ok"])
        self.assertEqual(freshness["items"][0]["status"], "stale")
        with patch("backend.services.public_data_loader._fetch_twse_stock_day", return_value=rows), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=1
        ):
            stale_report = refresh_etf_price_history(
                self.db,
                etf_ids=["00999A"],
                as_of=date(2026, 7, 20),
                max_workers=1,
                retry_backoff_seconds=0,
            )
        self.assertEqual(stale_report["status"], "failed")
        self.assertFalse(stale_report["coverage_ok"])

    def test_price_refresh_fetches_target_first_and_recovers_transient_failure(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1),
                  ('0056','被動測試','國內成分證券指數股票型基金',0,1,'2007-01-01',1)
                """
            )
        )
        self.db.commit()
        target = date(2026, 7, 17)
        calls = []
        target_attempts = {"00999A": 0, "0056": 0}

        def fetch(etf_id, start, end):
            calls.append((etf_id, start, end))
            if start == target and end == target:
                target_attempts[etf_id] += 1
                if etf_id == "00999A" and target_attempts[etf_id] == 1:
                    raise RuntimeError("transient TWSE response")
                row_date = target
            else:
                row_date = target - timedelta(days=1)
            return [
                {
                    "date": row_date,
                    "stock_id": etf_id,
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10.5,
                    "volume": 100,
                }
            ]

        with patch("backend.services.public_data_loader._fetch_twse_stock_day", side_effect=fetch), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=2
        ):
            report = refresh_etf_price_history(
                self.db,
                etf_ids=["00999A", "0056"],
                as_of=target,
                max_workers=1,
                retry_backoff_seconds=0,
            )

        first_history_call = next(index for index, (_, start, end) in enumerate(calls) if start != end)
        self.assertTrue(all(start == target and end == target for _, start, end in calls[:first_history_call]))
        self.assertEqual(report["status"], "success")
        self.assertTrue(report["coverage_ok"])
        self.assertTrue(report["target_fetch"]["coverage_ok"])
        self.assertEqual(report["target_fetch"]["current_etfs"], 2)
        self.assertEqual(report["target_fetch"]["required_current_etfs"], 2)
        self.assertEqual(report["target_fetch"]["loaded"], 2)
        self.assertEqual(report["target_fetch"]["retried_etfs"], 1)
        self.assertEqual(report["target_fetch"]["retry_recovered_etfs"], 1)
        self.assertEqual(report["target_fetch"]["failed_etfs"], 0)
        self.assertEqual(report["history_backfill"]["status"], "success")
        self.assertEqual(report["history_backfill"]["loaded"], 2)
        self.assertEqual(report["rows_upserted"], 4)

    def test_price_refresh_history_failures_do_not_erase_valid_target_candles(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1),
                  ('0056','被動測試','國內成分證券指數股票型基金',0,1,'2007-01-01',1)
                """
            )
        )
        self.db.commit()
        target = date(2026, 7, 17)

        def fetch(etf_id, start, end):
            if start == target and end == target:
                return [
                    {
                        "date": target,
                        "stock_id": etf_id,
                        "open": 10,
                        "high": 11,
                        "low": 9,
                        "close": 10.5,
                        "volume": 100,
                    }
                ]
            raise RuntimeError("transient history response was empty")

        with patch("backend.services.public_data_loader._fetch_twse_stock_day", side_effect=fetch), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=2
        ):
            report = refresh_etf_price_history(
                self.db,
                etf_ids=["00999A", "0056"],
                as_of=target,
                max_workers=1,
                retry_backoff_seconds=0,
            )

        self.assertEqual(report["status"], "success")
        self.assertTrue(report["coverage_ok"])
        self.assertEqual(report["target_fetch"]["rows_upserted"], 2)
        self.assertEqual(report["history_backfill"]["status"], "partial")
        self.assertEqual(report["history_backfill"]["loaded"], 0)
        self.assertEqual(len(report["history_backfill"]["failed"]), 2)
        self.assertEqual(
            self.db.execute(
                text("SELECT COUNT(*) FROM kline_technical WHERE date=:target"),
                {"target": target.isoformat()},
            ).scalar_one(),
            2,
        )

    def test_price_refresh_keeps_gate_and_skips_history_when_target_retry_exhausted(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00999A','主動測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',1),
                  ('0056','被動測試','國內成分證券指數股票型基金',0,1,'2007-01-01',1)
                """
            )
        )
        self.db.commit()
        target = date(2026, 7, 17)
        calls = []

        def fetch(etf_id, start, end):
            calls.append((etf_id, start, end))
            if etf_id == "00999A":
                return []
            return [
                {
                    "date": target,
                    "stock_id": etf_id,
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10.5,
                    "volume": 100,
                }
            ]

        with patch("backend.services.public_data_loader._fetch_twse_stock_day", side_effect=fetch), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=1
        ):
            report = refresh_etf_price_history(
                self.db,
                etf_ids=["00999A", "0056"],
                as_of=target,
                max_workers=1,
                retry_backoff_seconds=0,
            )

        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["coverage_ok"])
        self.assertEqual(report["freshness"]["required_current_etf_count"], 2)
        self.assertEqual(report["freshness"]["current_etf_count"], 1)
        self.assertEqual(report["target_fetch"]["failed_etfs"], 1)
        self.assertEqual(report["target_fetch"]["retried_etfs"], 1)
        self.assertEqual(report["history_backfill"]["status"], "skipped_target_coverage_failed")
        self.assertTrue(all(start == target and end == target for _, start, end in calls))

        # The lower-level loader reports durable target rows.  The scheduled
        # stage uses this count to distinguish a retryable cache from a
        # publishable ETF snapshot; it never weakens this freshness gate.
        self.assertEqual(report["target_fetch"]["rows_upserted"], 1)

    def test_price_freshness_ratio_tolerates_non_daily_trade_and_excludes_future_listing(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00991A','當日 ETF','國內成分證券指數股票型基金（主動式）',1,1,'2026-01-01',1),
                  ('00992A','暫停交易 ETF','國內成分證券指數股票型基金（主動式）',1,1,'2026-01-01',1),
                  ('00993A','尚未上市 ETF','國內成分證券指數股票型基金（主動式）',1,1,'2026-08-01',1)
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume) VALUES
                  ('2026-07-20','00991A',10,11,9,10.5,100),
                  ('2026-07-17','00992A',20,21,19,20.5,100)
                """
            )
        )
        self.db.commit()
        report = etf_price_freshness_report(
            self.db,
            etf_ids=["00991A", "00992A", "00993A"],
            target_date=date(2026, 7, 20),
            min_current_ratio=0.5,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["eligible_etf_count"], 2)
        self.assertEqual(report["current_etf_count"], 1)
        self.assertEqual(report["not_yet_listed_etf_count"], 1)
        statuses = {item["etf_id"]: item["status"] for item in report["items"]}
        self.assertEqual(statuses["00992A"], "stale")
        self.assertEqual(statuses["00993A"], "not_yet_listed")

    def test_toolkit_marks_old_price_as_stale_and_data_pending(self):
        last_date = self._seed_two_etfs()
        payload = etf_toolkit_payload(self.db, as_of=last_date + timedelta(days=1))
        self.assertEqual(payload["availability"]["performance"], "stale")
        by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        self.assertEqual(by_id["00999A"]["status"], "stale")
        self.assertEqual(by_id["00999A"]["data_label"], "資料待補")
        self.assertEqual(by_id["00999A"]["freshness"]["latest_date"], last_date.isoformat())

    def test_static_export_adds_one_consolidated_toolkit_asset(self):
        class RecordingExporter:
            def __init__(self):
                self.urls = []

            def safe(self, url, producer, *, fallback, source="computed"):
                self.urls.append(url)
                return producer()

        exporter = RecordingExporter()
        empty_toolkit = {
            "version": 1,
            "performance": {"items": []},
            "similarity": {"pairs": []},
            "dividend_calendar": {"items": []},
            "retirement_calculator": {"items": []},
        }
        with patch.multiple(
            "scripts.export_static_api",
            etf_data_status=Mock(return_value={}),
            etf_overview=Mock(return_value=[]),
            etf_recommendations=Mock(return_value={"items": []}),
            etf_toolkit_payload=Mock(return_value=empty_toolkit),
            stock_flow_ranking=Mock(return_value={"buys": [], "sells": []}),
            etf_top_holdings_ranking=Mock(return_value={"items": []}),
            daily_etf_changes=Mock(return_value={"items": []}),
        ):
            export_etf_static_assets(exporter, self.db)
        self.assertEqual(exporter.urls.count("/api/etf/toolkit"), 1)
        self.assertFalse(any("similarity/" in url or "performance/" in url for url in exporter.urls))

    def test_production_static_export_rejects_empty_or_fallback_toolkit(self):
        class ManifestExporter:
            def __init__(self):
                self.urls = []

            def safe(self, url, producer, *, fallback, source="computed"):
                try:
                    payload = producer()
                    entry_source = source
                    error = None
                except Exception as exc:
                    payload = fallback
                    entry_source = "fallback"
                    error = str(exc)
                self.urls.append({"url": url, "source": entry_source, "error": error})
                return payload

        exporter = ManifestExporter()
        with patch.multiple(
            "scripts.export_static_api",
            etf_data_status=Mock(return_value={}),
            etf_overview=Mock(return_value=[]),
            etf_recommendations=Mock(return_value={"items": []}),
            etf_toolkit_payload=Mock(side_effect=RuntimeError("toolkit query failed")),
        ), self.assertRaisesRegex(RuntimeError, "static contract failed"):
            export_etf_static_assets(exporter, self.db, require_toolkit=True)

    def test_daily_etf_refresh_always_refreshes_current_master(self):
        tracked_ids = [f"T{index:04d}" for index in range(20)]
        list_result = {"status": "success", "etf_count": 100}
        status = {"snapshot_days": 2}
        load_list_mock = Mock(return_value=list_result)
        with patch.multiple(
            "backend.services.refresh_pipeline",
            etf_data_status=Mock(return_value=status),
            load_etf_list=load_list_mock,
            load_etf_holdings=Mock(return_value={"etf_requested": 20, "etf_loaded": 20}),
            select_tracked_etf_ids=Mock(return_value=tracked_ids),
            latest_kline_date=Mock(return_value=date(2026, 7, 17)),
            refresh_etf_price_history=Mock(return_value={"status": "success", "coverage_ok": True}),
            load_etf_dividend_calendar=Mock(
                return_value={"status": "success", "covered_etfs": 20}
            ),
        ):
            report = refresh_etf_holdings(self.db)
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["list"], list_result)
        load_list_mock.assert_called_once_with(self.db)

    def test_production_release_requires_current_price_and_exact_dividend_universe(self):
        current = {
            "etf": {
                "status": "success",
                "tracked_etf_count": 2,
                "price_history": {"coverage_ok": True},
                "dividend_calendar": {"status": "success", "covered_etfs": 2},
                "errors": [],
            }
        }
        self.assertIs(
            require_current_etf_toolkit_run(
                current,
                refresh_mode="daily",
                skip_refresh=False,
            ),
            current["etf"],
        )
        current["etf"]["price_history"]["coverage_ok"] = False
        current["etf"]["status"] = "failed"
        current["etf"]["errors"] = ["ETF target-session price coverage 1/2"]
        with self.assertRaisesRegex(RuntimeError, "price coverage 1/2"):
            require_current_etf_toolkit_run(
                current,
                refresh_mode="daily",
                skip_refresh=False,
            )
        current["etf"]["price_history"]["coverage_ok"] = True
        current["etf"]["dividend_calendar"]["covered_etfs"] = 1
        current["etf"]["errors"] = ["ETF dividend coverage gate failed: 1/2"]
        with self.assertRaisesRegex(RuntimeError, "dividend coverage gate failed"):
            require_current_etf_toolkit_run(
                current,
                refresh_mode="full",
                skip_refresh=False,
            )

    def test_five_year_calendar_anchored_returns_compute_on_twse_session_density(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '0050','元大台灣50','元大','國內成分證券指數股票型基金',0,1,'2003-06-30',5000000
                )
                """
            )
        )
        target = date(2026, 2, 12)
        start = target - timedelta(days=366 * 5 + HISTORY_CUTOFF_BUFFER_DAYS)
        # Include realistic 10-12 calendar-day Lunar New Year closures plus Taiwan national holidays
        # (~242 trading sessions/year), specifically placing target - 5y (2021-02-12) inside 2021 LNY.
        lny_closures = (
            (date(2021, 2, 6), date(2021, 2, 16)),
            (date(2022, 1, 27), date(2022, 2, 6)),
            (date(2023, 1, 18), date(2023, 1, 29)),
            (date(2024, 2, 6), date(2024, 2, 14)),
            (date(2025, 1, 23), date(2025, 2, 2)),
        )
        annual_holiday_md = {
            (1, 1),
            (1, 2),
            (2, 27),
            (2, 28),
            (4, 3),
            (4, 4),
            (4, 5),
            (5, 1),
            (6, 14),
            (6, 15),
            (9, 21),
            (9, 22),
            (10, 9),
            (10, 10),
        }
        kline_rows = []
        close_by_date: dict[str, float] = {}
        day = start
        idx = 0
        while day <= target:
            in_lny = any(lo <= day <= hi for lo, hi in lny_closures)
            is_holiday = (day.month, day.day) in annual_holiday_md
            if day.weekday() < 5 and not in_lny and not is_holiday:
                close_val = round(100.0 + idx * 0.05, 4)
                iso = day.isoformat()
                close_by_date[iso] = close_val
                kline_rows.append(
                    {
                        "date": iso,
                        "stock_id": "0050",
                        "open": close_val,
                        "high": close_val + 0.5,
                        "low": close_val - 0.5,
                        "close": close_val,
                        "volume": 5000,
                    }
                )
                idx += 1
            day += timedelta(days=1)
        # Confirm TWSE-like density: even full 5y+45d window has <= 1260 sessions (old bar-count 5y was permanently None!)
        five_year_sessions = sum(1 for d_iso in close_by_date if d_iso >= "2021-02-12")
        self.assertLess(five_year_sessions, 1260)
        self.assertLessEqual(len(kline_rows), 1260)

        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,:stock_id,:open,:high,:low,:close,:volume)
                """
            ),
            kline_rows,
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES
                  ('2021-07-20','0050','元大台灣50','2021-07-25','2021-08-15',1.5,2021,'https://twse.test','2026-02-12'),
                  ('2023-07-20','0050','元大台灣50','2023-07-25','2023-08-15',1.8,2023,'https://twse.test','2026-02-12'),
                  ('2025-07-20','0050','元大台灣50','2025-07-25','2025-08-15',2.0,2025,'https://twse.test','2026-02-12')
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_sync_state(
                  source_key,coverage_start,coverage_end,row_count,source_row_count,
                  tracked_etf_count,covered_etf_count,tracked_etf_ids_json,source_url,updated_at
                ) VALUES(
                  'twse_etfortune_dividend','2020-01-01','2027-12-31',3,3,1,1,
                  '["0050"]','https://twse.test','2026-02-12'
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_coverage(
                  etf_id,coverage_start,coverage_end,event_count,source_url,updated_at
                ) VALUES('0050','2020-01-01','2027-12-31',3,'https://twse.test','2026-02-12')
                """
            )
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=target)
        perf = payload["performance"]["items"][0]
        self.assertEqual(perf["basis"], "cash_distribution_total_return")
        for horizon in ("1m", "3m", "6m", "1y", "3y", "5y", "ytd", "available_history"):
            self.assertIsNotNone(perf["returns"][horizon]["price_pct"], f"missing price_pct for {horizon}")
            self.assertIsNotNone(
                perf["returns"][horizon]["total_return_pct"],
                f"missing total_return_pct for {horizon}",
            )
        # Anchor for 2026-02-12 - 5y = 2021-02-12 falls inside LNY closure -> anchors to 2021-02-05
        expected_5y_price = round((close_by_date["2026-02-12"] / close_by_date["2021-02-05"] - 1.0) * 100.0, 2)
        self.assertEqual(perf["returns"]["5y"]["price_pct"], expected_5y_price)
        self.assertGreater(
            perf["returns"]["5y"]["total_return_pct"],
            perf["returns"]["5y"]["price_pct"],
        )

    def test_calendar_anchored_returns_reject_young_etf_and_300_calendar_day_1y(self):
        # 1) 2-year-old ETF: 1m/3m/6m/1y finite, 3y/5y None
        two_year_bars = []
        day = date(2024, 7, 1)
        end = date(2026, 7, 20)
        idx = 0
        while day <= end:
            if day.weekday() < 5:
                two_year_bars.append((day.isoformat(), 20.0 + idx * 0.02))
                idx += 1
            day += timedelta(days=1)
        two_year_perf = _performance_payload(
            two_year_bars,
            {},
            dividend_coverage_start="2024-01-01",
            dividend_coverage_end="2027-12-31",
        )
        for horizon in ("1m", "3m", "6m", "1y"):
            self.assertIsNotNone(two_year_perf["returns"][horizon]["price_pct"])
            self.assertIsNotNone(two_year_perf["returns"][horizon]["total_return_pct"])
        self.assertIsNone(two_year_perf["returns"]["3y"]["price_pct"])
        self.assertIsNone(two_year_perf["returns"]["3y"]["total_return_pct"])
        self.assertIsNone(two_year_perf["returns"]["5y"]["price_pct"])
        self.assertIsNone(two_year_perf["returns"]["5y"]["total_return_pct"])

        # 2) 300 consecutive daily bars spanning only 299 calendar days (~10 months): 1y MUST be None
        short_bars = [
            ((date(2025, 9, 1) + timedelta(days=offset)).isoformat(), 20.0 + offset * 0.02)
            for offset in range(300)
        ]
        short_perf = _performance_payload(
            short_bars,
            {},
            dividend_coverage_start="2025-01-01",
            dividend_coverage_end="2027-12-31",
        )
        self.assertIsNotNone(short_perf["returns"]["1m"]["price_pct"])
        self.assertIsNotNone(short_perf["returns"]["3m"]["price_pct"])
        self.assertIsNotNone(short_perf["returns"]["6m"]["price_pct"])
        self.assertIsNone(short_perf["returns"]["1y"]["price_pct"])
        self.assertIsNone(short_perf["returns"]["1y"]["total_return_pct"])

    def test_calendar_anchored_returns_handle_leap_day_and_month_end_clamping(self):
        # Leap day 2024-02-29: 1y -> 2023-02-28, 5y -> 2019-02-28
        leap_bars = []
        day = date(2019, 2, 20)
        end = date(2024, 2, 29)
        price_map: dict[str, float] = {}
        idx = 0
        while day <= end:
            if day.weekday() < 5:
                px = round(50.0 + idx * 0.03, 4)
                iso = day.isoformat()
                price_map[iso] = px
                leap_bars.append((iso, px))
                idx += 1
            day += timedelta(days=1)
        leap_perf = _performance_payload(
            leap_bars,
            {},
            dividend_coverage_start="2019-01-01",
            dividend_coverage_end="2025-12-31",
        )
        self.assertEqual(
            leap_perf["returns"]["1y"]["price_pct"],
            round((price_map["2024-02-29"] / price_map["2023-02-28"] - 1.0) * 100.0, 2),
        )
        self.assertEqual(
            leap_perf["returns"]["5y"]["price_pct"],
            round((price_map["2024-02-29"] / price_map["2019-02-28"] - 1.0) * 100.0, 2),
        )

        # Month-end 2026-03-31: 1m -> 2026-02-28 (latest weekday 2026-02-27), 6m -> 2025-09-30
        me_bars = []
        day = date(2025, 9, 20)
        end = date(2026, 3, 31)
        me_map: dict[str, float] = {}
        idx = 0
        while day <= end:
            if day.weekday() < 5:
                px = round(40.0 + idx * 0.1, 4)
                iso = day.isoformat()
                me_map[iso] = px
                me_bars.append((iso, px))
                idx += 1
            day += timedelta(days=1)
        me_perf = _performance_payload(
            me_bars,
            {},
            dividend_coverage_start="2025-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertEqual(
            me_perf["returns"]["1m"]["price_pct"],
            round((me_map["2026-03-31"] / me_map["2026-02-27"] - 1.0) * 100.0, 2),
        )
        self.assertEqual(
            me_perf["returns"]["6m"]["price_pct"],
            round((me_map["2026-03-31"] / me_map["2025-09-30"] - 1.0) * 100.0, 2),
        )

    def test_discontinuity_segmentation_and_ytd_preserved_under_calendar_returns(self):
        bars = []
        day = date(2021, 7, 1)
        end = date(2026, 7, 20)
        split_date = date(2025, 1, 15)
        idx = 0
        while day <= end:
            if day.weekday() < 5:
                base = 160.0 + idx * 0.05
                close = base * 0.25 if day >= split_date else base
                bars.append((day.isoformat(), round(close, 4)))
                idx += 1
            day += timedelta(days=1)
        perf = _performance_payload(
            bars,
            {},
            dividend_coverage_start="2021-01-01",
            dividend_coverage_end="2027-12-31",
        )
        self.assertTrue(perf["discontinuity_detected"])
        self.assertIn("raw_price_discontinuity", perf["discontinuity_reasons"])
        self.assertEqual(perf["continuity_start"], "2025-01-15")
        for horizon in ("1m", "3m", "6m", "1y", "ytd"):
            self.assertIsNotNone(perf["returns"][horizon]["price_pct"])
        self.assertIsNone(perf["returns"]["3y"]["price_pct"])
        self.assertIsNone(perf["returns"]["5y"]["price_pct"])

    def test_january_cutoff_aligns_dividend_coverage_and_active_bootstrap_buffer(self):
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '00981A','主動測試','測試','國內成分證券指數股票型基金（主動式）',1,1,'2015-01-01',1000000
                )
                """
            )
        )
        self.db.commit()
        jan_target = date(2026, 1, 15)

        # 1) load_etf_dividend_calendar in Jan must step back start_year to 2020 so coverage_start <= cutoff
        response = Mock()
        response.text = DIVIDEND_HTML.replace("00999A", "00981A")
        response.raise_for_status.return_value = None
        with patch("backend.services.etf_toolkit.requests.get", return_value=response) as get_mock:
            div_report = load_etf_dividend_calendar(
                self.db,
                etf_ids=["00981A"],
                as_of=jan_target,
                history_years=5,
                min_source_rows=1,
                min_source_etfs=1,
            )
        self.assertEqual(get_mock.call_args.kwargs["params"]["startDate"], "2020")
        self.assertEqual(div_report["coverage_start"], "2020-01-01")

        # 2) refresh_etf_price_history active cold bootstrap requests 366*5 + HISTORY_CUTOFF_BUFFER_DAYS
        calls = []

        def fetch(etf_id, start, end):
            calls.append((etf_id, start, end))
            return [
                {
                    "date": end,
                    "stock_id": etf_id,
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.0,
                    "close": 10.5,
                    "volume": 100,
                }
            ]

        with patch("backend.services.public_data_loader._fetch_twse_stock_day", side_effect=fetch), patch(
            "backend.services.public_data_loader._recompute_kline_indicators", return_value=1
        ):
            refresh_etf_price_history(
                self.db,
                etf_ids=["00981A"],
                as_of=jan_target,
                max_workers=1,
                bootstrap_years=5,
                retry_backoff_seconds=0,
            )
        history_calls = [(s, e) for _, s, e in calls if s != e]
        self.assertEqual(len(history_calls), 1)
        expected_start = jan_target - timedelta(days=366 * 5 + HISTORY_CUTOFF_BUFFER_DAYS)
        self.assertEqual(history_calls[0][0], expected_start)

        # 3) Mature ETF queried on Jan 15 retains cash_distribution_total_return
        day = expected_start
        bars = []
        idx = 0
        while day <= jan_target:
            if day.weekday() < 5:
                bars.append(
                    {
                        "date": day.isoformat(),
                        "stock_id": "00981A",
                        "open": 20.0 + idx * 0.01,
                        "high": 21.0 + idx * 0.01,
                        "low": 19.0 + idx * 0.01,
                        "close": 20.0 + idx * 0.01,
                        "volume": 1000,
                    }
                )
                idx += 1
            day += timedelta(days=1)
        self.db.execute(text("DELETE FROM kline_technical"))
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,:stock_id,:open,:high,:low,:close,:volume)
                """
            ),
            bars,
        )
        self.db.commit()
        payload = etf_toolkit_payload(self.db, as_of=jan_target)
        perf = payload["performance"]["items"][0]
        self.assertEqual(perf["basis"], "cash_distribution_total_return")
        self.assertTrue(perf["cash_distribution_adjusted"])
        self.assertIsNotNone(perf["returns"]["5y"]["total_return_pct"])

    def test_null_cash_past_dividend_downgrades_total_return_without_breaking_calendar_gate(self):
        last_date = self._seed_two_etfs()
        # Inject one past dividend row with NULL cash_distribution inside continuous range & past 365d
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES(
                  '2026-06-15','00999A','主動測試','2026-06-20','2026-07-05',NULL,
                  2026,'https://twse.test','2026-07-19'
                )
                """
            )
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        # OCI calendar gate stays green (covered_etf_count == tracked_etf_count)
        self.assertEqual(payload["dividend_calendar"]["status"], "ready")
        self.assertEqual(payload["availability"]["dividend_calendar"], "ready")
        self.assertEqual(
            payload["dividend_calendar"]["covered_etf_count"],
            payload["dividend_calendar"]["tracked_etf_count"],
        )

        perf_by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        calc_by_id = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}
        perf = perf_by_id["00999A"]
        calc = calc_by_id["00999A"]

        self.assertEqual(perf["basis"], "unadjusted_price_return")
        self.assertFalse(perf["cash_distribution_adjusted"])
        self.assertEqual(perf["risk_basis"], "price")
        self.assertTrue(perf["has_missing_cash_distribution"])
        self.assertEqual(perf["missing_cash_ex_dates"], ["2026-06-15"])
        self.assertEqual(perf["total_return_unavailable_reason"], "missing_cash_distribution")
        self.assertTrue(perf["dividend_coverage"]["has_missing_cash_distribution"])
        self.assertEqual(perf["dividend_coverage"]["missing_cash_ex_dates"], ["2026-06-15"])
        for horizon_data in perf["returns"].values():
            self.assertIsNone(horizon_data["total_return_pct"])
        self.assertIsNotNone(perf["returns"]["1y"]["price_pct"])
        self.assertIsNone(perf["annualized_total_return_pct"])
        self.assertIsNone(perf["total_return_annualized_volatility_pct"])
        self.assertIsNone(perf["total_return_max_drawdown_pct"])
        self.assertTrue(all(pt[2] is None for pt in perf["weekly_series"]))

        # TTM null-cash consistency on both performance and retirement calculator items
        for item in (perf, calc):
            self.assertEqual(item["dividend_data_status"], "資料待補")
            self.assertIsNone(item["has_trailing_distribution"])
            self.assertIsNone(item["trailing_cash_distribution_twd"])
            self.assertIsNone(item["trailing_cash_distribution_yield_pct"])
            self.assertEqual(item["distribution_events_365d"], 0)
            self.assertIsNone(item["distribution_frequency"])

    def test_future_or_pre_segment_null_cash_and_explicit_zero_cash_do_not_downgrade(self):
        # Verify _float_or_none preserves 0 and 0.0 while rejecting bool/inf/NaN
        self.assertEqual(_float_or_none(0), 0.0)
        self.assertEqual(_float_or_none(0.0), 0.0)
        self.assertEqual(_float_or_none("0"), 0.0)
        self.assertIsNone(_float_or_none(True))
        self.assertIsNone(_float_or_none(False))
        self.assertIsNone(_float_or_none(float("inf")))
        self.assertIsNone(_float_or_none(float("nan")))

        # 1) Direct _performance_payload: future null-cash and pre-split null-cash do NOT downgrade
        bars = [
            ("2025-01-02", 100.0),
            ("2025-01-03", 101.0),
            ("2025-01-06", 25.0),  # >35% split boundary -> continuity_start = 2025-01-06
            ("2025-01-07", 25.5),
            ("2025-01-08", 26.0),
        ]
        perf = _performance_payload(
            bars,
            {
                "2025-01-03": None,  # pre-segment
                "2025-01-07": 0.0,   # explicit zero cash inside segment
                "2025-02-01": None,  # future ex_date > last_date
            },
            dividend_coverage_start="2025-01-01",
            dividend_coverage_end="2025-12-31",
        )
        self.assertEqual(perf["basis"], "cash_distribution_total_return")
        self.assertTrue(perf["cash_distribution_adjusted"])
        self.assertFalse(perf["has_missing_cash_distribution"])
        self.assertEqual(perf["missing_cash_ex_dates"], [])
        self.assertIsNone(perf["total_return_unavailable_reason"])

        # 2) Full toolkit with explicit 0.0 cash distribution stored in SQLite for 0056
        last_date = self._seed_two_etfs()
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES
                  ('2026-03-15','0056','被動測試','2026-03-20','2026-04-05',0.0,2026,'https://twse.test','2026-07-19'),
                  ('2026-09-15','0056','被動測試','2026-09-20','2026-10-05',NULL,2026,'https://twse.test','2026-07-19')
                """
            )
        )
        self.db.commit()
        payload = etf_toolkit_payload(self.db, as_of=last_date)
        perf_56 = {item["etf_id"]: item for item in payload["performance"]["items"]}["0056"]
        calc_56 = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}["0056"]
        self.assertEqual(perf_56["basis"], "cash_distribution_total_return")
        self.assertFalse(perf_56["has_missing_cash_distribution"])
        for item in (perf_56, calc_56):
            self.assertEqual(item["dividend_data_status"], "ready")
            self.assertFalse(item["has_trailing_distribution"])
            self.assertEqual(item["trailing_cash_distribution_twd"], 0.0)
            self.assertEqual(item["trailing_cash_distribution_yield_pct"], 0.0)

    def test_dividend_calendar_exports_full_covered_history_sorted_and_bounded(self):
        last_date = self._seed_two_etfs()
        self.db.execute(text("DELETE FROM etf_dividend_calendar"))
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES
                  ('2020-06-15','0056','被動測試','2020-06-20','2020-07-10',1.0,2020,'https://twse.test','2026-07-19'),
                  ('2022-04-20','0056','被動測試','2022-04-25','2022-05-10',1.2,2022,'https://twse.test','2026-07-19'),
                  ('2024-04-20','0056','被動測試','2024-04-25','2024-05-10',1.4,2024,'https://twse.test','2026-07-19'),
                  ('2025-04-20','00999A','主動測試','2025-04-25','2025-05-10',0.3,2025,'https://twse.test','2026-07-19'),
                  ('2026-01-20','00999A','主動測試','2026-01-25','2026-02-10',0.4,2026,'https://twse.test','2026-07-19'),
                  ('2026-06-15','00999A','主動測試','2026-06-20','2026-07-05',0.5,2026,'https://twse.test','2026-07-19'),
                  ('2026-08-20','0056','被動測試','2026-08-25','2026-09-10',0.9,2026,'https://twse.test','2026-07-19')
                """
            )
        )
        self.db.commit()
        payload = etf_toolkit_payload(self.db, as_of=last_date)
        cal_items = payload["dividend_calendar"]["items"]
        ex_dates = [row["ex_date"] for row in cal_items]
        self.assertNotIn("2020-06-15", ex_dates)
        self.assertEqual(
            ex_dates,
            ["2022-04-20", "2024-04-20", "2025-04-20", "2026-01-20", "2026-06-15", "2026-08-20"],
        )
        self.assertEqual(
            [(row["ex_date"], row["etf_id"]) for row in cal_items],
            sorted((row["ex_date"], row["etf_id"]) for row in cal_items),
        )
        for row in cal_items:
            self.assertIn("days_until_ex_date", row)
            self.assertEqual(row["source_url"], "https://twse.test")
            self.assertEqual(row["is_active"], row["etf_id"] == "00999A")

    def test_verified_zero_dividend_distinguished_from_missing_coverage(self):
        last_date = self._seed_two_etfs()
        # Add 3rd ETF 00998A with no etf_dividend_coverage row (uncovered)
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '00998A','新主動 ETF','測試','國內成分證券指數股票型基金（主動式）',1,1,'2026-01-01',100000
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,'00998A',10,11,9,10.5,100)
                """
            ),
            {"date": last_date.isoformat()},
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        perf_by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        calc_by_id = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}
        ttm_keys = (
            "dividend_data_status",
            "has_trailing_distribution",
            "trailing_cash_distribution_twd",
            "trailing_cash_distribution_yield_pct",
            "distribution_events_365d",
            "distribution_frequency",
        )
        for eid in ("00999A", "0056", "00998A"):
            for key in ttm_keys:
                self.assertEqual(perf_by_id[eid][key], calc_by_id[eid][key], f"{eid}.{key} mismatch")

        # 1) 00999A: covered & paid (0.5 + 0.4 = 0.9)
        self.assertEqual(perf_by_id["00999A"]["dividend_data_status"], "ready")
        self.assertIs(perf_by_id["00999A"]["has_trailing_distribution"], True)
        self.assertEqual(perf_by_id["00999A"]["trailing_cash_distribution_twd"], 0.9)
        self.assertGreater(perf_by_id["00999A"]["trailing_cash_distribution_yield_pct"], 0.0)
        self.assertEqual(perf_by_id["00999A"]["distribution_events_365d"], 2)
        self.assertEqual(perf_by_id["00999A"]["distribution_frequency"], "semiannual")

        # 2) 0056: covered & verified 0-dividend
        self.assertEqual(perf_by_id["0056"]["dividend_data_status"], "ready")
        self.assertIs(perf_by_id["0056"]["has_trailing_distribution"], False)
        self.assertEqual(perf_by_id["0056"]["trailing_cash_distribution_twd"], 0.0)
        self.assertEqual(perf_by_id["0056"]["trailing_cash_distribution_yield_pct"], 0.0)
        self.assertEqual(perf_by_id["0056"]["distribution_events_365d"], 0)
        self.assertIsNone(perf_by_id["0056"]["distribution_frequency"])

        # 3) 00998A: uncovered
        self.assertEqual(perf_by_id["00998A"]["dividend_data_status"], "資料待補")
        self.assertIsNone(perf_by_id["00998A"]["has_trailing_distribution"])
        self.assertIsNone(perf_by_id["00998A"]["trailing_cash_distribution_twd"])
        self.assertIsNone(perf_by_id["00998A"]["trailing_cash_distribution_yield_pct"])
        self.assertEqual(perf_by_id["00998A"]["distribution_events_365d"], 0)
        self.assertIsNone(perf_by_id["00998A"]["distribution_frequency"])

    def test_toolkit_payload_strict_json_finiteness(self):
        last_date = self._seed_two_etfs()
        # Add flat-price ETF (exact 0.0% CAGR) to verify zero-preservation & strict JSON
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '00997A','平盤測試','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',500000
                )
                """
            )
        )
        start = last_date - timedelta(days=384)
        flat_rows = [
            {
                "date": (start + timedelta(days=offset)).isoformat(),
                "stock_id": "00997A",
                "open": 25.0,
                "high": 25.0,
                "low": 25.0,
                "close": 25.0,
                "volume": 500,
            }
            for offset in range(385)
        ]
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:date,:stock_id,:open,:high,:low,:close,:volume)
                """
            ),
            flat_rows,
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES(
                  '2026-05-15','00999A','主動測試','2026-05-20','2026-06-05',NULL,
                  2026,'https://twse.test','2026-07-19'
                )
                """
            )
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        encoded = json.dumps(payload, allow_nan=False)
        self.assertIsInstance(encoded, str)
        calc_flat = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}["00997A"]
        self.assertEqual(calc_flat["annual_price_return_pct"], 0.0)
        self.assertEqual(calc_flat["reference_annual_return_pct"], 0.0)

    def test_extreme_dividend_and_tiny_close_overflow_never_crashes_or_publishes_partial_total_return(self):
        # 1) Extreme finite dividend (1e160) must not crash _annualized_volatility with OverflowError
        bars_25 = [((date(2026, 6, 1) + timedelta(days=i)).isoformat(), 10.0) for i in range(25)]
        perf_huge_div = _performance_payload(
            bars_25,
            {bars_25[12][0]: 1e160},
            dividend_coverage_start="2026-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertIsNone(perf_huge_div["total_return_annualized_volatility_pct"])
        self.assertIsNone(perf_huge_div["annualized_volatility_pct"])
        self.assertIsInstance(json.dumps(perf_huge_div, allow_nan=False), str)

        # 2) Tiny close (1e-160) with normal 1.0 dividend must not crash _annualized_volatility
        tiny_bars = [((date(2026, 6, 1) + timedelta(days=i)).isoformat(), 1e-160) for i in range(25)]
        perf_tiny_close = _performance_payload(
            tiny_bars,
            {tiny_bars[12][0]: 1.0},
            dividend_coverage_start="2026-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertIsNone(perf_tiny_close["total_return_annualized_volatility_pct"])
        self.assertIsNone(perf_tiny_close["annualized_volatility_pct"])
        self.assertIsInstance(json.dumps(perf_tiny_close, allow_nan=False), str)

        # 3) Mid-series running_total overflow (1e308) must cleanly downgrade the entire total-return series
        bars_30 = [
            ((date(2026, 6, 1) + timedelta(days=i)).isoformat(), 10.0 + (0.1 if i % 2 else -0.1))
            for i in range(30)
        ]
        perf_overflow = _performance_payload(
            bars_30,
            {bars_30[25][0]: 1e308},
            dividend_coverage_start="2026-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertEqual(perf_overflow["basis"], "unadjusted_price_return")
        self.assertIs(perf_overflow["cash_distribution_adjusted"], False)
        self.assertEqual(perf_overflow["risk_basis"], "price")
        self.assertEqual(perf_overflow["total_return_unavailable_reason"], "numeric_overflow")
        self.assertIsNone(perf_overflow["total_return_annualized_volatility_pct"])
        self.assertIsNone(perf_overflow["total_return_max_drawdown_pct"])
        self.assertIsNone(perf_overflow["annualized_total_return_pct"])
        self.assertIsNone(perf_overflow["returns"]["available_history"]["total_return_pct"])
        self.assertTrue(all(pt[2] is None for pt in perf_overflow["weekly_series"]))
        self.assertIsNotNone(perf_overflow["price_annualized_volatility_pct"])
        self.assertEqual(
            perf_overflow["annualized_volatility_pct"],
            perf_overflow["price_annualized_volatility_pct"],
        )
        self.assertIsInstance(json.dumps(perf_overflow, allow_nan=False), str)

        # 4) Full SQLite toolkit payload with 1e160 and 1e308 dividends never crashes & stays strict JSON
        last_date = self._seed_two_etfs()
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES
                  ('2026-05-10','00999A','主動測試','2026-05-12','2026-05-25',1e160,2026,'https://twse.test','2026-07-19'),
                  ('2026-05-10','0056','高股息測試','2026-05-12','2026-05-25',1e308,2026,'https://twse.test','2026-07-19')
                """
            )
        )
        self.db.commit()
        payload = etf_toolkit_payload(self.db, as_of=last_date)
        self.assertIsInstance(json.dumps(payload, allow_nan=False), str)
        perf_by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        self.assertIsNone(perf_by_id["00999A"]["total_return_annualized_volatility_pct"])
        self.assertEqual(perf_by_id["0056"]["basis"], "unadjusted_price_return")
        self.assertEqual(perf_by_id["0056"]["total_return_unavailable_reason"], "numeric_overflow")
        self.assertTrue(all(pt[2] is None for pt in perf_by_id["0056"]["weekly_series"]))

    def test_explicit_zero_cash_rows_keep_zero_distribution_events_and_float_zero(self):
        last_date = self._seed_two_etfs()
        # Add 3 covered ETFs:
        # - 00991A: 0 dividend rows (verified 0-dividend)
        # - 00992A: direct SQLite explicit 0.0 cash row
        # - 00997A: mixed 0.5 + 0.0 in past 365d -> 1 event / "annual"
        # - 00996A: covered 0-dividend with no prices -> trailing_cash=0.0 (float), yield=None
        # - 0056: two TWSE HTML explicit 0 / 0.00 rows loaded end-to-end
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES
                  ('00991A','零配息無列','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',100000),
                  ('00992A','零配息零元','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',100000),
                  ('00997A','混合配息','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',100000),
                  ('00996A','無價零配息','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',100000)
                """
            )
        )
        start = last_date - timedelta(days=384)
        for eid in ("00991A", "00992A", "00997A"):
            rows = [
                {
                    "date": (start + timedelta(days=offset)).isoformat(),
                    "stock_id": eid,
                    "open": 20.0,
                    "high": 20.5,
                    "low": 19.8,
                    "close": 20.0,
                    "volume": 500,
                }
                for offset in range(385)
            ]
            self.db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                    VALUES(:date,:stock_id,:open,:high,:low,:close,:volume)
                    """
                ),
                rows,
            )
        self.db.commit()

        html_page = """
        <html><body><table id="myTable"><tbody>
          <tr>
            <td>0056</td><td>高股息測試</td><td>115年03月10日</td>
            <td>115年03月12日</td><td>115年03月25日</td><td>0</td>
            <td><a>詳細資料</a></td><td>115</td>
          </tr>
          <tr>
            <td>0056</td><td>高股息測試</td><td>115年06月10日</td>
            <td>115年06月12日</td><td>115年06月25日</td><td>0.00</td>
            <td><a>詳細資料</a></td><td>115</td>
          </tr>
          <tr>
            <td>00997A</td><td>混合配息</td><td>115年02月15日</td>
            <td>115年02月17日</td><td>115年03月01日</td><td>0.50</td>
            <td><a>詳細資料</a></td><td>115</td>
          </tr>
          <tr>
            <td>00997A</td><td>混合配息</td><td>115年05月15日</td>
            <td>115年05月17日</td><td>115年06月01日</td><td>0.00</td>
            <td><a>詳細資料</a></td><td>115</td>
          </tr>
        </tbody></table></body></html>
        """
        resp = Mock()
        resp.text = html_page
        resp.raise_for_status.return_value = None
        with patch("backend.services.etf_toolkit.requests.get", return_value=resp):
            load_etf_dividend_calendar(
                self.db,
                as_of=last_date,
                min_source_rows=4,
                min_source_etfs=2,
            )

        # Also inject a direct SQLite explicit 0.0 row for 00992A
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES(
                  '2026-04-15','00992A','零配息零元','2026-04-17','2026-05-01',0.0,
                  2026,'https://twse.test','2026-07-19'
                )
                """
            )
        )
        self.db.commit()

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        perf_by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        calc_by_id = {item["etf_id"]: item for item in payload["retirement_calculator"]["items"]}
        ttm_keys = (
            "dividend_data_status",
            "has_trailing_distribution",
            "trailing_cash_distribution_twd",
            "trailing_cash_distribution_yield_pct",
            "distribution_events_365d",
            "distribution_frequency",
        )

        # 00991A (0 rows), 0056 (two TWSE HTML 0/0.00 rows), 00992A (SQLite 0.0 row)
        for eid in ("00991A", "0056", "00992A"):
            for section in (perf_by_id[eid], calc_by_id[eid]):
                self.assertEqual(section["dividend_data_status"], "ready", eid)
                self.assertIs(section["has_trailing_distribution"], False, eid)
                self.assertEqual(section["trailing_cash_distribution_twd"], 0.0, eid)
                self.assertIsInstance(section["trailing_cash_distribution_twd"], float, eid)
                self.assertEqual(section["trailing_cash_distribution_yield_pct"], 0.0, eid)
                self.assertIsInstance(section["trailing_cash_distribution_yield_pct"], float, eid)
                self.assertEqual(section["distribution_events_365d"], 0, eid)
                self.assertIsNone(section["distribution_frequency"], eid)
            for key in ttm_keys:
                self.assertEqual(perf_by_id[eid][key], calc_by_id[eid][key], f"{eid}.{key}")

        # 00996A (covered 0-dividend, no price -> cash 0.0 float, yield None)
        for section in (perf_by_id["00996A"], calc_by_id["00996A"]):
            self.assertEqual(section["dividend_data_status"], "ready")
            self.assertIs(section["has_trailing_distribution"], False)
            self.assertEqual(section["trailing_cash_distribution_twd"], 0.0)
            self.assertIsInstance(section["trailing_cash_distribution_twd"], float)
            self.assertIsNone(section["trailing_cash_distribution_yield_pct"])
            self.assertEqual(section["distribution_events_365d"], 0)
            self.assertIsNone(section["distribution_frequency"])

        # 00997A (0.5 + 0.0 -> 1 event / "annual", cash 0.5)
        for section in (perf_by_id["00997A"], calc_by_id["00997A"]):
            self.assertEqual(section["dividend_data_status"], "ready")
            self.assertIs(section["has_trailing_distribution"], True)
            self.assertEqual(section["trailing_cash_distribution_twd"], 0.5)
            self.assertEqual(section["distribution_events_365d"], 1)
            self.assertEqual(section["distribution_frequency"], "annual")

    def test_negative_cash_sanitized_in_calendar_and_text_infinity_hardened_in_freshness_and_similarity(self):
        # 1) HTML parser normalizes negative cash to None
        neg_html = """
        <html><body><table id="myTable"><tbody>
          <tr>
            <td>00999A</td><td>主動測試</td><td>115年05月10日</td>
            <td>115年05月12日</td><td>115年05月25日</td><td>-0.5</td>
            <td><a>詳細資料</a></td><td>115</td>
          </tr>
        </tbody></table></body></html>
        """
        parsed_neg = parse_twse_etf_dividend_html(neg_html)
        self.assertEqual(len(parsed_neg), 1)
        self.assertIsNone(parsed_neg[0]["cash_distribution"])

        # 2) Direct SQLite negative cash + non-integer announced_year + TEXT 'Infinity' K-line + 1e308 weights
        last_date = self._seed_two_etfs()
        prev_day = (last_date - timedelta(days=1)).isoformat()
        self.db.execute(
            text(
                """
                INSERT INTO etf_dividend_calendar(
                  ex_date,etf_id,etf_name,record_date,payment_date,cash_distribution,
                  announced_year,source_url,updated_at
                ) VALUES(
                  '2026-05-10','00999A','主動測試','2026-05-12','2026-05-25',-0.5,
                  'bad_year','https://twse.test','2026-07-19'
                )
                """
            )
        )
        # Replace 0056's target_date bar with SQLite TEXT 'Infinity'
        self.db.execute(
            text("DELETE FROM kline_technical WHERE stock_id='0056' AND date=:d"),
            {"d": last_date.isoformat()},
        )
        self.db.execute(
            text(
                """
                INSERT INTO kline_technical(date,stock_id,open,high,low,close,volume)
                VALUES(:d,'0056',20.0,20.5,19.8,'Infinity',1000)
                """
            ),
            {"d": last_date.isoformat()},
        )
        # Add 00991A with two 1e308 holding weights (sum -> inf)
        self.db.execute(
            text(
                """
                INSERT INTO etf_basic(
                  etf_id,name,issuer,fund_type,is_active,is_domestic,listed_date,units_outstanding
                ) VALUES(
                  '00991A','權重溢位','測試','國內成分證券指數股票型基金（主動式）',1,1,'2025-01-01',100000
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_holdings(date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES
                  (:d,'00991A','2330','台積電',1e308,1000),
                  (:d,'00991A','2317','鴻海',1e308,1000)
                """
            ),
            {"d": last_date.isoformat()},
        )
        self.db.commit()

        freshness = etf_price_freshness_report(self.db, etf_ids=["00999A", "0056"], target_date=last_date)
        fresh_by_id = {item["etf_id"]: item for item in freshness["items"]}
        self.assertEqual(fresh_by_id["0056"]["status"], "stale")
        self.assertEqual(fresh_by_id["0056"]["latest_date"], prev_day)
        self.assertEqual(fresh_by_id["00999A"]["status"], "current")

        payload = etf_toolkit_payload(self.db, as_of=last_date)
        self.assertIsInstance(json.dumps(payload, allow_nan=False), str)

        # Negative cash row sanitized to None in dividend_calendar.items + triggers null-cash guard
        cal_00999a = [
            row
            for row in payload["dividend_calendar"]["items"]
            if row["etf_id"] == "00999A" and row["ex_date"] == "2026-05-10"
        ]
        self.assertEqual(len(cal_00999a), 1)
        self.assertIsNone(cal_00999a[0]["cash_distribution"])
        self.assertIsNone(cal_00999a[0]["announced_year"])
        self.assertIsNone(cal_00999a[0]["cash_distribution_to_latest_close_pct"])

        perf_by_id = {item["etf_id"]: item for item in payload["performance"]["items"]}
        self.assertEqual(perf_by_id["00999A"]["basis"], "unadjusted_price_return")
        self.assertEqual(perf_by_id["00999A"]["total_return_unavailable_reason"], "missing_cash_distribution")
        self.assertEqual(perf_by_id["00999A"]["dividend_data_status"], "資料待補")
        self.assertEqual(perf_by_id["0056"]["status"], "stale")

        # 00991A with total_w=inf must NEVER emit a similarity pair
        inf_pairs = [
            pair
            for pair in payload["similarity"]["pairs"]
            if "00991A" in (pair["left_etf_id"], pair["right_etf_id"])
        ]
        self.assertEqual(inf_pairs, [])

        # 3) Simultaneous calendar gap (>14d) AND raw price discontinuity (>35%) records BOTH reasons
        dual_bars = [
            ("2026-01-02", 100.0),
            ("2026-01-05", 100.0),
            ("2026-01-28", 25.0),
            ("2026-01-29", 25.5),
        ]
        dual_perf = _performance_payload(
            dual_bars,
            {},
            dividend_coverage_start="2025-01-01",
            dividend_coverage_end="2026-12-31",
        )
        self.assertTrue(dual_perf["discontinuity_detected"])
        self.assertEqual(
            dual_perf["discontinuity_reasons"],
            ["calendar_gap", "raw_price_discontinuity"],
        )


if __name__ == "__main__":
    unittest.main()
