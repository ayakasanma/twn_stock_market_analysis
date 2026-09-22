from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.db_migrations import ensure_etf_tables
from backend.services.etf_holdings_loader import ETF_MASTER_MIN_ROWS, load_etf_list
from backend.services.etf_toolkit import (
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

    def _seed_two_etfs(self, *, days: int = 300, start: date = date(2025, 9, 1)) -> date:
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


if __name__ == "__main__":
    unittest.main()
