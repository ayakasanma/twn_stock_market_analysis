from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import Mock, patch

from backend.services.public_data_loader import (
    _fetch_tpex_current_ohlcv,
    _parse_tpex_close_quote_rows,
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

    @patch("backend.services.public_data_loader.time.sleep")
    @patch("backend.services.public_data_loader.requests.get")
    def test_current_feed_is_date_bounded_and_retries_transport_errors(self, get, sleep):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = [
            {
                "Date": "1150731",
                "SecuritiesCompanyCode": "8358",
                "Open": "31.50",
                "High": "32.00",
                "Low": "31.10",
                "Close": "31.80",
                "TradingShares": "1234000",
            }
        ]
        get.side_effect = [RuntimeError("temporary"), response]

        rows = _fetch_tpex_current_ohlcv(date(2026, 7, 31), date(2026, 7, 31))

        self.assertEqual([row["stock_id"] for row in rows], ["8358"])
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once()

        get.side_effect = None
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


if __name__ == "__main__":
    unittest.main()
