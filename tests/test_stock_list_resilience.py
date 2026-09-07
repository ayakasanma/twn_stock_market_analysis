import unittest
from unittest.mock import Mock, patch

import requests

from backend.services.sinotrade_market_loader import _fetch_stock_list_rows, load_stock_list_free


class StockListResilienceTests(unittest.TestCase):
    @patch("backend.services.sinotrade_market_loader.time.sleep")
    @patch("backend.services.sinotrade_market_loader.requests.get")
    def test_transient_failure_recovers_with_bounded_retry(self, get, sleep):
        response = Mock()
        response.json.return_value = [{"公司代號": "2330"}]
        get.side_effect = [requests.Timeout(), response]
        self.assertEqual(_fetch_stock_list_rows("https://example.test"), [{"公司代號": "2330"}])
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(1)

    @patch("backend.services.sinotrade_market_loader.time.sleep")
    @patch("backend.services.sinotrade_market_loader.requests.get")
    def test_invalid_payload_stops_after_three_attempts(self, get, sleep):
        get.return_value.json.return_value = [{"error": "unavailable"}]
        with self.assertRaises(ValueError):
            _fetch_stock_list_rows("https://example.test")
        self.assertEqual(get.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    @patch("backend.services.sinotrade_market_loader.upsert_many")
    @patch("backend.services.sinotrade_market_loader._fetch_stock_list_rows")
    def test_missing_exchange_never_writes_partial_stock_list(self, fetch, upsert):
        fetch.side_effect = [[{"公司代號": "2330"}], requests.Timeout()]
        result = load_stock_list_free(Mock())
        self.assertEqual(result["loaded"], 0)
        self.assertEqual(result["source_errors"], {"tpex": "Timeout"})
        upsert.assert_not_called()

    @patch("backend.services.sinotrade_market_loader.upsert_many", return_value=2)
    @patch("backend.services.sinotrade_market_loader._fetch_stock_list_rows")
    def test_both_exchanges_are_written_together(self, fetch, upsert):
        fetch.side_effect = [[{"公司代號": "2330"}], [{"SecuritiesCompanyCode": "8358"}]]
        self.assertEqual(load_stock_list_free(Mock())["loaded"], 2)
        self.assertEqual({r["type"] for r in upsert.call_args.args[2]}, {"twse", "tpex"})
