from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import Mock, patch

from backend.services.public_data_loader import (
    _fetch_tpex_current_ohlcv,
    _fetch_twse_institutional,
    _parse_tpex_close_quote_rows,
    _parse_tpex_exact_date_payload,
    _parse_twse_institutional_csv,
    _parse_twse_institutional_payload,
)


class TpexCloseQuoteTests(unittest.TestCase):
    def test_parser_keeps_only_four_digit_rows_and_converts_shares_to_lots(self):
        rows = _parse_tpex_close_quote_rows(
            [
                {
                    "Date": "1150731",
                    "SecuritiesCompanyCode": "8358",
                    "Open": "31.50",
                    "High": "32.00",
                    "Low": "31.10",
                    "Close": "31.80",
                    "TradingShares": "1,234,000",
                },
                {
                    "Date": "1150731",
                    "SecuritiesCompanyCode": "00679B",
                    "Open": "27.00",
                    "High": "27.10",
                    "Low": "26.90",
                    "Close": "27.05",
                    "TradingShares": "1000",
                },
                {"Date": "bad", "SecuritiesCompanyCode": "1234"},
            ]
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], date(2026, 7, 31))
        self.assertEqual(rows[0]["stock_id"], "8358")
        self.assertEqual(rows[0]["volume"], 1234)

    def test_exact_date_parser_requires_both_declared_dates(self):
        payload = {
            "stat": "ok",
            "date": "20260731",
            "tables": [
                {
                    "date": "115/07/31",
                    "data": [
                        ["8358", "金居", "31.80", "+0.30", "31.50", "32.00", "31.10", "1,234,000"],
                        ["00679B", "債券 ETF", "27.00", "0", "27.00", "27.10", "26.90", "1,000"],
                    ],
                }
            ],
        }

        rows = _parse_tpex_exact_date_payload(payload, date(2026, 7, 31))

        self.assertEqual([row["stock_id"] for row in rows], ["8358"])
        self.assertEqual(rows[0]["volume"], 1234)
        self.assertEqual(
            _parse_tpex_exact_date_payload(payload, date(2026, 7, 30)),
            [],
        )
        payload["tables"][0]["date"] = "115/07/30"
        self.assertEqual(
            _parse_tpex_exact_date_payload(payload, date(2026, 7, 31)),
            [],
        )

    @patch("backend.services.public_data_loader.requests.get")
    @patch("backend.services.public_data_loader.requests.post")
    def test_current_feed_prefers_official_exact_date_query(self, post, get):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "stat": "ok",
            "date": "20260731",
            "tables": [
                {
                    "date": "115/07/31",
                    "data": [
                        ["8358", "金居", "31.80", "+0.30", "31.50", "32.00", "31.10", "1,234,000"]
                    ],
                }
            ],
        }
        post.return_value = response

        rows = _fetch_tpex_current_ohlcv(date(2026, 7, 31), date(2026, 7, 31))

        self.assertEqual([row["stock_id"] for row in rows], ["8358"])
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"]["date"], "20260731")
        get.assert_not_called()

    @patch("backend.services.public_data_loader.time.sleep")
    @patch("backend.services.public_data_loader.requests.get")
    @patch("backend.services.public_data_loader.requests.post")
    def test_current_feed_falls_back_but_still_rejects_wrong_date(self, post, get, sleep):
        exact = Mock()
        exact.raise_for_status.return_value = None
        exact.json.return_value = {"stat": "ok", "date": "20260730", "tables": []}
        post.return_value = exact
        response = Mock()
        response.raise_for_status.return_value = None
        get.return_value = response
        response.json.return_value = [
            {
                "Date": "1150730",
                "SecuritiesCompanyCode": "8358",
                "Open": "31.00",
                "High": "31.50",
                "Low": "30.50",
                "Close": "31.20",
                "TradingShares": "1000000",
            }
        ]
        self.assertEqual(
            _fetch_tpex_current_ohlcv(date(2026, 7, 1), date(2026, 7, 31)),
            [],
        )
        self.assertEqual(post.call_count, 3)
        get.assert_called_once()
        self.assertEqual(sleep.call_count, 2)


class TwseInstitutionalTests(unittest.TestCase):
    @staticmethod
    def _row(stock_id: str = "2330") -> list[str]:
        row = ["0"] * 19
        row[0] = stock_id
        row[2], row[3] = "1,000", "200"
        row[5], row[6] = "300", "100"
        row[8], row[9] = "500", "250"
        row[12], row[13] = "80", "20"
        row[15], row[16] = "40", "10"
        return row

    def test_json_parser_requires_exact_declared_date(self):
        target = date(2026, 8, 7)
        payload = {"stat": "OK", "date": "20260807", "data": [self._row()]}

        parsed = _parse_twse_institutional_payload(payload, target)

        self.assertEqual(len(parsed), 4)
        self.assertEqual({row.stock_id for row in parsed}, {"2330"})
        payload["date"] = "20260806"
        self.assertEqual(_parse_twse_institutional_payload(payload, target), [])

    def test_csv_parser_requires_exact_roc_date(self):
        target = date(2026, 8, 7)
        header = [f"欄位{i}" for i in range(19)]
        raw = (
            "115年08月07日 三大法人買賣超日報\r\n"
            + ",".join(header)
            + "\r\n"
            + ",".join(self._row())
            + "\r\n"
        ).encode("cp950")

        self.assertEqual(len(_parse_twse_institutional_csv(raw, target)), 4)
        self.assertEqual(_parse_twse_institutional_csv(raw, date(2026, 8, 6)), [])

    @patch("backend.services.public_data_loader.requests.get")
    def test_fetch_falls_back_to_official_csv_when_json_is_unavailable(self, get):
        target = date(2026, 8, 7)
        json_response = Mock()
        json_response.raise_for_status.return_value = None
        json_response.json.return_value = {"stat": "很抱歉，沒有符合條件的資料!"}
        csv_response = Mock()
        csv_response.raise_for_status.return_value = None
        csv_response.content = (
            "115年08月07日 三大法人買賣超日報\r\n"
            + ",".join([f"欄位{i}" for i in range(19)])
            + "\r\n"
            + ",".join(self._row())
            + "\r\n"
        ).encode("cp950")
        get.side_effect = [json_response, csv_response]

        parsed = _fetch_twse_institutional(target)

        self.assertEqual(len(parsed), 4)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["params"]["response"], "json")
        self.assertEqual(get.call_args_list[1].kwargs["params"]["response"], "csv")


if __name__ == "__main__":
    unittest.main()
