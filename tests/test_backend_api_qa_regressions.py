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

    def test_api_etf_recommendations_limit_200_52_universe_and_top_holdings_scope(self):
        import backend.main as main_mod

        engine, db = _make_memory_session()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000)
                    """
                )
            )
            active_ids = [f"009{60 + i:02d}A" for i in range(22)]
            passive_ids = [f"005{i:02d}" for i in range(30)]
            all_etfs = [(eid, 1, 100_000_000.0) for eid in active_ids] + [
                (eid, 0, 500_000_000.0 - idx * 1_000_000.0) for idx, eid in enumerate(passive_ids)
            ]
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at)
                    VALUES (:eid, :nm, :nm, '元大', :ft, :act, 1, '2020-01-02', :units, '2026-06-30')
                    """
                ),
                [
                    {
                        "eid": eid,
                        "nm": f"{'主動' if act else ''}測試{eid}",
                        "ft": "主動式國內成分證券股票型ETF" if act else "國內成分證券股票型ETF",
                        "act": act,
                        "units": units,
                    }
                    for eid, act, units in all_etfs
                ],
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                    VALUES ('2026-06-30', :eid, '2330', '台積電', 12.0, 100000, '2026-06-30')
                    """
                ),
                [{"eid": eid} for eid, _, _ in all_etfs],
            )
            db.commit()

            def _override_db():
                try:
                    yield db
                finally:
                    pass

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                st_def, _, b_def = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/etf/recommendations"))
                self.assertEqual(st_def, 200)
                p_def = json.loads(b_def)
                self.assertEqual(len(p_def["items"]), 52)
                self.assertIn("score_breakdown", p_def["items"][0])

                st_200, _, b_200 = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/etf/recommendations", "limit=200"))
                self.assertEqual(st_200, 200)
                self.assertEqual(len(json.loads(b_200)["items"]), 52)

                st_500, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/etf/recommendations", "limit=500"))
                self.assertEqual(st_500, 200)

                for bad_qs in ("limit=0", "limit=501"):
                    st_bad, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/etf/recommendations", bad_qs))
                    self.assertEqual(st_bad, 422, msg=bad_qs)

                st_act, _, b_act = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/etf/top-holdings"))
                st_all, _, b_all = asyncio.run(
                    _asgi_request(main_mod.app, "GET", "/api/etf/top-holdings", "only_active=false")
                )
                self.assertEqual(st_act, 200)
                self.assertEqual(st_all, 200)
                self.assertEqual(json.loads(b_act)["items"][0]["etf_count"], 22)
                self.assertEqual(json.loads(b_all)["items"][0]["etf_count"], 52)
            finally:
                main_mod.app.dependency_overrides.clear()
        finally:
            db.close()
            engine.dispose()

    def test_api_etf_local_toolkit_jobs_success_fail_closed_rollback_and_validation(self):
        import time
        import backend.database as db_mod
        import backend.main as main_mod

        def _poll(job_id: str, timeout_s: float = 10.0) -> dict:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                st, _, body = asyncio.run(_asgi_request(main_mod.app, "GET", f"/api/jobs/{job_id}"))
                if st == 200:
                    job = json.loads(body)
                    if job.get("status") in {"completed", "failed"}:
                        return job
                time.sleep(0.03)
            self.fail(f"job {job_id} did not terminate")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "etf_jobs.db"
            engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            register_sqlite_pragmas(engine)
            import backend.models  # noqa: F401
            Base.metadata.create_all(bind=engine)
            run_migrations(engine)
            IsoSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
            seed = IsoSessionLocal()
            try:
                seed.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000)
                        """
                    )
                )
                seed.execute(
                    text(
                        """
                        INSERT INTO etf_basic(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, units_outstanding, updated_at)
                        VALUES ('00981A', '主動統一', '主動統一', '統一', '主動式國內成分證券股票型ETF', 1, 1, 100000, '2026-06-30'),
                               ('0050',   '元大台灣50', '元大台灣50', '元大', '國內成分證券股票型ETF', 0, 1, 500000, '2026-06-30')
                        """
                    )
                )
                seed.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                        VALUES ('2026-06-29', '00981A', '2330', '台積電', 10.0, 10000),
                               ('2026-06-30', '00981A', '2330', '台積電', 10.5, 12000)
                        """
                    )
                )
                seed.commit()
            finally:
                seed.close()

            try:
                # 1) Query validation -> 422 before creating a job.
                for route in ("/api/etf/ensure-history-job", "/api/etf/refresh-toolkit-job"):
                    for bad_qs in ("passive_limit=-1", "passive_limit=101", "max_workers=0", "as_of=not-a-date"):
                        st, _, _ = asyncio.run(_asgi_request(main_mod.app, "POST", route, bad_qs))
                        self.assertEqual(st, 422, msg=f"POST {route}?{bad_qs}")

                # 2) Success path on both routes.
                calls = {"price": 0, "div": 0}

                def ok_price(_sess, **kwargs):
                    calls["price"] += 1
                    self.assertEqual(kwargs["etf_ids"], ["00981A", "0050"])
                    self.assertEqual(kwargs["as_of"], date(2026, 6, 30))
                    return {"status": "success", "coverage_ok": True, "rows_upserted": 4}

                def ok_div(_sess, **kwargs):
                    calls["div"] += 1
                    return {"status": "success", "covered_etfs": 2, "tracked_etfs": 2}

                with patch.object(db_mod, "SessionLocal", IsoSessionLocal), patch.object(
                    main_mod,
                    "load_etf_holdings",
                    return_value={"etf_requested": 2, "etf_loaded": 2, "holdings_upserted": 2, "failed": []},
                ), patch.object(main_mod, "refresh_etf_price_history", side_effect=ok_price), patch.object(
                    main_mod, "load_etf_dividend_calendar", side_effect=ok_div
                ):
                    for route in ("/api/etf/ensure-history-job", "/api/etf/refresh-toolkit-job"):
                        st, _, body = asyncio.run(_asgi_request(main_mod.app, "POST", route))
                        self.assertEqual(st, 200)
                        job = _poll(json.loads(body)["job_id"])
                        self.assertEqual(job["status"], "completed", msg=f"{route}: {job}")
                        self.assertEqual(job["result"]["status"], "success")
                        self.assertEqual(job["result"]["errors"], [])
                self.assertEqual(calls, {"price": 2, "div": 2})

                # 3) include_toolkit=false skips toolkit sync cleanly.
                with patch.object(db_mod, "SessionLocal", IsoSessionLocal), patch.object(
                    main_mod,
                    "load_etf_holdings",
                    return_value={"etf_requested": 2, "etf_loaded": 2, "holdings_upserted": 2, "failed": []},
                ), patch.object(main_mod, "refresh_etf_price_history") as p_skip, patch.object(
                    main_mod, "load_etf_dividend_calendar"
                ) as d_skip:
                    st, _, body = asyncio.run(
                        _asgi_request(main_mod.app, "POST", "/api/etf/ensure-history-job", "include_toolkit=false")
                    )
                    self.assertEqual(st, 200)
                    job = _poll(json.loads(body)["job_id"])
                    self.assertEqual(job["status"], "completed")
                    p_skip.assert_not_called()
                    d_skip.assert_not_called()

                # 4) Fail-closed on exception in price_history: rollback happens, dividend stage still runs,
                #    job status == "failed", and diagnostic result is preserved.
                div_ran_after_err = [0]

                def crash_price(sess, **kwargs):
                    # Trigger a dirty write before failing so rollback is exercised genuinely.
                    sess.execute(text("SELECT 1"))
                    raise RuntimeError("price upstream timeout")

                def partial_div(_sess, **kwargs):
                    div_ran_after_err[0] += 1
                    return {"status": "success", "covered_etfs": 1, "tracked_etfs": 2}

                with patch.object(db_mod, "SessionLocal", IsoSessionLocal), patch.object(
                    main_mod, "refresh_etf_price_history", side_effect=crash_price
                ), patch.object(main_mod, "load_etf_dividend_calendar", side_effect=partial_div):
                    st, _, body = asyncio.run(_asgi_request(main_mod.app, "POST", "/api/etf/refresh-toolkit-job"))
                    self.assertEqual(st, 200)
                    job = _poll(json.loads(body)["job_id"])
                    self.assertEqual(job["status"], "failed")
                    self.assertEqual(div_ran_after_err[0], 1)
                    self.assertIn("price upstream timeout", str(job["error"]))
                    self.assertIn("1/2", str(job["error"]))
                    self.assertIsInstance(job["result"], dict)
                    self.assertEqual(job["result"]["status"], "failed")
                    self.assertEqual(len(job["result"]["errors"]), 2)
            finally:
                engine.dispose()

    def test_api_valuation_new_filters_sort_keys_whitespace_route_ordering_and_rebuild_as_of(self):
        from urllib.parse import urlencode
        import backend.main as main_mod

        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('2330', '台積電', '24', 'twse'),
                           ('2882', '國泰金', '金融保險業', 'twse')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000),
                           ('2026-06-30', '2882', 60, 61, 59, 60.5, 15000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id, industry, precise_group, hot_tags, updated_at)
                    VALUES ('2330', '半導體業', '晶圓代工', '["AI"]', '2026-06-30'),
                           ('2882', '金融保險業', '金控', '["高息"]', '2026-06-30')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(
                      stock_id, as_of, forecast_eps, forecast_method, forecast_confidence, ttm_eps,
                      annual_eps_est, current_close, tier, eps_grade, status, band_metric,
                      fair_price, upside_to_fair_pct, current_ps, peer_pe_percentile,
                      pb_ratio, dividend_yield, official_pe, market_cap_billion, revenue_avg_yoy,
                      latest_eps_quarter, eps_quarters_count, eps_source, has_consensus, has_catalyst,
                      quality_flags_json, pb_reference_json, updated_at
                    ) VALUES
                      ('2330', '2026-06-30', 55.0, 'consensus', 'high', 48.0, 55.0, 1005.0, '合理', 'S', 'ok_own_pe', 'pe',
                       1200.0, 19.4, 8.2, 55.0, 6.1, 1.8, 21.0, 26000.0, 25.4, '2026Q1', 20, 'mops', 1, 0, '[]', NULL, '2026-06-30'),
                      ('2882', '2026-06-30', 4.5, 'ttm', 'medium', 4.5, 4.5, 60.5, '便宜', 'B', 'ok_peer_pe', 'pe',
                       78.0, 28.93, 1.4, 30.0, 1.1, 4.8, 13.4, 890.0, 8.2, '2026Q1', 16, 'mops', 0, 1, '["short_history_peer_fallback"]', NULL, '2026-06-30')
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
                # 1) New filter params: industry (normalized + raw code '24'), precise_group, forecast_method, confidence.
                for params, expected_ids in [
                    ({"industry": "半導體業"}, ["2330"]),
                    ({"industry": "24"}, ["2330"]),
                    ({"precise_group": "晶圓代工"}, ["2330"]),
                    ({"forecast_method": "consensus"}, ["2330"]),
                    ({"confidence": "medium"}, ["2882"]),
                    # Whitespace-only filters must be normalized to None and ignored.
                    ({"industry": "   ", "precise_group": "  ", "forecast_method": " ", "confidence": "  "}, ["2330", "2882"]),
                ]:
                    st, _, body = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/valuation", urlencode(params)))
                    self.assertEqual(st, 200, msg=params)
                    ids = [row["stock_id"] for row in json.loads(body)["items"]]
                    self.assertEqual(ids, expected_ids, msg=f"params={params} got={ids}")

                # 2) All 9 new sort keys work without error and order correctly.
                for sort_key, expected_first in [
                    ("fair_price", "2330"),
                    ("upside_to_fair_pct", "2882"),
                    ("current_ps", "2330"),
                    ("pb_ratio", "2330"),
                    ("dividend_yield", "2882"),
                    ("official_pe", "2330"),
                    ("market_cap_billion", "2330"),
                    ("peer_pe_percentile", "2330"),
                    ("revenue_avg_yoy", "2330"),
                ]:
                    st, _, body = asyncio.run(
                        _asgi_request(main_mod.app, "GET", "/api/valuation", f"sort={sort_key}&direction=desc")
                    )
                    self.assertEqual(st, 200, msg=sort_key)
                    items = json.loads(body)["items"]
                    self.assertEqual(items[0]["stock_id"], expected_first, msg=f"sort={sort_key}")

                # 3) Validation guards preserved.
                for bad_qs in ("min_eps=nan", "min_eps=inf", "offset=100001", "limit=5001"):
                    st, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/valuation", bad_qs))
                    self.assertEqual(st, 422, msg=bad_qs)

                # 4) Sub-routes are NOT shadowed by /api/valuation/{stock_id}.
                st_di, _, b_di = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/valuation/detail-index"))
                self.assertEqual(st_di, 200)
                self.assertIn("items", json.loads(b_di))
                st_rq, _, b_rq = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/valuation/review-queue"))
                self.assertEqual(st_rq, 200)
                self.assertIn("items", json.loads(b_rq))

                # 5) POST /api/valuation/rebuild passes identical effective_as_of to both build_monthly_pe and rebuild_valuation_snapshot.
                with patch.object(main_mod, "build_monthly_pe", return_value={"rows_upserted": 1}) as m_pe, patch.object(
                    main_mod, "rebuild_valuation_snapshot", return_value={"updated": 1}
                ) as m_snap:
                    st_rb, _, _ = asyncio.run(
                        _asgi_request(main_mod.app, "POST", "/api/valuation/rebuild", "background=false")
                    )
                    self.assertEqual(st_rb, 200)
                    self.assertEqual(m_pe.call_args.kwargs["as_of"], date(2026, 6, 30))
                    self.assertEqual(m_snap.call_args.kwargs["as_of"], date(2026, 6, 30))
            finally:
                main_mod.app.dependency_overrides.clear()
        finally:
            db.close()
            engine.dispose()

    def test_stock_analysis_payload_valuation_as_of_alignment_and_unheld_etf_parity(self):
        from backend.services.etf_holdings_loader import empty_etf_exposure_payload
        from backend.services.valuation_engine import get_valuation

        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('8358', '金居', '電子零組件業', 'tpex'),
                           ('2330', '台積電', '半導體業', 'twse')
                    """
                )
            )
            # Suspended 8358 has latest bar on 2026-06-20 while valuation_snapshot.as_of is 2026-06-30.
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-06-20', '8358', 80, 82, 79, 81, 5000),
                           ('2026-06-25', '2330', 1000, 1010, 995, 1005, 30000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(
                      stock_id, as_of, forecast_eps, forecast_method, forecast_confidence, ttm_eps,
                      annual_eps_est, current_close, tier, eps_grade, status, band_metric,
                      fair_price, upside_to_fair_pct, current_ps, peer_pe_percentile,
                      pb_ratio, dividend_yield, official_pe, market_cap_billion, revenue_avg_yoy,
                      latest_eps_quarter, eps_quarters_count, eps_source, has_consensus, has_catalyst,
                      quality_flags_json, pb_reference_json, updated_at
                    ) VALUES (
                      '8358', '2026-06-30', 5.0, 'ttm', 'medium', 5.0,
                      5.0, 81.0, '合理', 'B', 'ok_own_pe', 'pe',
                      90.0, 11.11, 2.5, 45.0, 2.3, 3.2, 16.2, 200.0, 12.0,
                      '2026Q1', 16, 'mops', 0, 0, '[]', NULL, '2026-06-30'
                    )
                    """
                )
            )
            db.commit()

            direct_val = get_valuation(db, "8358")
            ana_live = stock_analysis_payload(db, "8358")
            ana_ctx = stock_analysis_payload(
                db,
                "8358",
                export_context={
                    "etf_exposure_by_stock": {},
                    "valuation_as_of_by_stock": {"8358": "2026-06-30"},
                },
            )
            # Top-level analysis as_of stays on bar date, while valuation aligns to snapshot as_of.
            self.assertEqual(ana_live["as_of"], "2026-06-20")
            self.assertEqual(ana_live["valuation"]["as_of"], "2026-06-30")
            self.assertEqual(ana_live["valuation"], direct_val)
            self.assertEqual(ana_ctx["valuation"], direct_val)
            json.dumps(ana_ctx, allow_nan=False)

            # Unheld stock with empty preloaded ETF map equals canonical empty_etf_exposure_payload.
            self.assertEqual(ana_ctx["etf"], empty_etf_exposure_payload("8358"))
            self.assertEqual(ana_ctx["etf"]["signal"], "none")
            self.assertEqual(ana_ctx["etf"]["exited_etf_count"], 0)
            self.assertEqual(ana_ctx["etf"]["recent_exits"], [])

            # Un-snapshotted stock falls back cleanly to its bar date (not wall-clock today).
            ana_2330 = stock_analysis_payload(db, "2330")
            self.assertEqual(ana_2330["as_of"], "2026-06-25")
            self.assertEqual(ana_2330["valuation"]["as_of"], "2026-06-25")
        finally:
            db.close()
            engine.dispose()

    def test_resolve_valuation_as_of_schema_guard_rollback_and_strict_iso_date(self):
        from sqlalchemy import event
        import backend.main as main_mod
        from backend.services.stock_analysis import _parse_strict_iso_date, _resolve_valuation_as_of

        # 1) _parse_strict_iso_date accepts ISO dates/timestamps and rejects trailing garbage.
        self.assertEqual(_parse_strict_iso_date("2026-07-01"), date(2026, 7, 1))
        self.assertEqual(_parse_strict_iso_date("2026-07-01T12:00:00"), date(2026, 7, 1))
        self.assertEqual(_parse_strict_iso_date("2026-07-01t12:00:00"), date(2026, 7, 1))
        self.assertEqual(_parse_strict_iso_date("2026-07-01 12:00:00"), date(2026, 7, 1))
        for bad_val in ("2026-07-01garbage", "2026-02-30", "２０２６-07-01", b"2026-07-01", True, None, ""):
            self.assertIsNone(_parse_strict_iso_date(bad_val), msg=f"bad_val={bad_val!r}")

        # 2) Missing valuation_snapshot table & legacy table missing as_of: zero failing SELECT issued.
        for ddl in (
            "CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)",
            "CREATE TABLE valuation_snapshot (stock_id TEXT PRIMARY KEY, tier TEXT)",
        ):
            min_engine = create_engine(
                "sqlite:///:memory:",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
            min_db = sessionmaker(bind=min_engine)()
            try:
                min_db.execute(text(ddl))
                min_db.commit()
                executed_sql: list[str] = []
                event.listen(
                    min_engine,
                    "before_cursor_execute",
                    lambda _conn, _cursor, stmt, *_a: executed_sql.append(str(stmt)),
                )
                resolved = _resolve_valuation_as_of(min_db, "2330", date(2026, 6, 20))
                self.assertEqual(resolved, date(2026, 6, 20))
                self.assertFalse(
                    any("SELECT as_of FROM valuation_snapshot" in s for s in executed_sql),
                    msg=f"Unexpected failing query executed: {executed_sql}",
                )
            finally:
                min_db.close()
                min_engine.dispose()

        # 3) Error-aborting session (PostgreSQL InFailedSqlTransaction simulation) MUST roll back.
        class _FakeAbortingSession:
            def __init__(self):
                self.aborted = False
                self.rollback_calls = 0

            def execute(self, *_args, **_kwargs):
                self.aborted = True
                raise RuntimeError("simulated DB failure")

            def rollback(self):
                self.rollback_calls += 1
                self.aborted = False

        fake_sess = _FakeAbortingSession()
        self.assertEqual(
            _resolve_valuation_as_of(fake_sess, "2330", date(2026, 6, 20)),
            date(2026, 6, 20),
        )
        self.assertEqual(fake_sess.rollback_calls, 1)
        self.assertFalse(fake_sess.aborted)

        # 4) _latest_valid_kline_date skips trailing-garbage date strings while accepting timestamps.
        k_engine, k_db = _make_memory_session()
        try:
            k_db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES
                      ('2026-07-05garbage',   '2330', 1000, 1010, 995, 1005, 10000),
                      ('2026-07-03T13:30:00', '2330', 1000, 1010, 995, 1005, 10000),
                      ('2026-07-01',          '2330', 1000, 1010, 995, 1005, 10000)
                    """
                )
            )
            k_db.commit()
            self.assertEqual(main_mod._latest_valid_kline_date(k_db), date(2026, 7, 3))
        finally:
            k_db.close()
            k_engine.dispose()

    def test_api_etf_toolkit_job_sanitizes_non_finite_result_and_rejects_contradictory_failed_price(self):
        import time
        import backend.database as db_mod
        import backend.main as main_mod

        def _poll(job_id: str, timeout_s: float = 10.0) -> tuple[int, dict]:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                st, _, body = asyncio.run(_asgi_request(main_mod.app, "GET", f"/api/jobs/{job_id}"))
                self.assertEqual(st, 200, msg=f"GET /api/jobs/{job_id} returned HTTP {st}")
                job = json.loads(body)
                if job.get("status") in {"completed", "failed"}:
                    return st, job
                time.sleep(0.03)
            self.fail(f"job {job_id} did not terminate")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "etf_nan_job.db"
            engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            register_sqlite_pragmas(engine)
            import backend.models  # noqa: F401
            Base.metadata.create_all(bind=engine)
            run_migrations(engine)
            IsoSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
            seed = IsoSessionLocal()
            try:
                seed.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000)
                        """
                    )
                )
                seed.execute(
                    text(
                        """
                        INSERT INTO etf_basic(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, units_outstanding, updated_at)
                        VALUES ('00981A', '主動統一', '主動統一', '統一', '主動式國內成分證券股票型ETF', 1, 1, 100000, '2026-06-30')
                        """
                    )
                )
                seed.commit()
            finally:
                seed.close()

            try:
                # Contradictory price payload (status="failed" despite coverage_ok=True) + non-finite floats
                # in both price_history and dividend_calendar must fail closed AND remain strictly JSON-finite.
                with patch.object(db_mod, "SessionLocal", IsoSessionLocal), patch.object(
                    main_mod,
                    "refresh_etf_price_history",
                    return_value={
                        "status": "failed",
                        "coverage_ok": True,
                        "bad_metric": float("-inf"),
                    },
                ), patch.object(
                    main_mod,
                    "load_etf_dividend_calendar",
                    return_value={
                        "status": "success",
                        "covered_etfs": float("nan"),
                        "ratio": float("inf"),
                    },
                ):
                    st_post, _, body_post = asyncio.run(
                        _asgi_request(main_mod.app, "POST", "/api/etf/refresh-toolkit-job")
                    )
                    self.assertEqual(st_post, 200)
                    st_get, job = _poll(json.loads(body_post)["job_id"])
                    self.assertEqual(st_get, 200)
                    json.dumps(job, allow_nan=False)
                    self.assertEqual(job["status"], "failed")
                    self.assertEqual(job["result"]["status"], "failed")
                    self.assertIsNone(job["result"]["dividend_calendar"]["covered_etfs"])
                    self.assertIsNone(job["result"]["dividend_calendar"]["ratio"])
                    self.assertIsNone(job["result"]["price_history"]["bad_metric"])
                    self.assertEqual(len(job["result"]["errors"]), 2)

                # Defense-in-depth: GET /api/jobs/{job_id} also sanitizes any non-finite float stored directly.
                direct_jid = main_mod.create_job("nan_direct_probe")
                main_mod.update_job(
                    direct_jid,
                    status="failed",
                    result={"v_nan": float("nan"), "v_inf": [float("inf"), float("-inf"), True, 1.5]},
                )
                try:
                    st_d, _, body_d = asyncio.run(_asgi_request(main_mod.app, "GET", f"/api/jobs/{direct_jid}"))
                    self.assertEqual(st_d, 200)
                    parsed_d = json.loads(body_d)
                    json.dumps(parsed_d, allow_nan=False)
                    self.assertEqual(parsed_d["result"], {"v_nan": None, "v_inf": [None, None, True, 1.5]})
                finally:
                    from backend.services.job_registry import _jobs

                    _jobs.pop(direct_jid, None)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
