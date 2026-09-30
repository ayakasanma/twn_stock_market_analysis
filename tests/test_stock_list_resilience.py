import unittest
from datetime import date
from unittest.mock import Mock, patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.public_data_loader import (
    _invalidate_refreshed_screens,
    load_twse_public_data,
    reconcile_stock_kline_from_official,
)
from backend.services.sinotrade_market_loader import (
    _fetch_stock_list_rows,
    bootstrap_free_data,
    load_stock_list_free,
)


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
        self.assertEqual(load_stock_list_free(Mock(), minimum_stock_count=1)["loaded"], 2)
        self.assertEqual({r["type"] for r in upsert.call_args.args[2]}, {"twse", "tpex"})

    @patch("backend.services.sinotrade_market_loader.upsert_many")
    @patch("backend.services.sinotrade_market_loader._fetch_stock_list_rows")
    def test_combined_truncated_universe_is_rejected_before_write(self, fetch, upsert):
        fetch.side_effect = [[{"公司代號": "2330"}], [{"SecuritiesCompanyCode": "8358"}]]
        result = load_stock_list_free(Mock(), minimum_stock_count=3)
        self.assertEqual(result["error"], "official stock universe is incomplete")
        self.assertEqual(result["twse_tpex_total"], 2)
        upsert.assert_not_called()

    @patch("backend.services.sinotrade_market_loader.upsert_many")
    @patch("backend.services.sinotrade_market_loader._fetch_stock_list_rows")
    def test_default_production_gate_rejects_truncated_http_200_lists(self, fetch, upsert):
        fetch.side_effect = [[{"公司代號": "2330"}], [{"SecuritiesCompanyCode": "8358"}]]
        result = load_stock_list_free(Mock())
        self.assertEqual(result["required_stock_count"], 1800)
        self.assertEqual(result["loaded"], 0)
        upsert.assert_not_called()

    @patch("backend.services.sinotrade_market_loader.upsert_many")
    @patch("backend.services.sinotrade_market_loader._fetch_stock_list_rows")
    def test_universe_gate_counts_unique_stock_ids_not_response_rows(self, fetch, upsert):
        fetch.side_effect = [[{"公司代號": "2330"}] * 1800, [{"SecuritiesCompanyCode": "8358"}]]
        result = load_stock_list_free(Mock())
        self.assertEqual(result["twse_tpex_total"], 2)
        upsert.assert_not_called()


class RefreshCacheSafetyTests(unittest.TestCase):
    @staticmethod
    def _candle(as_of):
        return {
            "date": as_of, "stock_id": "8358", "open": 31.0, "high": 32.0,
            "low": 30.0, "close": 31.5, "volume": 1000,
        }

    def test_inclusive_window_and_exact_fallback_preserve_unrelated_dates(self):
        engine = create_engine("sqlite:///:memory:")
        try:
            with Session(engine) as db:
                db.execute(text("CREATE TABLE screen_result_cache (as_of TEXT PRIMARY KEY)"))
                for day in range(20, 26):
                    db.execute(
                        text("INSERT INTO screen_result_cache(as_of) VALUES (:d)"),
                        {"d": date(2026, 9, day).isoformat()},
                    )
                db.commit()
                _invalidate_refreshed_screens(
                    db, date(2026, 9, 22), date(2026, 9, 24),
                    [date(2026, 9, 20), date(2026, 9, 23), date(2026, 9, 20)],
                )
                remaining = db.execute(
                    text("SELECT as_of FROM screen_result_cache ORDER BY as_of")
                ).scalars().all()
                self.assertEqual(remaining, ["2026-09-21", "2026-09-25"])
        finally:
            engine.dispose()

    def test_tpex_only_fallback_is_invalidated_before_indicator_failure(self):
        target, fallback = date(2026, 9, 24), date(2026, 9, 23)
        events = []
        with patch("backend.services.public_data_loader._fetch_twse_day_bundle", return_value=(target, [], [])), \
             patch("backend.services.public_data_loader._fetch_tpex_daily_ohlcv_range", return_value=[self._candle(fallback)]), \
             patch("backend.services.public_data_loader._fetch_tpex_current_ohlcv", return_value=[]), \
             patch("backend.services.screen_cache.invalidate_range", side_effect=lambda *args: events.append("range")) as window, \
             patch("backend.services.screen_cache.invalidate_as_of", side_effect=lambda *args, **kwargs: events.append("fallback")) as exact, \
             patch("backend.services.public_data_loader._recompute_kline_indicators", side_effect=RuntimeError("indicator failed")):
            db = Mock()
            with self.assertRaisesRegex(RuntimeError, "indicator failed"):
                load_twse_public_data(db, target, target, max_workers=1)
            window.assert_called_once_with(db, target, target)
            exact.assert_called_once_with(db, as_of=fallback)
        self.assertEqual(events, ["range", "fallback"])

    def test_cache_invalidation_failure_propagates_and_stops_recompute(self):
        target = date(2026, 9, 24)
        with patch("backend.services.public_data_loader._fetch_twse_day_bundle", return_value=(target, [], [])), \
             patch("backend.services.public_data_loader._fetch_tpex_daily_ohlcv_range", return_value=[self._candle(target)]), \
             patch("backend.services.public_data_loader._fetch_tpex_current_ohlcv", return_value=[]), \
             patch("backend.services.screen_cache.invalidate_range", side_effect=RuntimeError("cache failed")), \
             patch("backend.services.public_data_loader._recompute_kline_indicators") as recompute:
            with self.assertRaisesRegex(RuntimeError, "cache failed"):
                load_twse_public_data(Mock(), target, target, max_workers=1)
            recompute.assert_not_called()

    def test_single_stock_fallback_invalidates_exact_written_date(self):
        target, fallback = date(2026, 9, 24), date(2026, 9, 23)
        db = Mock()
        db.execute.return_value.fetchone.return_value = ("tpex",)
        with patch("backend.services.public_data_loader._fetch_tpex_daily_ohlcv_range", return_value=[self._candle(fallback)]), \
             patch("backend.services.screen_cache.invalidate_range") as window, \
             patch("backend.services.screen_cache.invalidate_as_of") as exact, \
             patch("backend.services.public_data_loader._recompute_kline_indicators", return_value=1):
            result = reconcile_stock_kline_from_official(db, "8358", target, target)
        self.assertEqual(result["updated"], 1)
        window.assert_called_once_with(db, target, target)
        exact.assert_called_once_with(db, as_of=fallback)

    def test_bootstrap_does_not_suppress_overlap_invalidation_failure(self):
        target = date(2026, 9, 24)
        db = Mock()
        db.execute.return_value.fetchall.return_value = [("8358",)]
        db.execute.return_value.fetchone.return_value = (target,)
        with patch("backend.services.sinotrade_market_loader.load_stock_list_free", return_value={"loaded": 1800}), \
             patch("backend.services.sinotrade_market_loader.load_sinotrade_kline", return_value={}), \
             patch("backend.services.public_data_loader.load_twse_public_data", return_value={}), \
             patch("backend.services.sinotrade_market_loader.load_real_eps_sinotrade", return_value={}), \
             patch("backend.services.valuation_engine.build_monthly_pe", return_value={}), \
             patch("backend.services.valuation_engine.rebuild_valuation_snapshot", return_value={}), \
             patch("backend.services.screen_cache.invalidate_range", side_effect=RuntimeError("cache failed")) as window:
            with self.assertRaisesRegex(RuntimeError, "cache failed"):
                bootstrap_free_data(db)
        window.assert_called_once_with(db, date(2026, 8, 20), target)
