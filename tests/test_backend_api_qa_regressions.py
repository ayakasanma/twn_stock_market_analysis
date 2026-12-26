from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
import warnings
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.config import Settings
from backend.database import Base
from backend.services.branch_overlay import get_stock_branch_overlay
from backend.services.data_loader import import_tpex_broker_csv_folder
from backend.services.db_migrations import register_sqlite_pragmas, run_migrations
from backend.services.derivatives_loader import derivative_snapshot
from backend.services.etf_holdings_loader import daily_etf_changes, etf_holdings_diff
from backend.services.intraday_feed import (
    IntradayFeedError,
    _date_from_source,
    clear_intraday_cache,
    fetch_intraday_chart,
    fetch_tpex_board,
)
from backend.services.key_branch_analyzer import analyze_stock_key_branches
from backend.services.pattern_detector import _call_ai_detect, detect_patterns
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.watchlist_store import add_watchlist_stock, import_watchlist, list_watchlist


def _make_memory_session() -> tuple[object, Session]:
    import backend.models  # noqa: F401

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    register_sqlite_pragmas(engine)
    Base.metadata.create_all(bind=engine)
    run_migrations(engine)
    return engine, sessionmaker(bind=engine)()


async def _asgi_request(
    asgi_app,
    method: str,
    path: str,
    query_string: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    body_chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers") or []:
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            body_chunks.append(message.get("body") or b"")

    await asgi_app(scope, receive, send)
    return status_code, resp_headers, b"".join(body_chunks)


class BackendApiQaRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_intraday_cache()

    def tearDown(self) -> None:
        clear_intraday_cache()

    def test_etf_holdings_diff_does_not_fabricate_liquidation_for_missing_or_invalid_as_of(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, is_active)
                    VALUES ('00981A', '主動測試A', 1), ('00991A', '主動測試B', 1)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                    VALUES
                      ('2026-12-23', '00981A', '2330', '台積電', 15.0, 100000, '2026-12-23'),
                      ('2026-12-24', '00981A', '2330', '台積電', 16.0, 120000, '2026-12-24'),
                      ('2026-12-23', '00991A', '8358', '金居', 8.0, 50000, '2026-12-23')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES
                      ('2026-12-24', '2330', 1000, 1010, 990, 1005, 30000),
                      ('2026-12-24', '8358', 80, 82, 79, 81, 5000)
                    """
                )
            )
            db.commit()

            # 00991A has no 2026-12-24 snapshot yet: must NOT mark 8358 as removed!
            missing_diff = etf_holdings_diff(db, "00991A", as_of="2026-12-24")
            self.assertEqual(missing_diff["items"], [])
            self.assertTrue(missing_diff["is_baseline"])
            self.assertEqual(missing_diff["changed_count"], 0)

            # Malformed as_of must NOT compare against prior snapshot via ASCII sort.
            bad_diff = etf_holdings_diff(db, "00981A", as_of="not-a-date")
            self.assertEqual(bad_diff["items"], [])
            self.assertIsNone(bad_diff["as_of"])

            # Staggered daily_etf_changes on 2026-12-24 must include only 00981A's real diff,
            # never a fabricated liquidation of 00991A.
            changes = daily_etf_changes(db, as_of="2026-12-24", only_active=True)
            self.assertEqual(changes["count"], 1)
            self.assertEqual(changes["items"][0]["etf_id"], "00981A")
            self.assertEqual(changes["items"][0]["status"], "increased")
        finally:
            db.close()
            engine.dispose()

    def test_derivative_snapshot_preserves_none_basis_and_excludes_null_volume_close(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES
                      ('2026-12-23', '2330', 1000, 1010, 995, 1000, 20000),
                      ('2026-12-24', '2330', 1200, 1200, 1200, 1200, NULL)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO convertible_bond_snapshot(
                      date, stock_id, bond_code, short_name, issue_amount, outstanding_amount, conversion_price
                    ) VALUES ('2026-12-24', '2330', '23301', '測試一', 1000, 800, 1000.0)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_futures_snapshot(
                      date, stock_id, contract, contract_month, settlement_price, last_price, volume, open_interest, spot_close, basis_pct
                    ) VALUES ('2026-12-24', '2330', 'CDF', '202701', 1005.0, 1006.0, 5000, 10000, NULL, NULL)
                    """
                )
            )
            db.commit()

            snap = derivative_snapshot(db, "2330")
            # Fallback close must use 1000 (positive volume), not 1200 (NULL volume).
            self.assertAlmostEqual(snap["convertible_bonds"][0]["conversion_value_index"], 100.0)
            # Missing basis_pct must stay None with impact="no_data", not 0.0 / "normal".
            self.assertIsNone(snap["interpretation"]["basis"]["value_pct"])
            self.assertEqual(snap["interpretation"]["basis"]["impact"], "no_data")
        finally:
            db.close()
            engine.dispose()

    def test_branch_overlay_empty_trades_emits_no_future_warning_and_handles_min_date(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-12-24', '2330', 1000, 1010, 995, 1005, 20000)
                    """
                )
            )
            db.commit()

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", FutureWarning)
                res = get_stock_branch_overlay(db, "2330", "9200", as_of=date(2026, 12, 24))
                self.assertEqual(res["count"], 1)
                self.assertEqual(res["net_series"][0]["net"], 0.0)
                future_warns = [w for w in caught if issubclass(w.category, FutureWarning)]
                self.assertEqual(future_warns, [])

            # Extreme early date must not raise OverflowError.
            early = get_stock_branch_overlay(db, "2330", "9200", as_of=date(1, 1, 1))
            self.assertEqual(early["count"], 0)
        finally:
            db.close()
            engine.dispose()

    def test_empty_key_branches_schema_consistency(self):
        engine, db = _make_memory_session()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-12-24', '2330', 1000, 1010, 995, 1005, 20000)
                    """
                )
            )
            db.commit()

            kb = analyze_stock_key_branches(db, "2330", as_of=date(2026, 12, 24))
            self.assertEqual(kb["key_branch_count"], 0)
            self.assertEqual(kb["next_day_flip_count"], 0)
            self.assertIn("recent_battle", kb)

            analysis = stock_analysis_payload(db, "2330")
            self.assertIn("recent_buying", analysis["key_branches"])
            self.assertIn("recent_selling", analysis["key_branches"])
            self.assertIn("recent_battle", analysis["key_branches"])
            self.assertEqual(analysis["key_branches"]["recent_battle"]["winner"], "insufficient")
        finally:
            db.close()
            engine.dispose()

    def test_watchlist_rejects_path_traversal_and_malformed_ids(self):
        engine, db = _make_memory_session()
        try:
            res_bad = add_watchlist_stock(db, "../../etc")
            self.assertFalse(res_bad["ok"])
            res_xss = add_watchlist_stock(db, "<script>alert(1)</script>")
            self.assertFalse(res_xss["ok"])
            res_ok = add_watchlist_stock(db, " 00981a ")
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["stock_id"], "00981A")

            imp = import_watchlist(db, ["2330", "../../etc", "bad id!", "8358"])
            self.assertEqual(imp["imported"], 2)
            ids = {row["stock_id"] for row in list_watchlist(db)}
            self.assertEqual(ids, {"00981A", "2330", "8358"})
        finally:
            db.close()
            engine.dispose()

    def test_tpex_folder_import_blocks_symlink_escape(self):
        engine, db = _make_memory_session()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                allowed = base / "allowed"
                outside = base / "outside"
                allowed.mkdir()
                outside.mkdir()
                secret_csv = outside / "20261224.csv"
                secret_csv.write_text(
                    "證券代號,券商名稱,價格,買進股數,賣出股數\n8358,元大,100,5000,1000\n",
                    encoding="utf-8",
                )
                link_csv = allowed / "20261224.csv"
                os.symlink(secret_csv, link_csv)

                res = import_tpex_broker_csv_folder(db, allowed, allowed_root=allowed)
                self.assertEqual(res["loaded_total"], 0)
                self.assertEqual(len(res["files"]), 1)
                self.assertIn("超出允許", res["files"][0]["skipped"])
        finally:
            db.close()
            engine.dispose()

    def test_pattern_detector_openai_v1_url_and_malformed_ai_items(self):
        bars = [
            {
                "date": f"2026-07-{i + 1:02d}",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000,
            }
            for i in range(10)
        ]
        fake_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "patterns": [
                                        "not-a-dict",
                                        {"pattern_id": "double_bottom", "confidence": "invalid-float", "anchors": "bad"},
                                        {"pattern_id": "double_top", "confidence": "NaN", "anchors": []},
                                        {"pattern_id": "ascending_triangle", "confidence": "Inf", "anchors": []},
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )
        with patch(
            "backend.services.pattern_detector.settings",
            Settings(gemini_api_key="", openai_api_key="sk-test", openai_api_base="https://api.openai.com"),
        ), patch("requests.post", return_value=fake_resp) as mocked_post:
            raw = _call_ai_detect(bars, "D")
            self.assertEqual(mocked_post.call_args.args[0], "https://api.openai.com/v1/chat/completions")
            self.assertEqual(len(raw), 4)

            result = detect_patterns(bars, tf="D", use_ai=True)
            ai_by_id = {p["pattern_id"]: p for p in result["patterns"] if p.get("source") == "ai"}
            self.assertEqual(set(ai_by_id), {"double_bottom", "double_top", "ascending_triangle"})
            self.assertEqual(ai_by_id["double_bottom"]["confidence"], 0.5)
            self.assertEqual(ai_by_id["double_bottom"]["anchors"], [])
            self.assertEqual(ai_by_id["double_top"]["confidence"], 0.5)
            self.assertEqual(ai_by_id["ascending_triangle"]["confidence"], 0.5)

    def test_intraday_feed_guards_overflow_timestamps_trailing_newlines_and_unexpected_errors(self):
        from backend.services.intraday_feed import (
            TPEX_ENDPOINTS,
            TWSE_ENDPOINTS,
            fetch_intraday_market_board,
            fetch_intraday_quotes,
            parse_requested_symbols,
        )

        with self.assertRaises(IntradayFeedError):
            _date_from_source("20260923\n", "2026-09-23")

        # Cross-exchange index keys must be rejected in parity with _worker.js.
        for bad_sym in ("otc_t00", "tse_o00"):
            with self.assertRaises(IntradayFeedError) as ctx_sym:
                parse_requested_symbols(bad_sym)
            self.assertEqual(ctx_sym.exception.status, 400)
            self.assertEqual(ctx_sym.exception.code, "invalid_symbol")
            with self.assertRaises(IntradayFeedError) as ctx_chart_sym:
                fetch_intraday_chart(bad_sym, use_cache=False)
            self.assertEqual(ctx_chart_sym.exception.status, 400)

        def overflow_yahoo(_url, _headers, _timeout, _max_bytes):
            return (
                {
                    "chart": {
                        "result": [
                            {
                                "meta": {
                                    "chartPreviousClose": 100.0,
                                    "regularMarketPrice": 102.0,
                                    "regularMarketTime": 10**20,
                                },
                                "timestamp": [0, None, 10**20, 1790125200],
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [100.0, 100.0, 100.0, 101.0],
                                            "high": [103.0, 103.0, 103.0, 102.0],
                                            "low": [99.0, 99.0, 99.0, 100.0],
                                            "close": [101.0, 101.0, 101.0, 102.0],
                                            "volume": [1000, 1000, 1000, 2000],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                },
                {},
            )

        body, _ = fetch_intraday_chart(
            "tse_2330",
            fetcher=overflow_yahoo,
            now_fn=lambda: datetime(2026, 9, 23, 2, 0, tzinfo=timezone.utc),
            use_cache=False,
        )
        self.assertEqual(len(body["points"]), 1)
        self.assertIsNone(body["market_time"])

        # Empty MIS quote responses must not be cached and must return Cache-Control: no-store.
        mis_calls = 0

        def empty_then_ok_mis(_url, _headers, _timeout, _max_bytes):
            nonlocal mis_calls
            mis_calls += 1
            if mis_calls == 1:
                return {"msgArray": []}, {}
            return {
                "msgArray": [
                    {"ex": "tse", "c": "2330", "n": "台積電", "y": "1000", "z": "1010", "d": "20260923", "t": "10:00:00"}
                ]
            }, {}

        empty_body, empty_cc = fetch_intraday_quotes(
            "tse_2330",
            fetcher=empty_then_ok_mis,
            now_fn=lambda: datetime(2026, 9, 23, 2, 0, tzinfo=timezone.utc),
            use_cache=True,
        )
        self.assertEqual(empty_body["count"], 0)
        self.assertEqual(empty_cc, "no-store")
        ok_body, ok_cc = fetch_intraday_quotes(
            "tse_2330",
            fetcher=empty_then_ok_mis,
            now_fn=lambda: datetime(2026, 9, 23, 2, 0, tzinfo=timezone.utc),
            use_cache=True,
        )
        self.assertEqual(ok_body["count"], 1)
        self.assertIn("max-age=", ok_cc)
        self.assertEqual(mis_calls, 2)

        # TWSE dailyAll with 0 valid 4-digit equities fails closed; degraded single-source board uses s-maxage=60.
        def degraded_board_fetcher(url, _headers, _timeout, _max_bytes):
            if url == TWSE_ENDPOINTS["dailyAll"]:
                return [{"Date": "1150923", "Code": "030001", "Name": "權證", "ClosingPrice": "2.0"}], {}
            if url == TWSE_ENDPOINTS["miIndex"]:
                return [], {}
            hdrs = {"last-modified": "Wed, 23 Sep 2026 06:02:15 GMT"}
            if url == TPEX_ENDPOINTS["gainers"]:
                return [{"Date": "20260923", "SecuritiesCompanyCode": "8358", "CompanyName": "金居", "ClosingPrice": "80", "Up": "4", "UpRatio": "5.26%"}], hdrs
            if url == TPEX_ENDPOINTS["decliners"]:
                return [{"Date": "20260923", "SecuritiesCompanyCode": "3081", "CompanyName": "聯亞", "ClosingPrice": "200", "Down": "-5", "DownRatio": "-2.44%"}], hdrs
            if url == TPEX_ENDPOINTS["active"]:
                return [{"Date": "20260923", "SecuritiesCompanyCode": "1815", "CompanyName": "富喬", "NumberOfThousandSharesTraded": "1000", "TradeAmount": "100000"}], hdrs
            raise IntradayFeedError("upstream_unavailable", 503)

        board_body, board_cc = fetch_intraday_market_board(
            fetcher=degraded_board_fetcher,
            now_fn=lambda: datetime(2026, 9, 23, 7, 0, tzinfo=timezone.utc),
            use_cache=False,
        )
        self.assertEqual(board_body["sources"]["twse"]["status"], "unavailable")
        self.assertEqual(board_body["sources"]["tpex"]["status"], "ok")
        self.assertEqual(board_cc, "public, max-age=30, s-maxage=60")

        def crash_fetcher(_url, _headers, _timeout, _max_bytes):
            raise RuntimeError("boom")

        with self.assertRaises(IntradayFeedError) as ctx_chart:
            fetch_intraday_chart("tse_2330", fetcher=crash_fetcher, use_cache=False)
        self.assertEqual(ctx_chart.exception.status, 503)

        with self.assertRaises(IntradayFeedError) as ctx_tpex:
            fetch_tpex_board(fetcher=crash_fetcher, use_cache=False)
        self.assertEqual(ctx_tpex.exception.status, 503)

    def test_fastapi_endpoints_reject_overflow_invalid_tf_inverted_dates_and_non_finite_floats(self):
        import backend.main as main_mod

        engine, db = _make_memory_session()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-12-24', '2330', 1000, 1010, 995, 1005, 20000)
                    """
                )
            )
            db.commit()

            def _override_db():
                try:
                    yield db
                finally:
                    pass

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                # 1. Invalid tf rejected with 400 instead of silently returning daily bars labeled tf=INVALID
                st, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/stocks/2330/kline", "tf=INVALID"))
                self.assertEqual(st, 400)
                st, _, _ = asyncio.run(_asgi_request(main_mod.app, "POST", "/api/stocks/2330/patterns", "tf=INVALID&use_ai=false"))
                self.assertEqual(st, 400)

                # 2. Inverted date ranges rejected with 400
                for method, path, qs in [
                    ("GET", "/api/stocks/2330/kline", "start=2026-12-25&end=2026-12-01"),
                    ("GET", "/api/backtest/strong-buy", "start=2026-12-25&end=2026-12-01"),
                    ("POST", "/api/data/load-institutional", "start=2026-12-25&end=2026-12-01"),
                    ("POST", "/api/data/load-kline", "stock_id=2330&start=2026-12-25&end=2026-12-01"),
                ]:
                    st, _, _ = asyncio.run(_asgi_request(main_mod.app, method, path, qs))
                    self.assertEqual(st, 400, msg=f"{method} {path}?{qs}")

                # 3. Overflow / unbounded ints & inf floats rejected with 422 (never 500)
                for path, qs in [
                    ("/api/branch/explore/9200", "days=999999"),
                    ("/api/branch/list", "limit=-1"),
                    ("/api/branch/list", "limit=99999999999999999999999"),
                    ("/api/screen/high-risk", "lookback=999999"),
                    ("/api/screen/pattern-rankings", "min_volume=inf"),
                    ("/api/valuation", "offset=99999999999999999999999"),
                    ("/api/valuation", "min_eps=nan"),
                    ("/api/valuation", "min_eps=inf"),
                    ("/api/themes/stocks", "offset=99999999999999999999999"),
                    ("/api/alerts/recent", "limit=99999999999999999999999"),
                    ("/api/etf/00981A/diff", "as_of=not-a-date"),
                    ("/api/etf/daily-changes", "as_of=not-a-date"),
                ]:
                    st, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", path, qs))
                    self.assertEqual(st, 422, msg=f"GET {path}?{qs}")

                # 4. Invalid load-real-eps source and invalid watchlist stock_id rejected with 400
                st, _, _ = asyncio.run(_asgi_request(main_mod.app, "POST", "/api/data/load-real-eps", "source=invalid"))
                self.assertEqual(st, 400)
                st, _, _ = asyncio.run(_asgi_request(main_mod.app, "POST", "/api/watchlist/add", "stock_id=../../etc"))
                self.assertEqual(st, 400)
                st, _, _ = asyncio.run(_asgi_request(main_mod.app, "POST", "/api/watchlist/remove", "stock_id="))
                self.assertEqual(st, 400)

                # 5. Extreme early date as_of=0001-01-01 must NOT 500
                for path, qs in [
                    ("/api/dashboard", "as_of=0001-01-01"),
                    ("/api/screen/triple-confirm", "as_of=0001-01-01"),
                    ("/api/screen/next-day-pressure", "as_of=0001-01-01"),
                    ("/api/screen/swing-main", "as_of=0001-01-01"),
                    ("/api/screen/key-branch", "as_of=0001-01-01"),
                    ("/api/branch/explore/9200", "as_of=0001-01-01"),
                    ("/api/stocks/2330/key-branches", "as_of=0001-01-01"),
                    ("/api/stocks/2330/branch-overlay", "securities_trader_id=9200&as_of=0001-01-01"),
                    ("/api/market/entry-signals", "as_of=0001-01-01&stock_ids=2330"),
                ]:
                    st, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", path, qs))
                    self.assertEqual(st, 200, msg=f"GET {path}?{qs}")
            finally:
                main_mod.app.dependency_overrides.clear()
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
