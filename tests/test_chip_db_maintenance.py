from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.services.derivatives_loader import (
    TAIFEX_DAILY_FUTURES_URL,
    TAIFEX_SSF_LIST_URL,
    load_stock_futures,
)
from backend.services.public_data_loader import (
    TDCC_CUSTODIAN_URLS,
    _fetch_tdcc_custodian_csv,
    _parse_tdcc_custodian_csv,
)
from backend.services.refresh_pipeline import refresh_custodian_data


def _make_memory_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE stock_basic (
                    stock_id TEXT PRIMARY KEY,
                    name TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE kline_technical (
                    stock_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    close REAL,
                    volume INTEGER,
                    PRIMARY KEY (stock_id, date)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE custodian_shareholders (
                    date TEXT NOT NULL,
                    stock_id TEXT NOT NULL,
                    holding_shares_level TEXT NOT NULL,
                    people INTEGER,
                    unit INTEGER,
                    percent REAL,
                    PRIMARY KEY (date, stock_id, holding_shares_level)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE stock_futures_snapshot (
                    date TEXT NOT NULL,
                    stock_id TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    contract_month TEXT NOT NULL,
                    settlement_price REAL,
                    last_price REAL,
                    volume INTEGER,
                    open_interest INTEGER,
                    spot_close REAL,
                    basis_pct REAL,
                    updated_at TEXT,
                    PRIMARY KEY (date, contract, contract_month)
                )
                """
            )
        )
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, Session()


class TdccCustodianLoaderTests(unittest.TestCase):
    SAMPLE_CSV = (
        "\ufeff資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\r\n"
        "20261231,2330  ,15,1473,21816970929,84.13\r\n"
        "20261231,2330  ,17,3370185,25932364970,100.00\r\n"
    )

    def test_primary_url_is_opendata_and_fallback_is_smart(self):
        self.assertEqual(
            TDCC_CUSTODIAN_URLS[0],
            "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5",
        )
        self.assertEqual(
            TDCC_CUSTODIAN_URLS[1],
            "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5",
        )

    def test_parse_tdcc_csv_handles_bom_and_whitespace(self):
        rows = _parse_tdcc_custodian_csv(self.SAMPLE_CSV)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], date(2026, 12, 31))
        self.assertEqual(rows[0]["stock_id"], "2330")
        self.assertEqual(rows[0]["level"], "15")
        self.assertEqual(rows[0]["people"], 1473)
        self.assertAlmostEqual(rows[0]["percent"], 84.13)
        self.assertEqual(_parse_tdcc_custodian_csv("<html>blocked</html>"), [])

    def test_fetch_tdcc_uses_primary_opendata_first(self):
        resp = MagicMock()
        resp.text = self.SAMPLE_CSV
        resp.raise_for_status.return_value = None
        with patch("backend.services.public_data_loader.requests.get", return_value=resp) as get_mock:
            rows = _fetch_tdcc_custodian_csv()
        self.assertEqual(len(rows), 2)
        self.assertEqual(get_mock.call_count, 1)
        self.assertEqual(get_mock.call_args.args[0], TDCC_CUSTODIAN_URLS[0])

    def test_fetch_tdcc_falls_back_when_primary_fails_or_is_empty(self):
        good_resp = MagicMock()
        good_resp.text = self.SAMPLE_CSV
        good_resp.raise_for_status.return_value = None

        def fake_get(url, **kwargs):
            if url == TDCC_CUSTODIAN_URLS[0]:
                raise requests.ConnectionError("primary unreachable")
            return good_resp

        with patch("backend.services.public_data_loader.requests.get", side_effect=fake_get) as get_mock:
            rows = _fetch_tdcc_custodian_csv()
        self.assertEqual(len(rows), 2)
        self.assertEqual(get_mock.call_count, 2)
        self.assertEqual(get_mock.call_args_list[1].args[0], TDCC_CUSTODIAN_URLS[1])

    def test_fetch_tdcc_retries_ssl_error_with_verify_false(self):
        good_resp = MagicMock()
        good_resp.text = self.SAMPLE_CSV
        good_resp.raise_for_status.return_value = None
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs.get("verify")))
            if kwargs.get("verify", True):
                raise requests.exceptions.SSLError("cert chain")
            return good_resp

        with patch("backend.services.public_data_loader.requests.get", side_effect=fake_get):
            rows = _fetch_tdcc_custodian_csv()
        self.assertEqual(len(rows), 2)
        self.assertEqual(calls, [(TDCC_CUSTODIAN_URLS[0], True), (TDCC_CUSTODIAN_URLS[0], False)])

    def test_refresh_custodian_data_preserves_weekly_load_if_portal_history_fails(self):
        engine, db = _make_memory_db()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name) VALUES('2330', '台積電')"))
            db.execute(
                text("INSERT INTO kline_technical(stock_id, date, close, volume) VALUES('2330', '2026-12-31', 1000.0, 50000)")
            )
            db.commit()

            with patch(
                "backend.services.refresh_pipeline.load_custodian_tdcc",
                return_value={"upserted": 17, "stocks": 1, "dates": ["2026-12-31"]},
            ), patch(
                "backend.services.refresh_pipeline.load_custodian_tdcc_history",
                side_effect=RuntimeError("portal unreachable"),
            ):
                res = refresh_custodian_data(db)

            self.assertEqual(res["status"], "tdcc_latest")
            self.assertEqual(res["upserted"], 17)
            self.assertEqual(res["history_backfill"]["status"], "failed")
            self.assertIn("portal unreachable", res["history_backfill"]["error"])
        finally:
            db.close()
            engine.dispose()

    def test_deploy_workflow_tdcc_gate_prefers_opendata_with_smart_fallback(self):
        root = Path(__file__).resolve().parents[1]
        body = (root / ".github" / "workflows" / "deploy-cloudflare-pages.yml").read_text(encoding="utf-8")
        self.assertIn("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5", body)
        self.assertIn("https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5", body)
        self.assertLess(
            body.index("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"),
            body.index("https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"),
        )


class StockFuturesFinMindFallbackTests(unittest.TestCase):
    def _seed_db(self, db, *, prior_futures_date: str = "2026-12-30"):
        db.execute(text("INSERT INTO stock_basic(stock_id, name) VALUES('2330', '台積電'), ('2317', '鴻海')"))
        db.execute(
            text(
                """
                INSERT INTO kline_technical(stock_id, date, close, volume)
                VALUES
                  ('2330', '2026-12-30', 2140.0, 40000),
                  ('2330', '2026-12-31', 2150.0, 42000),
                  ('2317', '2026-12-31', 225.0, 50000)
                """
            )
        )
        db.execute(
            text(
                """
                INSERT INTO stock_futures_snapshot(
                  date, stock_id, contract, contract_month, settlement_price, last_price,
                  volume, open_interest, spot_close, basis_pct, updated_at
                ) VALUES
                  (:d, '2330', 'CDF', '202701', 2145.0, 2145.0, 5000, 20000, 2140.0, 0.23, '2026-12-30T10:00:00'),
                  (:d, '2330', 'QFF', '202701', 2145.0, 2145.0, 500, 2000, 2140.0, 0.23, '2026-12-30T10:00:00'),
                  (:d, '2317', 'DHF', '202701', 226.0, 226.0, 3000, 10000, 225.0, 0.44, '2026-12-30T10:00:00')
                """
            ),
            {"d": prior_futures_date},
        )
        db.commit()

    def test_falls_back_to_finmind_when_taifex_returns_403(self):
        engine, db = _make_memory_db()
        try:
            self._seed_db(db, prior_futures_date="2026-12-30")

            def fake_finmind(contract, start_date, *, token=""):
                if contract == "CDF":
                    return (
                        [
                            {
                                "date": "2026-12-31",
                                "futures_id": "CDF",
                                "contract_date": "202701",
                                "close": 2153.0,
                                "settlement_price": 2153.0,
                                "volume": 4940,
                                "open_interest": 24150,
                                "trading_session": "position",
                            },
                            {
                                "date": "2026-12-31",
                                "futures_id": "CDF",
                                "contract_date": "202701",
                                "close": 2143.0,
                                "settlement_price": 0.0,
                                "volume": 1882,
                                "open_interest": 0,
                                "trading_session": "after_market",
                            },
                            {
                                "date": "2026-12-31",
                                "futures_id": "CDF",
                                "contract_date": "202701/202702",
                                "close": 9.0,
                                "settlement_price": 9.0,
                                "volume": 10,
                                "open_interest": 0,
                                "trading_session": "position",
                            },
                        ],
                        False,
                    )
                if contract == "DHF":
                    return (
                        [
                            {
                                "date": "2026-12-31",
                                "futures_id": "DHF",
                                "contract_date": "202701",
                                "close": 0.0,
                                "settlement_price": 227.5,
                                "volume": 0,
                                "open_interest": 4,
                                "trading_session": "position",
                            }
                        ],
                        False,
                    )
                return [], False

            with patch(
                "backend.services.derivatives_loader._get_json",
                side_effect=requests.HTTPError("403 Client Error: Forbidden for url: " + TAIFEX_SSF_LIST_URL),
            ), patch(
                "backend.services.derivatives_loader._fetch_finmind_futures_daily",
                side_effect=fake_finmind,
            ) as fm_mock:
                result = load_stock_futures(db)

            self.assertEqual(result["source"], "finmind_fallback")
            self.assertEqual(result["rows_upserted"], 2)
            self.assertEqual(result["stocks"], 2)
            self.assertEqual(result["dates"], ["2026-12-31"])
            # Primary contract per stock only (CDF, DHF), not secondary QFF
            called_contracts = {call.args[0] for call in fm_mock.call_args_list}
            self.assertEqual(called_contracts, {"CDF", "DHF"})

            dhf_row = db.execute(
                text(
                    """
                    SELECT settlement_price, last_price, spot_close, basis_pct
                    FROM stock_futures_snapshot
                    WHERE date='2026-12-31' AND contract='DHF' AND contract_month='202701'
                    """
                )
            ).fetchone()
            self.assertIsNotNone(dhf_row)
            self.assertAlmostEqual(dhf_row[0], 227.5)
            self.assertIsNone(dhf_row[1])  # close=0.0 normalized to None
            self.assertAlmostEqual(dhf_row[2], 225.0)
            self.assertAlmostEqual(dhf_row[3], (227.5 - 225.0) / 225.0 * 100.0, places=4)
        finally:
            db.close()
            engine.dispose()

    def test_finmind_fallback_skips_requests_when_already_current(self):
        engine, db = _make_memory_db()
        try:
            self._seed_db(db, prior_futures_date="2026-12-31")
            with patch(
                "backend.services.derivatives_loader._get_json",
                side_effect=requests.HTTPError("403 Forbidden"),
            ), patch(
                "backend.services.derivatives_loader._fetch_finmind_futures_daily"
            ) as fm_mock:
                result = load_stock_futures(db)

            self.assertEqual(result["source"], "finmind_cached_current")
            self.assertEqual(result["rows_upserted"], 0)
            self.assertEqual(result["dates"], ["2026-12-31"])
            fm_mock.assert_not_called()
        finally:
            db.close()
            engine.dispose()

    def test_finmind_fallback_fails_cleanly_on_empty_contract_catalog(self):
        engine, db = _make_memory_db()
        try:
            with patch(
                "backend.services.derivatives_loader._get_json",
                side_effect=requests.HTTPError("403 Forbidden"),
            ):
                with self.assertRaises(RuntimeError):
                    load_stock_futures(db)
        finally:
            db.close()
            engine.dispose()

    def test_taifex_primary_path_still_works_when_unblocked(self):
        engine, db = _make_memory_db()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name) VALUES('2330', '台積電')"))
            db.execute(
                text("INSERT INTO kline_technical(stock_id, date, close, volume) VALUES('2330', '2026-12-31', 2150.0, 42000)")
            )
            db.commit()

            def fake_get_json(url):
                if url == TAIFEX_SSF_LIST_URL:
                    return [{"Contract": "CDF", "StockCode": "2330"}]
                if url == TAIFEX_DAILY_FUTURES_URL:
                    return [
                        {
                            "Date": "20261231",
                            "Contract": "CDF",
                            "ContractMonth(Week)": "202701",
                            "TradingSession": "一般",
                            "SettlementPrice": "2153",
                            "Last": "2153",
                            "Volume": "4940",
                            "OpenInterest": "24150",
                        }
                    ]
                return []

            with patch("backend.services.derivatives_loader._get_json", side_effect=fake_get_json):
                result = load_stock_futures(db)

            self.assertEqual(result["source"], "taifex_openapi")
            self.assertEqual(result["rows_upserted"], 1)
            self.assertEqual(result["stocks"], 1)
            self.assertEqual(result["dates"], ["2026-12-31"])
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
