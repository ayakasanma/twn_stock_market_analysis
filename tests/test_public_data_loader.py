from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import Mock, patch

from backend.services.public_data_loader import (
    _fetch_tpex_current_ohlcv,
    _parse_tpex_close_quote_rows,
    _parse_tpex_exact_date_payload,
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


if __name__ == "__main__":
    unittest.main()
