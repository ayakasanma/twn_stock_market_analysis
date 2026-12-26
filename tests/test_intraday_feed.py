from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from unittest.mock import patch

from backend.main import (
    api_intraday_chart,
    api_intraday_market_board,
    api_intraday_quotes,
    api_intraday_tpex_board,
    app,
)
from backend.services.intraday_feed import (
    IntradayFeedError,
    TPEX_ENDPOINTS,
    TWSE_ENDPOINTS,
    clear_intraday_cache,
    fetch_intraday_chart,
    fetch_intraday_market_board,
    fetch_intraday_quotes,
    fetch_tpex_board,
    normalize_mis_quote,
    parse_requested_symbols,
)

NOW_SESSION = datetime(2026, 9, 23, 2, 15, 0, tzinfo=timezone.utc)  # 10:15 Taipei
NOW_AFTER_HOURS = datetime(2026, 9, 23, 7, 0, 0, tzinfo=timezone.utc)  # 15:00 Taipei


def _sample_yahoo_payload(symbol: str = "2330.TW") -> dict:
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": symbol,
                        "chartPreviousClose": 1000.0,
                        "regularMarketPrice": 1020.0,
                        "regularMarketDayHigh": 1025.0,
                        "regularMarketDayLow": 1005.0,
                        "regularMarketVolume": 15_000_000,
                        "regularMarketTime": 1790127000,  # 2026-09-23 09:30 Taipei
                    },
                    "timestamp": [1790125200, 1790125500, 1790125800],
                    "indicators": {
                        "quote": [
                            {
                                "open": [1005.0, 1010.0, 1015.0],
                                "high": [1012.0, 1018.0, 1025.0],
                                "low": [1005.0, 1008.0, 1014.0],
                                "close": [1010.0, 1015.0, 1020.0],
                                "volume": [1_000_000, 2_000_000, 1_000_000],
                            }
                        ]
                    },
                }
            ]
        }
    }


def _sample_tpex_map(date_str: str = "20260923") -> dict[str, tuple[list[dict], dict[str, str]]]:
    hdrs = {"last-modified": "Wed, 23 Sep 2026 06:02:15 GMT"}
    return {
        TPEX_ENDPOINTS["gainers"]: (
            [
                {
                    "Date": date_str,
                    "SecuritiesCompanyCode": "8358",
                    "CompanyName": "金居",
                    "ClosingPrice": "82.50",
                    "Up": "4.50",
                    "UpRatio": "5.77%",
                }
            ],
            hdrs,
        ),
        TPEX_ENDPOINTS["decliners"]: (
            [
                {
                    "Date": date_str,
                    "SecuritiesCompanyCode": "3081",
                    "CompanyName": "聯亞",
                    "ClosingPrice": "268.00",
                    "Down": "-14.00",
                    "DownRatio": "-4.96%",
                }
            ],
            hdrs,
        ),
        TPEX_ENDPOINTS["active"]: (
            [
                {
                    "Date": date_str,
                    "SecuritiesCompanyCode": "1815",
                    "CompanyName": "富喬",
                    "NumberOfThousandSharesTraded": "32,320",
                    "TradeAmount": "3,927,376",
                }
            ],
            hdrs,
        ),
    }


def _sample_twse_map() -> dict[str, tuple[list[dict], dict[str, str]]]:
    return {
        TWSE_ENDPOINTS["dailyAll"]: (
            [
                {
                    "Date": "1150923",
                    "Code": "2330",
                    "Name": "台積電",
                    "TradeVolume": "30,000,000",
                    "TradeValue": "30,600,000,000",
                    "ClosingPrice": "1,020.00",
                    "Change": "+20.00",
                },
                {
                    "Date": "1150923",
                    "Code": "2603",
                    "Name": "長榮",
                    "TradeVolume": "15,000,000",
                    "TradeValue": "3,000,000,000",
                    "ClosingPrice": "200.00",
                    "Change": "-5.00",
                },
                {
                    "Date": "1150923",
                    "Code": "9999",
                    "Name": "漲停股",
                    "TradeVolume": "500,000",
                    "TradeValue": "55,000,000",
                    "ClosingPrice": "110.00",
                    "Change": "+10.00",
                },
                {
                    "Date": "1150923",
                    "Code": "030001",
                    "Name": "某權證",
                    "TradeVolume": "1,000,000",
                    "TradeValue": "2,000,000",
                    "ClosingPrice": "2.00",
                    "Change": "+0.50",
                },
            ],
            {},
        ),
        TWSE_ENDPOINTS["miIndex"]: (
            [
                {
                    "指數": "半導體類指數",
                    "收盤指數": "650.00",
                    "漲跌": "+",
                    "漲跌點數": "12.50",
                    "漲跌百分比": "1.96",
                },
                {
                    "指數": "航運類指數",
                    "收盤指數": "200.00",
                    "漲跌": "-",
                    "漲跌點數": "0.02",
                    "漲跌百分比": "--",
                },
                {
                    "指數": "未列白名單指數",
                    "收盤指數": "100.00",
                    "漲跌": "+",
                    "漲跌點數": "1.00",
                    "漲跌百分比": "1.00",
                },
            ],
            {},
        ),
    }


class IntradayFeedTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_intraday_cache()

    def tearDown(self) -> None:
        clear_intraday_cache()

    def test_parse_requested_symbols_validation_and_sorting(self) -> None:
        self.assertEqual(
            parse_requested_symbols("otc_8358, tse_2330, tse_00981a, tse_2330, tse_t00"),
            ["otc_8358", "tse_00981A", "tse_2330", "tse_t00"],
        )
        with self.assertRaises(IntradayFeedError) as ctx:
            parse_requested_symbols("tse_2330,invalid_sym")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "invalid_symbol")

        too_many = ",".join(f"tse_{1000 + i}" for i in range(41))
        with self.assertRaises(IntradayFeedError) as ctx2:
            parse_requested_symbols(too_many)
        self.assertEqual(ctx2.exception.status, 400)
        self.assertEqual(ctx2.exception.code, "too_many_symbols")

    def test_normalize_mis_quote_orderbook_indicative_and_limits(self) -> None:
        stock = normalize_mis_quote(
            {
                "ex": "tse",
                "c": "2330",
                "n": "台積電",
                "y": "1000.00",
                "z": "1100.00",
                "o": "1010.00",
                "h": "1100.00",
                "l": "1005.00",
                "u": "1100.00",
                "w": "900.00",
                "v": "25432",
                "tv": "12",
                "d": "20260923",
                "t": "10:15:00",
                "b": "1095.0_1090.0_",
                "g": "300_200_",
                "a": "1100.0_",
                "f": "500_",
            }
        )
        assert stock is not None
        self.assertEqual(stock["key"], "tse_2330")
        self.assertEqual(stock["market"], "twse")
        self.assertEqual(stock["limit_state"], "limit_up")
        self.assertEqual(stock["change"], 100.0)
        self.assertEqual(stock["change_pct"], 10.0)
        self.assertEqual(stock["bid_total_lots"], 500)
        self.assertEqual(stock["ask_total_lots"], 500)
        self.assertEqual(stock["bid_ratio_pct"], 50.0)
        self.assertEqual(stock["trade_date"], "2026-09-23")

        unmatched = normalize_mis_quote(
            {
                "ex": "otc",
                "c": "8358",
                "n": "金居",
                "y": "80.00",
                "z": "-",
                "b": "81.00_",
                "g": "50_",
                "a": "82.00_",
                "f": "30_",
                "d": "20260923",
                "t": "08:55:00",
            }
        )
        assert unmatched is not None
        self.assertIsNone(unmatched["price"])
        self.assertEqual(unmatched["indicative_price"], 81.5)
        self.assertEqual(unmatched["price_source"], "bid_ask_midpoint")
        self.assertEqual(unmatched["change"], 1.5)

        idx = normalize_mis_quote({"ex": "tse", "c": "t00", "n": "加權指數", "y": "22000", "z": "22200"})
        assert idx is not None
        self.assertTrue(idx["is_index"])
        self.assertEqual(idx["bids"], [])
        self.assertIsNone(idx["limit_up"])

    def test_fetch_intraday_quotes_caches_and_falls_back_to_yahoo(self) -> None:
        calls: list[str] = []

        def mis_ok(url: str, headers: dict, timeout: float, max_bytes: int):
            calls.append(url)
            return (
                {
                    "msgArray": [
                        {"ex": "tse", "c": "2330", "n": "台積電", "y": "1000", "z": "1020", "v": "10000", "d": "20260923", "t": "10:15:00"}
                    ]
                },
                {},
            )

        body1, cc1 = fetch_intraday_quotes("tse_2330", fetcher=mis_ok, now_fn=lambda: NOW_SESSION)
        body2, cc2 = fetch_intraday_quotes("tse_2330", fetcher=mis_ok, now_fn=lambda: NOW_SESSION)
        self.assertEqual(body1["count"], 1)
        self.assertEqual(body2["count"], 1)
        self.assertIn("s-maxage=15", cc1)
        self.assertEqual(cc1, cc2)
        self.assertEqual(len(calls), 1)

        clear_intraday_cache()

        def mis_fail_yahoo_ok(url: str, headers: dict, timeout: float, max_bytes: int):
            if "mis.twse.com.tw" in url:
                raise IntradayFeedError("upstream_unavailable", 503)
            return _sample_yahoo_payload("2330.TW"), {}

        fb_body, _ = fetch_intraday_quotes("tse_2330", fetcher=mis_fail_yahoo_ok, now_fn=lambda: NOW_SESSION)
        self.assertTrue(fb_body["fallback"])
        self.assertEqual(fb_body["source"], "Yahoo Finance")
        self.assertEqual(fb_body["quotes"]["tse_2330"]["price"], 1020.0)
        self.assertEqual(fb_body["quotes"]["tse_2330"]["price_source"], "yahoo_fallback")

    def test_fetch_intraday_chart_computes_vwap_and_rejects_otc_index(self) -> None:
        def yahoo_fetcher(url: str, headers: dict, timeout: float, max_bytes: int):
            self.assertIn("2330.TW", url)
            return _sample_yahoo_payload("2330.TW"), {}

        body, cc = fetch_intraday_chart("tse_2330", fetcher=yahoo_fetcher, now_fn=lambda: NOW_AFTER_HOURS)
        self.assertIn("s-maxage=600", cc)
        self.assertEqual(len(body["points"]), 3)
        # (1010*1M + 1015*2M + 1020*1M) / 4M = 1015.0
        self.assertEqual(body["vwap"], 1015.0)
        self.assertEqual(body["day_volume_lots"], 15000)

        with self.assertRaises(IntradayFeedError) as ctx:
            fetch_intraday_chart("otc_o00", fetcher=yahoo_fetcher, now_fn=lambda: NOW_AFTER_HOURS)
        self.assertEqual(ctx.exception.status, 400)

    def test_fetch_intraday_market_board_fail_soft_and_sector_fallback(self) -> None:
        twse_map = _sample_twse_map()

        def twse_only_fetcher(url: str, headers: dict, timeout: float, max_bytes: int):
            if url in twse_map:
                return twse_map[url]
            raise IntradayFeedError("upstream_unavailable", 503)

        body, _ = fetch_intraday_market_board(fetcher=twse_only_fetcher, now_fn=lambda: NOW_AFTER_HOURS)
        self.assertEqual(body["sources"]["twse"]["status"], "ok")
        self.assertEqual(body["sources"]["tpex"]["status"], "unavailable")
        self.assertEqual(body["breadth"]["total_equities"], 3)
        self.assertEqual(body["breadth"]["advancers"], 2)
        self.assertEqual(body["breadth"]["decliners"], 1)
        self.assertEqual(body["breadth"]["limit_up"], 1)
        # Sectors parsed + "--" pct computed for 航運
        self.assertEqual(len(body["sectors"]), 2)
        self.assertEqual(body["sectors"][0]["name"], "半導體")
        self.assertEqual(body["sectors"][1]["name"], "航運")
        self.assertEqual(body["sectors"][1]["change_pct"], -0.01)

    def test_fetch_tpex_board_legacy_schema_has_no_market_field(self) -> None:
        tpex_map = _sample_tpex_map("20260923")

        def tpex_fetcher(url: str, headers: dict, timeout: float, max_bytes: int):
            return tpex_map[url]

        body, _ = fetch_tpex_board(fetcher=tpex_fetcher, now_fn=lambda: NOW_AFTER_HOURS)
        self.assertEqual(body["as_of"], "2026-09-23")
        self.assertNotIn("market", body["rankings"]["gainers"][0])
        self.assertEqual(body["rankings"]["gainers"][0]["stock_id"], "8358")

    def test_fastapi_intraday_routes_status_and_headers(self) -> None:
        registered = {getattr(r, "path", None) for r in app.routes}
        for path in ("/intraday/quotes", "/intraday/chart", "/intraday/market-board", "/intraday/tpex-board"):
            self.assertIn(path, registered)

        resp_bad = api_intraday_quotes(symbols="bad!!")
        self.assertEqual(resp_bad.status_code, 400)
        self.assertEqual(resp_bad.headers.get("cache-control"), "no-store")
        self.assertEqual(json.loads(resp_bad.body)["code"], "invalid_symbol")

        resp_bad_chart = api_intraday_chart(symbol="otc_o00")
        self.assertEqual(resp_bad_chart.status_code, 400)

        with patch(
            "backend.main.fetch_intraday_quotes",
            return_value=(
                {"source": "TWSE/TPEx MIS", "count": 1, "quotes": {"tse_2330": {"price": 1020}}},
                "public, max-age=10, s-maxage=15",
            ),
        ):
            resp_ok = api_intraday_quotes(symbols="tse_2330")
            self.assertEqual(resp_ok.status_code, 200)
            self.assertEqual(resp_ok.headers.get("x-content-type-options"), "nosniff")
            self.assertIn("s-maxage=15", resp_ok.headers.get("cache-control", ""))

        with patch(
            "backend.main.fetch_intraday_market_board",
            side_effect=IntradayFeedError("upstream_unavailable", 503),
        ):
            resp_503 = api_intraday_market_board()
            self.assertEqual(resp_503.status_code, 503)
            self.assertEqual(json.loads(resp_503.body)["status"], "unavailable")

        with patch(
            "backend.main.fetch_tpex_board",
            return_value=({"source": "TPEx OpenAPI", "as_of": "2026-09-23", "rankings": {}}, "public, max-age=60, s-maxage=600"),
        ):
            resp_tpex = api_intraday_tpex_board()
            self.assertEqual(resp_tpex.status_code, 200)
            self.assertIn("s-maxage=600", resp_tpex.headers.get("cache-control", ""))


if __name__ == "__main__":
    unittest.main()
