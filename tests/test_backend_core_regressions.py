import asyncio
import importlib
import json
import tempfile
import unittest
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.config import Settings, get_settings
from backend.database import Base
from backend.services.ai_availability import _check_gemini
from backend.services.chart_ai import _gemini_once, rule_based_analysis
from backend.services.data_loader import load_daily_chip_from_tpex_csv, load_kline
import math
from backend.services.data_status import database_status, stock_data_coverage
from backend.services.db_migrations import register_sqlite_pragmas, run_migrations
from backend.services.etf_holdings_loader import empty_etf_exposure_payload, stock_etf_exposure
from backend.services.eps_loader import _cumulative_to_single, _parse_openapi_quarter
from backend.services.financial_loader import (
    _load_eps_by_per_quarter,
    _recalc_monthly_revenue_yoy,
    _safe_float,
)
from backend.services.job_registry import _MAX_JOBS, _jobs, create_job, update_job
from backend.services.kline_read import get_kline_series
from backend.services.price_transmission import _tw_momentum_20d, ensure_transmission_tables
from backend.services.public_data_loader import (
    _daterange,
    _fetch_twse_daily_ohlcv,
    _recompute_kline_indicators,
    load_twse_public_data,
)
from backend.services.refresh_pipeline import catch_up_market_data
from backend.services.stock_theme import get_stock_theme, rebuild_stock_theme_cache
from backend.services.stock_profile_web_loader import (
    _MAX_PAGE_BYTES,
    _fetch_page_profile,
    _is_safe_public_url,
)
from backend.services.stock_theme_ai_labeler import _call_gemini as _call_theme_gemini
from backend.services.supply_chain_intelligence import (
    prepare_supply_chain_export_cache,
    supply_chain_snapshot,
)
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.watchlist_store import import_watchlist
from scripts.export_static_api import empty_etf_exposure, preload_etf_exposure_by_stock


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


class BackendCoreRegressionTests(unittest.TestCase):
    def test_seed_sample_data_imports_cleanly(self):
        mod = importlib.import_module("scripts.seed_sample_data")
        self.assertTrue(callable(mod.main))

    def test_db_migrations_indexes_auxiliary_tables_and_readonly_pragmas(self):
        import backend.models  # noqa: F401

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            rw_engine = create_engine(
                f"sqlite:///{db_path.as_posix()}",
                connect_args={"check_same_thread": False},
            )
            register_sqlite_pragmas(rw_engine)
            Base.metadata.create_all(bind=rw_engine)
            run_migrations(rw_engine)

            with rw_engine.connect() as conn:
                busy = conn.execute(text("PRAGMA busy_timeout")).scalar()
                self.assertEqual(int(busy), 30000)
                idx_names = {
                    row[0]
                    for row in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='index'")
                    ).fetchall()
                }
                for expected in (
                    "idx_monthly_revenue_stock_date",
                    "idx_quarterly_eps_stock_date",
                    "idx_custodian_stock_date",
                    "idx_segment_signal_segment_date",
                ):
                    self.assertIn(expected, idx_names)
                tables = set(inspect(conn).get_table_names())
                for tbl in (
                    "segment_signal_snapshot",
                    "stock_theme_cache",
                    "company_profile_cache",
                    "stock_profile",
                    "stock_profile_web",
                    "watchlist",
                    "kline_history_backfill",
                ):
                    self.assertIn(tbl, tables)
                conn.execute(
                    text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')")
                )
                conn.commit()
            rw_engine.dispose()

            # Read-only engine must connect cleanly and get_stock_theme must not write.
            ro_engine = create_engine(
                f"sqlite:///file:{db_path.as_posix()}?mode=ro&uri=true",
                connect_args={"check_same_thread": False, "uri": True},
            )
            register_sqlite_pragmas(ro_engine)
            with sessionmaker(bind=ro_engine)() as ro_db:
                self.assertEqual(int(ro_db.execute(text("PRAGMA query_only")).scalar()), 1)
                theme = get_stock_theme(ro_db, "2330")
                self.assertEqual(theme["stock_id"], "2330")
                self.assertEqual(theme["name"], "台積電")
            ro_engine.dispose()

    def test_eps_cumulative_to_single_handles_missing_quarters_and_year_boundaries(self):
        rows = [
            # Year 2024 Q4 only
            {"stock_id": "2330", "year": 2024, "quarter": 4, "date": "2024-12-31", "eps_cumulative": 40.0, "updated_at": "2025-01-01"},
            # Year 2025 missing Q1 -> Q2 must NOT subtract 2024 Q4 (40.0)!
            {"stock_id": "2330", "year": 2025, "quarter": 2, "date": "2025-06-30", "eps_cumulative": 22.0, "updated_at": "2025-08-01"},
            # Year 2025 Q3 can still be derived from contiguous Q2 (35 - 22 = 13)
            {"stock_id": "2330", "year": 2025, "quarter": 3, "date": "2025-09-30", "eps_cumulative": 35.0, "updated_at": "2025-11-01"},
            # Full contiguous year 2026 Q1..Q2
            {"stock_id": "2330", "year": 2026, "quarter": 1, "date": "2026-03-31", "eps_cumulative": 12.0, "updated_at": "2026-05-01"},
            {"stock_id": "2330", "year": 2026, "quarter": 2, "date": "2026-06-30", "eps_cumulative": 26.5, "updated_at": "2026-08-01"},
        ]
        result = _cumulative_to_single(rows)
        by_yq = {(r["year"], r["quarter"]): r["eps_basic"] for r in result}
        self.assertNotIn((2024, 4), by_yq)
        self.assertNotIn((2025, 2), by_yq)
        self.assertAlmostEqual(by_yq[(2025, 3)], 13.0)
        self.assertAlmostEqual(by_yq[(2026, 1)], 12.0)
        self.assertAlmostEqual(by_yq[(2026, 2)], 14.5)

    def test_eps_openapi_quarter_parser(self):
        self.assertEqual(_parse_openapi_quarter({"資料年月": "11503"}), (2026, 1))
        self.assertEqual(_parse_openapi_quarter({"年度": "115", "季別": "2"}), (2026, 2))
        self.assertIsNone(_parse_openapi_quarter({}))

    def test_financial_loader_yoy_exact_year_month_and_finite_guard(self):
        self.assertIsNone(_safe_float(float("inf")))
        self.assertIsNone(_safe_float(float("-inf")))
        self.assertIsNone(_safe_float(float("nan")))

        engine, db = _make_memory_session()
        try:
            # Missing 2025-02 must NOT cause 2026-03 to compare against 2025-01.
            db.execute(
                text(
                    """
                    INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                    VALUES
                      ('2025-01-01', '2330', 100.0, 2025, 1, NULL, '2025-02-10'),
                      ('2025-03-01', '2330', 200.0, 2025, 3, NULL, '2025-04-10'),
                      ('2025-04-01', '2330', 0.0,   2025, 4, NULL, '2025-05-10'),
                      ('2026-03-01', '2330', 300.0, 2026, 3, NULL, '2026-04-10'),
                      ('2026-04-01', '2330', 150.0, 2026, 4, NULL, '2026-05-10')
                    """
                )
            )
            db.commit()
            _recalc_monthly_revenue_yoy(db)
            rows = {
                str(r[0]): r[1]
                for r in db.execute(
                    text("SELECT date, yoy_pct FROM monthly_revenue WHERE stock_id='2330'")
                ).fetchall()
            }
            self.assertAlmostEqual(rows["2026-03-01"], 50.0)
            self.assertIsNone(rows["2026-04-01"])
        finally:
            db.close()
            engine.dispose()

    def test_pe_implied_eps_never_overwrites_real_eps(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-03-31', '2330', 990, 1010, 985, 1000, 30000),
                           ('2026-03-31', '8358', 95, 105, 95, 100, 5000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at)
                    VALUES ('2026-03-31', '2330', 12.34, 'sinotrade', 2026, 1, '2026-05-01')
                    """
                )
            )
            db.commit()
            with patch(
                "backend.services.financial_loader._fetch_twse_per_map",
                return_value={"2330": 20.0, "8358": 10.0},
            ), patch(
                "backend.services.financial_loader._fetch_tpex_per_map",
                return_value={},
            ):
                written = _load_eps_by_per_quarter(db, date(2026, 3, 1), date(2026, 4, 1))

            self.assertEqual(written, 0)
            rows = {
                str(r[0]): (float(r[1]), str(r[2]), int(r[3]), int(r[4]))
                for r in db.execute(
                    text("SELECT stock_id, eps_basic, source, year, quarter FROM quarterly_eps")
                ).fetchall()
            }
            # Real sinotrade EPS must remain untouched and pe_implied must never be written (V-ACC-02).
            self.assertEqual(rows["2330"], (12.34, "sinotrade", 2026, 1))
            self.assertNotIn("8358", rows)
        finally:
            db.close()
            engine.dispose()

    def test_data_loader_deterministic_broker_hash_and_load_kline_none_safe(self):
        import hashlib
        import pandas as pd

        engine, db = _make_memory_session()
        try:
            long_broker = "超長名稱未含代碼台灣測試證券股份有限公司台北總公司營業部"
            expected_id = hashlib.sha1(long_broker.encode("utf-8")).hexdigest()[:12]
            with tempfile.TemporaryDirectory() as tmp:
                csv_path = Path(tmp) / "8358_20260701.csv"
                csv_path.write_text(
                    f"證券代號,券商名稱,價格,買進股數,賣出股數\n8358,{long_broker},100,2000,1000\n",
                    encoding="utf-8",
                )
                loaded = load_daily_chip_from_tpex_csv(db, csv_path, date(2026, 7, 1))
                self.assertEqual(loaded, 1)
            tid = db.execute(
                text("SELECT securities_trader_id FROM daily_chip WHERE stock_id='8358'")
            ).scalar()
            self.assertEqual(tid, expected_id)

            df = pd.DataFrame(
                [
                    {"date": "2026-07-01", "open": None, "max": 102.0, "min": 98.0, "close": 100.0, "Trading_Volume": 5000},
                ]
            )
            fake_api = SimpleNamespace(taiwan_stock_price=lambda **kwargs: df)
            n = load_kline(db, "8358", date(2026, 7, 1), date(2026, 7, 1), api=fake_api)
            self.assertEqual(n, 1)
        finally:
            db.close()
            engine.dispose()

    def test_stock_profile_web_loader_ssrf_block_and_size_cap(self):
        for unsafe in (
            "http://169.254.169.254/opc/v2/instance/",
            "http://127.0.0.1:8000/api/health",
            "http://[::1]/",
            "http://[::ffff:169.254.169.254]/",
            "http://10.0.0.5/",
            "http://localhost/admin",
            "file:///etc/passwd",
        ):
            self.assertFalse(_is_safe_public_url(unsafe), msg=f"Should block {unsafe}")

        # Redirect to metadata endpoint must be blocked without following.
        redirect_resp = SimpleNamespace(
            status_code=302,
            headers={"Location": "http://169.254.169.254/opc/v2/instance/"},
            close=lambda: None,
        )
        with patch("backend.services.stock_profile_web_loader.requests.get", return_value=redirect_resp) as mocked_get:
            title, desc, body = _fetch_page_profile("https://example.com/")
            self.assertEqual((title, desc, body), ("", "", ""))
            self.assertEqual(mocked_get.call_count, 1)

        # Oversized streaming response must stop at _MAX_PAGE_BYTES.
        chunks_emitted = [0]

        def huge_stream(chunk_size=16384):
            for _ in range(200):  # ~3.2 MiB if unbounded
                chunks_emitted[0] += 1
                yield b"a" * chunk_size

        stream_resp = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            encoding="utf-8",
            apparent_encoding="utf-8",
            iter_content=huge_stream,
            close=lambda: None,
        )
        with patch("backend.services.stock_profile_web_loader.requests.get", return_value=stream_resp):
            _fetch_page_profile("https://example.com/")
        self.assertLessEqual(chunks_emitted[0] * 16384, _MAX_PAGE_BYTES + 16384)

        # Real streaming requests.Response (< 1 MiB) must not fail after iter_content consumes the stream.
        import io
        import requests
        import urllib3

        html_bytes = (
            '<html><head><title>台積電官方網站</title>'
            '<meta name="description" content="全球領先的專業積體電路製造服務公司，提供先進製程晶圓代工服務。">'
            '</head><body>先進製程晶圓代工</body></html>'
        ).encode("utf-8")
        real_resp = requests.Response()
        real_resp.status_code = 200
        real_resp.headers["Content-Type"] = "text/html; charset=ISO-8859-1"
        real_resp.encoding = "ISO-8859-1"
        real_resp.raw = urllib3.response.HTTPResponse(
            body=io.BytesIO(html_bytes),
            headers={"Content-Type": "text/html; charset=ISO-8859-1"},
            status=200,
            preload_content=False,
        )
        with patch("backend.services.stock_profile_web_loader.requests.get", return_value=real_resp):
            title, desc, body = _fetch_page_profile("https://example.com/")
        self.assertEqual(title, "台積電官方網站")
        self.assertIn("晶圓代工", desc)
        self.assertIn("先進製程", body)

    def test_public_data_loader_weekends_etf_capture_tpex_invalidation_and_incremental_indicators(self):
        # 2026-07-10 (Fri) .. 2026-07-13 (Mon) skips Sat/Sun.
        days = list(_daterange(date(2026, 7, 10), date(2026, 7, 13)))
        self.assertEqual(days, [date(2026, 7, 10), date(2026, 7, 13)])

        fake_mi = {
            "stat": "OK",
            "tables": [{}] * 8
            + [
                {
                    "data": [
                        ["2330", "台積電", "10,000,000", "1", "1", "1000", "1010", "995", "1005"],
                        ["00981A", "主動統一", "2,000,000", "1", "1", "10.5", "10.8", "10.4", "10.7"],
                        ["00999Z", "未追蹤", "1,000,000", "1", "1", "10.0", "10.1", "9.9", "10.0"],
                    ]
                }
            ],
        }
        with patch("backend.services.public_data_loader.requests.get", return_value=SimpleNamespace(json=lambda: fake_mi)):
            rows = _fetch_twse_daily_ohlcv(date(2026, 7, 13), extra_stock_ids={"00981A"})
        self.assertEqual({r["stock_id"] for r in rows}, {"2330", "00981A"})

        engine, db = _make_memory_session()
        try:
            # Verify TPEx fallback date earlier than start invalidates screen cache.
            fallback_date = date(2026, 7, 9)
            db.execute(
                text(
                    """
                    INSERT INTO screen_result_cache(screen_type, as_of, params_hash, payload_json, updated_at)
                    VALUES ('rising', :d, 'abc', '[]', '2026-07-10T00:00:00')
                    """
                ),
                {"d": fallback_date.isoformat()},
            )
            db.commit()
            with patch(
                "backend.services.public_data_loader._fetch_twse_day_bundle",
                return_value=(date(2026, 7, 13), [], []),
            ), patch(
                "backend.services.public_data_loader._fetch_tpex_daily_ohlcv_range",
                return_value=[
                    {
                        "date": fallback_date,
                        "stock_id": "8358",
                        "open": 50.0,
                        "high": 52.0,
                        "low": 49.0,
                        "close": 51.0,
                        "volume": 1200,
                    }
                ],
            ):
                load_twse_public_data(db, date(2026, 7, 13), date(2026, 7, 13), max_workers=1)
            remaining = db.execute(
                text("SELECT COUNT(*) FROM screen_result_cache WHERE as_of=:d"),
                {"d": fallback_date.isoformat()},
            ).scalar()
            self.assertEqual(int(remaining or 0), 0)

            # Verify incremental indicator recompute matches full recompute.
            base_d = date(2025, 1, 2)
            for idx in range(130):
                d_s = (base_d + timedelta(days=idx)).isoformat()
                p = 100.0 + (idx % 15) * 0.8 + idx * 0.1
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES (:d, '2330', :o, :h, :l, :c, 2000)
                        """
                    ),
                    {"d": d_s, "o": p, "h": p + 2, "l": p - 2, "c": p + 0.5},
                )
            db.commit()
            _recompute_kline_indicators(db, ["2330"])
            full_rows = db.execute(
                text("SELECT date, kd_k, kd_d, ma20, ma20_slope_pct FROM kline_technical WHERE stock_id='2330' ORDER BY date")
            ).fetchall()
            _recompute_kline_indicators(db, ["2330"], since_date=base_d + timedelta(days=90))
            inc_rows = db.execute(
                text("SELECT date, kd_k, kd_d, ma20, ma20_slope_pct FROM kline_technical WHERE stock_id='2330' ORDER BY date")
            ).fetchall()
            self.assertEqual(len(full_rows), len(inc_rows))
            for r1, r2 in zip(full_rows, inc_rows):
                self.assertEqual(r1[0], r2[0])
                for a, b in zip(r1[1:], r2[1:]):
                    if a is None:
                        self.assertIsNone(b)
                    else:
                        self.assertAlmostEqual(float(a), float(b), places=9)
        finally:
            db.close()
            engine.dispose()

    def test_tw_momentum_ignores_null_placeholders_and_supply_chain_cache_is_zero_query(self):
        engine, db = _make_memory_session()
        try:
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
            base_d = date(2026, 5, 1)
            for idx in range(21):
                c = 100.0 if idx == 0 else 120.0
                db.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :c, :c, :c, :c, 1000)"
                    ),
                    {"d": (base_d + timedelta(days=idx)).isoformat(), "c": c},
                )
            # Newer suspended placeholder with NULL close / 0 volume.
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-06-01', '2330', NULL, NULL, NULL, NULL, 0)"
                )
            )
            db.commit()
            mom = _tw_momentum_20d(db, ["2330"])
            self.assertIsNotNone(mom)
            self.assertAlmostEqual(mom, 20.0, places=4)

            # Verify SupplyChainExportCache runs 0 SQL queries after warm-up.
            ensure_transmission_tables(db)
            rebuild_stock_theme_cache(db)
            from backend.services.company_profile import rebuild_company_profile_cache
            from backend.services.industry_taxonomy import build_stock_segment_map

            build_stock_segment_map(db)
            rebuild_company_profile_cache(db)
            cache = prepare_supply_chain_export_cache(db)
            db.commit()
            supply_chain_snapshot(db, "2330", export_cache=cache)

            q_cnt = [0]
            event.listen(engine, "before_cursor_execute", lambda *a: q_cnt.__setitem__(0, q_cnt[0] + 1))
            supply_chain_snapshot(db, "2330", export_cache=cache)
            self.assertEqual(q_cnt[0], 0)
        finally:
            db.close()
            engine.dispose()

    def test_preload_etf_exposure_matches_stock_etf_exposure(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, is_active, updated_at)
                    VALUES ('00981A', '主動統一', 1, '2026-07-10'),
                           ('0050', '元大台灣50', 0, '2026-07-10')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES
                      ('2026-07-09', '00981A', '2330', '台積電', 9.5, 100000),
                      ('2026-07-10', '00981A', '2330', '台積電', 10.2, 120000),
                      ('2026-07-10', '0050',   '2330', '台積電', 55.0, 500000),
                      ('2026-07-09', '00981A', '8358', '金居',   2.0,  50000)
                    """
                )
            )
            db.commit()
            preloaded = preload_etf_exposure_by_stock(db)
            self.assertIsNotNone(preloaded)
            self.assertEqual(preloaded["2330"], stock_etf_exposure(db, "2330"))
            # 8358 was held by 00981A on 2026-07-09 and absent on 2026-07-10 -> full recent exit (ETF-F4).
            self.assertIn("8358", preloaded)
            self.assertEqual(preloaded["8358"], stock_etf_exposure(db, "8358"))
            self.assertEqual(preloaded["8358"]["holder_count"], 0)
            self.assertEqual(preloaded["8358"]["exited_etf_count"], 1)
            self.assertEqual(preloaded["8358"]["selling_etf_count"], 1)
            self.assertEqual(preloaded["8358"]["net_change_shares"], -50000)
            self.assertEqual(preloaded["8358"]["signal"], "net_outflow")
            self.assertEqual(len(preloaded["8358"]["recent_exits"]), 1)
            # Unheld & non-exited stock falls back identically to empty_etf_exposure_payload.
            self.assertNotIn("9999", preloaded)
            self.assertEqual(empty_etf_exposure("9999"), stock_etf_exposure(db, "9999"))
            self.assertEqual(empty_etf_exposure("9999"), empty_etf_exposure_payload("9999"))
            self.assertEqual(empty_etf_exposure("9999")["signal"], "none")
            self.assertEqual(empty_etf_exposure("9999")["net_change_shares"], 0)
        finally:
            db.close()
            engine.dispose()

    def test_preload_etf_exposure_corrupt_exits_single_snapshot_and_analysis_parity(self):
        engine, db = _make_memory_session()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('2317', '鴻海', '其他電子業', 'twse'),
                           ('2454', '聯發科', '半導體業', 'twse'),
                           ('2882', '國泰金', '金融保險業', 'twse'),
                           ('9999', '未持有股', '其他', 'twse')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-07-10', '2317', 200, 205, 198, 202, 10000),
                           ('2026-07-10', '2454', 1200, 1210, 1190, 1205, 5000),
                           ('2026-07-10', '2882', 60, 61, 59, 60.5, 8000),
                           ('2026-07-10', '9999', 20, 21, 19, 20.5, 1000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, is_active, updated_at)
                    VALUES ('00981A', '主動統一', 1, '2026-07-10'),
                           ('0056',   '元大高股息', 0, '2026-07-10')
                    """
                )
            )
            # Note: '00999X' is intentionally absent from etf_basic and must be excluded from both items & exits.
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES
                      ('2026-07-09', '00981A', '2317', '鴻海', -1.5, -500),
                      ('2026-07-09', '00981A', '2454', '聯發科', 0.0, 0.0),
                      ('2026-07-10', '00981A', '2330', '台積電', 10.0, 100000),
                      ('2026-07-10', '0056',   '2882', '國泰金', 4.5, 200000),
                      ('2026-07-09', '00999X', '9999', '未持有股', 3.0, 30000),
                      ('2026-07-10', '00999X', '2330', '台積電', 5.0, 10000)
                    """
                )
            )
            db.commit()

            preloaded = preload_etf_exposure_by_stock(db)
            self.assertIsNotNone(preloaded)
            json.dumps(preloaded, allow_nan=False)

            # Corrupt negative exit row must NOT invert into positive change_shares.
            self.assertEqual(preloaded["2317"], stock_etf_exposure(db, "2317"))
            self.assertEqual(preloaded["2317"]["exited_etf_count"], 1)
            self.assertIsNone(preloaded["2317"]["recent_exits"][0]["prev_shares"])
            self.assertIsNone(preloaded["2317"]["recent_exits"][0]["prev_weight_pct"])
            self.assertIsNone(preloaded["2317"]["recent_exits"][0]["change_shares"])
            self.assertEqual(preloaded["2317"]["signal"], "insufficient_history")
            self.assertIsNone(preloaded["2317"]["net_change_shares"])

            # Zero-share exit must normalize to +0.0 (never -0.0).
            self.assertEqual(preloaded["2454"], stock_etf_exposure(db, "2454"))
            zero_exit = preloaded["2454"]["recent_exits"][0]
            self.assertEqual(zero_exit["change_shares"], 0.0)
            self.assertEqual(math.copysign(1.0, zero_exit["change_shares"]), 1.0)
            self.assertEqual(math.copysign(1.0, zero_exit["change_weight_pct"]), 1.0)

            # Single-snapshot holding -> insufficient_history with net_change_shares=None.
            self.assertEqual(preloaded["2882"], stock_etf_exposure(db, "2882"))
            self.assertEqual(preloaded["2882"]["signal"], "insufficient_history")
            self.assertIsNone(preloaded["2882"]["net_change_shares"])

            # Unheld stock whose only ETF is missing from etf_basic -> absent from preloaded, signal="none".
            self.assertNotIn("9999", preloaded)
            for sid in ("2317", "2454", "2882", "9999"):
                live = stock_etf_exposure(db, sid)
                ana = stock_analysis_payload(db, sid, export_context={"etf_exposure_by_stock": preloaded})
                self.assertEqual(ana["etf"], live, msg=f"analysis ETF mismatch for {sid}")
        finally:
            db.close()
            engine.dispose()

    def test_data_status_valuation_coverage_audit_readonly_fail_closed_and_per_etf_max_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "status_test.db"
            engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            register_sqlite_pragmas(engine)
            import backend.models  # noqa: F401
            Base.metadata.create_all(bind=engine)
            run_migrations(engine)
            SessionCls = sessionmaker(bind=engine)
            db = SessionCls()
            try:
                db.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('2330', '台積電', '半導體業', 'twse'),
                               ('8358', '金居', '電子零組件業', 'tpex')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000),
                               ('2026-06-30', '8358', 80, 82, 79, 81, 5000)
                        """
                    )
                )
                # Staggered ETF disclosures + malformed date string that would beat '2026-06-30' in ASCII sort.
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                        VALUES ('2026-06-30', '00981A', '2330', '台積電', 10.0, 100000),
                               ('2026-06-29', '0050',   '2330', '台積電', 55.0, 500000),
                               ('not-a-date', '0050',   '8358', '金居',    1.0,  10000)
                        """
                    )
                )
                # 16 real quarters for 2330, 4 real quarters + 1 pe_implied row for 8358.
                eps_rows = []
                for idx in range(16):
                    yr = 2022 + idx // 4
                    q = (idx % 4) + 1
                    mo = q * 3
                    day = 31 if mo in (3, 12) else 30
                    eps_rows.append(
                        {"d": f"{yr}-{mo:02d}-{day:02d}", "sid": "2330", "eps": 8.0 + idx * 0.2, "src": "mops", "y": yr, "q": q}
                    )
                for q in range(1, 5):
                    mo = q * 3
                    day = 31 if mo in (3, 12) else 30
                    eps_rows.append(
                        {"d": f"2025-{mo:02d}-{day:02d}", "sid": "8358", "eps": 1.5, "src": "sinotrade", "y": 2025, "q": q}
                    )
                eps_rows.append({"d": "2026-03-31", "sid": "8358", "eps": 6.0, "src": "pe_implied", "y": 2026, "q": 1})
                db.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at)
                        VALUES (:d, :sid, :eps, :src, :y, :q, '2026-06-30')
                        """
                    ),
                    eps_rows,
                )
                # 12 months of revenue for 2330.
                db.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue_year, revenue_month, revenue, yoy_pct)
                        VALUES (:d, '2330', :y, :m, 200000000000, 15.0)
                        """
                    ),
                    [{"d": f"2025-{m:02d}-10", "y": 2025, "m": m} for m in range(1, 13)],
                )
                # 20 valid monthly_pe rows for 2330 + 2 outlier rows for 8358.
                pe_rows = []
                for idx in range(20):
                    yr = 2024 + (idx + 6) // 12
                    mo = ((idx + 6) % 12) + 1
                    pe_rows.append({"ym": f"{yr}-{mo:02d}", "sid": "2330", "pe": 20.0 + idx * 0.2})
                pe_rows.append({"ym": "2026-01", "sid": "8358", "pe": 250.0})
                pe_rows.append({"ym": "2026-02", "sid": "8358", "pe": -5.0})
                db.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe, updated_at) VALUES (:ym, :sid, 100, 5, :pe, '2026-06-30')"),
                    pe_rows,
                )
                db.execute(
                    text(
                        """
                        INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at)
                        VALUES ('2026-06-30', '2330', 22.0, 6.1, 1.8, 'twse', '2026-06-30'),
                               ('2026-06-30', '8358', NULL, 2.4, 0.0, 'tpex', '2026-06-30')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO stock_capital_snapshot(stock_id, date, issued_common_shares, diluted_shares, source_name, source_url, updated_at)
                        VALUES ('2330', '2026-06-30', 25932733242, 25932733242, 'mops', 'https://example.test', '2026-06-30'),
                               ('9103', '2026-06-30', 500000000, 500000000, 'mops', 'https://example.test', '2026-06-30')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(estimate_id, stock_id, target_year, eps, institution, source_url, published_at, discovered_at, review_status, updated_at)
                        VALUES ('e1', '2330', 2026, 55.0, 'InstA', 'https://example.test/1', '2026-06-20', '2026-06-20', 'approved', '2026-06-20'),
                               ('e2', '8358', 2026, 4.5,  'InstB', 'https://example.test/2', '2026-06-25', '2026-06-25', 'pending',  '2026-06-25'),
                               ('e3', '8358', 2026, 9.9,  'InstC', 'https://example.test/3', '2026-06-26', '2026-06-26', 'rejected', '2026-06-26')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO valuation_snapshot(stock_id, as_of, status, updated_at)
                        VALUES ('2330', '2026-06-30', 'ok_own_pe', '2026-06-30'),
                               ('8358', '2026-06-30', 'no_eps',    '2026-06-30')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO data_quality_audit(audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json)
                        VALUES ('val-audit-1', '2026-06-30T18:00:00', 'valuation', 40, 1, 0, '{"status":"degraded"}')
                        """
                    )
                )
                db.commit()
            finally:
                db.close()
                engine.dispose()

            # Read-only verification under PRAGMA query_only=ON.
            ro_engine = create_engine(
                f"sqlite:///file:{db_path}?mode=ro&uri=true",
                connect_args={"check_same_thread": False, "uri": True},
            )
            ro_db = sessionmaker(bind=ro_engine)()
            try:
                ro_db.execute(text("PRAGMA query_only = ON"))
                cov_2330 = next(
                    item for item in stock_data_coverage(ro_db, q="2330")["items"] if item["stock_id"] == "2330"
                )
                self.assertEqual(cov_2330["etf_holder_count"], 2)
                cov_8358 = next(
                    item for item in stock_data_coverage(ro_db, q="8358")["items"] if item["stock_id"] == "8358"
                )
                self.assertEqual(cov_8358["etf_holder_count"], 0)

                status = database_status(ro_db)
                json.dumps(status, allow_nan=False)
                cov = status["coverage"]
                self.assertEqual(cov["quarterly_eps"]["rows"], 21)
                self.assertEqual(cov["quarterly_eps"]["real_rows"], 20)
                self.assertEqual(cov["quarterly_eps"]["pe_implied_rows"], 1)
                self.assertEqual(cov["quarterly_eps"]["pe_implied_stocks"], 1)
                self.assertEqual(cov["quarterly_eps"]["stocks_ge_4q"], 2)
                self.assertEqual(cov["quarterly_eps"]["stocks_ge_16q"], 1)
                self.assertAlmostEqual(cov["quarterly_eps"]["avg_quarters_per_stock"], 10.0)
                self.assertEqual(cov["quarterly_eps"]["source_counts"]["mops"], 16)
                self.assertEqual(cov["quarterly_eps"]["source_counts"]["pe_implied"], 1)

                self.assertEqual(cov["monthly_revenue"]["stocks_ge_12m"], 1)
                self.assertEqual(cov["monthly_pe"]["valid_stocks"], 1)
                self.assertEqual(cov["monthly_pe"]["ready_20m_stocks"], 1)
                self.assertEqual(cov["monthly_pe"]["outlier_rows"], 2)
                self.assertEqual(cov["daily_market_valuation"]["pb_covered_stocks"], 2)
                self.assertEqual(cov["daily_market_valuation"]["yield_covered_stocks"], 2)
                self.assertEqual(cov["daily_market_valuation"]["official_pe_covered_stocks"], 1)
                self.assertEqual(cov["stock_capital_snapshot"]["tdr_rows"], 1)
                self.assertEqual(cov["forward_eps_estimate"]["approved_rows"], 1)
                self.assertEqual(cov["forward_eps_estimate"]["pending_rows"], 1)
                self.assertEqual(cov["forward_eps_estimate"]["rejected_rows"], 1)
                self.assertEqual(cov["valuation_snapshot"]["ok_stocks"], 1)
                self.assertEqual(cov["valuation_snapshot"]["latest_date"], "2026-06-30")
                self.assertEqual(cov["valuation_snapshot"]["status_counts"], {"no_eps": 1, "ok_own_pe": 1})
                self.assertIsInstance(cov["valuation_audit"], dict)
                self.assertEqual(cov["valuation_quality_audit"]["run_at"], "2026-06-30T18:00:00")

                cat_keys = {c["key"] for c in status["categories"]}
                self.assertTrue(
                    {
                        "quarterly_eps",
                        "monthly_revenue",
                        "monthly_pe",
                        "daily_market_valuation",
                        "stock_capital_snapshot",
                        "forward_eps_estimate",
                        "valuation_snapshot",
                        "valuation_quality_audit",
                    }
                    <= cat_keys
                )

                # Fail-closed when audit_valuation_data raises an exception.
                with patch("backend.services.data_status.audit_valuation_data", side_effect=RuntimeError("audit boom")):
                    degraded = database_status(ro_db)
                json.dumps(degraded, allow_nan=False)
                self.assertEqual(degraded["coverage"]["valuation_audit"]["status"], "unavailable")
                self.assertFalse(degraded["coverage"]["valuation_audit"]["ok"])
            finally:
                ro_db.close()
                ro_engine.dispose()

        # Minimal schema DB (missing valuation/etf tables) must return strictly finite JSON without raising.
        min_engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        min_db = sessionmaker(bind=min_engine)()
        try:
            min_db.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            min_db.commit()
            min_status = database_status(min_db)
            json.dumps(min_status, allow_nan=False)
            self.assertEqual(min_status["coverage"]["quarterly_eps"]["rows"], 0)
            self.assertEqual(min_status["coverage"]["monthly_pe"]["rows"], 0)
        finally:
            min_db.close()
            min_engine.dispose()

    def test_data_status_rejects_impossible_etf_dates_corrupt_eps_revenue_tdr_and_non_dict_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "adversarial_status.db"
            engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            register_sqlite_pragmas(engine)
            import backend.models  # noqa: F401
            Base.metadata.create_all(bind=engine)
            run_migrations(engine)
            db = sessionmaker(bind=engine)()
            try:
                db.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('2330', '台積電', '半導體業', 'twse'),
                               ('2317', '鴻海', '其他電子業', 'twse'),
                               ('9999', '測試股', '其他', 'twse')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES ('2026-06-30', '2330', 1000, 1010, 995, 1005, 30000),
                               ('2026-06-30', '2317', 200, 205, 198, 202, 15000),
                               ('2026-06-30', '9999', 20, 21, 19, 20.5, 1000)
                        """
                    )
                )
                # DEF-C2-01: impossible calendar dates & trailing garbage must never hijack MAX(date),
                # while valid leap day 2024-02-29 must be preserved.
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                        VALUES
                          ('2026-02-27',    '0050', '2330', '台積電', 55.0, 500000),
                          ('2026-02-27',    '0050', '2317', '鴻海',    5.0, 100000),
                          ('2026-02-30',    '0050', '9999', '測試股',  1.0,  10000),
                          ('2026-04-31',    '0050', '9999', '測試股',  1.0,  10000),
                          ('2026-02-25',    '0056', '2330', '台積電', 10.0, 100000),
                          ('2026-02-25zzz', '0056', '9999', '測試股',  1.0,  10000),
                          ('2024-02-29',    '00878', '2330', '台積電', 8.0,  80000),
                          ('2025-02-29',    '00878', '9999', '測試股', 1.0,  10000)
                        """
                    )
                )
                # DEF-C2-02: non-finite/NULL eps_basic and whitespace-padded ' pe_implied '.
                db.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at)
                        VALUES
                          ('2025-03-31', '2330', 10.0,       'mops',         2025, 1, '2026-06-30'),
                          ('2025-06-30', '2330', 'Infinity', 'mops',         2025, 2, '2026-06-30'),
                          ('2025-09-30', '2330', 9e999,      'mops',         2025, 3, '2026-06-30'),
                          ('2025-12-31', '2330', NULL,       'mops',         2025, 4, '2026-06-30'),
                          ('2025-03-31', '2317', 2.0,        'pe_implied',   2025, 1, '2026-06-30'),
                          ('2025-06-30', '2317', 2.0,        'pe_implied',   2025, 2, '2026-06-30'),
                          ('2025-09-30', '2317', 2.0,        'pe_implied',   2025, 3, '2026-06-30'),
                          ('2025-12-31', '2317', 2.0,        ' pe_implied ', 2025, 4, '2026-06-30')
                        """
                    )
                )
                # DEF-C2-02 monthly_revenue: zero-pad month deduplication + finite revenue guard.
                rev_rows = [
                    {"d": "2025-01-10", "sid": "2330", "y": 2025, "m": 1, "rev": 100.0},
                    {"d": "2025-01-15", "sid": "2330", "y": None, "m": None, "rev": 100.0},
                ]
                for m in range(2, 13):
                    rev_rows.append({"d": f"2025-{m:02d}-10", "sid": "2330", "y": 2025, "m": m, "rev": 100.0})
                for m in range(1, 12):
                    rev_rows.append({"d": f"2025-{m:02d}-10", "sid": "2317", "y": 2025, "m": m, "rev": 50.0})
                db.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue_year, revenue_month, revenue, yoy_pct)
                        VALUES (:d, :sid, :y, :m, :rev, 10.0)
                        """
                    ),
                    rev_rows,
                )
                db.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue_year, revenue_month, revenue, yoy_pct)
                        VALUES
                          ('2025-12-10', '2317', 2025, 12, 'Infinity', 10.0),
                          ('2024-12-10', '2317', 2024, 12, 9e999,      10.0),
                          ('2024-11-10', '2317', 2024, 11, NULL,       10.0)
                        """
                    )
                )
                # DEF-C2-02 stock_capital_snapshot: 4-digit & 6-digit TDRs aligned with audit_valuation_data.
                db.execute(
                    text(
                        """
                        INSERT INTO stock_capital_snapshot(stock_id, date, issued_common_shares, diluted_shares, source_name, source_url, updated_at)
                        VALUES
                          ('2330',   '2026-06-30', 25932733242, 25932733242, 'mops', 'https://example.test', '2026-06-30'),
                          ('9103',   '2026-06-30', 500000000,   500000000,   'mops', 'https://example.test', '2026-06-30'),
                          ('910322', '2026-06-30', 300000000,   300000000,   'mops', 'https://example.test', '2026-06-30')
                        """
                    )
                )
                # valuation_snapshot corrupt as_of must not poison latest_date.
                db.execute(
                    text(
                        """
                        INSERT INTO valuation_snapshot(stock_id, as_of, status, updated_at)
                        VALUES
                          ('2330', '2026-06-30', 'ok_own_pe', '2026-06-30'),
                          ('2317', 'not-a-date', 'no_eps',    '2026-06-30'),
                          ('9999', '2026-02-30', 'no_eps',    '2026-06-30')
                        """
                    )
                )
                # DEF-C2-03: non-dict JSON details_json ('[]') for BOTH kline and valuation audits.
                db.execute(
                    text(
                        """
                        INSERT INTO data_quality_audit(audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json)
                        VALUES
                          ('kline-bad-json', '2026-06-30T16:00:00', 'kline',     10, 0, 0, '[]'),
                          ('val-bad-json',   '2026-06-30T18:00:00', 'valuation', 10, 0, 0, '[]')
                        """
                    )
                )
                db.commit()
            finally:
                db.close()
                engine.dispose()

            ro_engine = create_engine(
                f"sqlite:///file:{db_path}?mode=ro&uri=true",
                connect_args={"check_same_thread": False, "uri": True},
            )
            ro_db = sessionmaker(bind=ro_engine)()
            try:
                ro_db.execute(text("PRAGMA query_only = ON"))
                cov_by_sid = {
                    item["stock_id"]: item["etf_holder_count"]
                    for item in stock_data_coverage(ro_db)["items"]
                }
                self.assertEqual(cov_by_sid, {"2330": 3, "2317": 1, "9999": 0})

                status = database_status(ro_db)
                json.dumps(status, allow_nan=False)
                cov = status["coverage"]
                self.assertIsNone(cov["data_quality"])
                self.assertIsNone(cov["valuation_quality_audit"])
                self.assertEqual(cov["quarterly_eps"]["real_rows"], 1)
                self.assertEqual(cov["quarterly_eps"]["pe_implied_rows"], 4)
                self.assertEqual(cov["quarterly_eps"]["pe_implied_stocks"], 1)
                self.assertEqual(cov["quarterly_eps"]["source_counts"]["pe_implied"], 4)
                self.assertEqual(cov["valuation_audit"]["pe_implied_row_count"], 4)
                self.assertEqual(cov["quarterly_eps"]["stocks_ge_4q"], 0)
                self.assertEqual(cov["quarterly_eps"]["under_4q_stocks"], 3)
                self.assertEqual(cov["monthly_revenue"]["stocks_ge_12m"], 1)
                self.assertEqual(cov["stock_capital_snapshot"]["tdr_rows"], 2)
                self.assertEqual(
                    cov["stock_capital_snapshot"]["tdr_rows"],
                    cov["valuation_audit"]["tdr_in_capital_snapshot_count"],
                )
                self.assertEqual(cov["valuation_snapshot"]["latest_date"], "2026-06-30")
            finally:
                ro_db.close()
                ro_engine.dispose()

    def test_catch_up_market_data_uses_short_overlap_when_today_audited(self):
        engine, db = _make_memory_session()
        try:
            today = date(2026, 7, 13)
            db.execute(
                text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (:s, :n, '半導體業', 'twse')"),
                [{"s": f"{1000 + i:04d}", "n": f"S{i}"} for i in range(1800)],
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, :s, 10, 11, 9, 10.5, 500)"
                ),
                [{"d": today.isoformat(), "s": f"{1000 + i:04d}"} for i in range(1800)],
            )
            db.execute(
                text(
                    """
                    INSERT INTO data_quality_audit(audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json)
                    VALUES ('audit-1', :ts, 'kline', 1800, 0, 0, '{}')
                    """
                ),
                {"ts": f"{today.isoformat()}T14:05:00"},
            )
            db.commit()

            with patch("backend.services.scheduled_refresh.taipei_today", return_value=today), patch(
                "backend.services.refresh_pipeline.load_twse_public_data",
                return_value={"kline_upserted": 0},
            ) as mocked_load:
                res_short = catch_up_market_data(db, prefer_short_overlap=True)
                self.assertEqual(res_short["overlap_days"], 5)
                self.assertEqual(res_short["status"], "market_short_overlap_refresh")
                self.assertEqual(mocked_load.call_args.args[1], today - timedelta(days=5))

                res_full = catch_up_market_data(db, prefer_short_overlap=False)
                self.assertEqual(res_full["overlap_days"], 35)
                self.assertEqual(res_full["status"], "market_overlap_refresh")
        finally:
            db.close()
            engine.dispose()

    def test_watchlist_rowcount_data_status_memory_and_job_retention(self):
        engine, db = _make_memory_session()
        try:
            first = import_watchlist(db, ["2330", "8358"])
            second = import_watchlist(db, ["2330", "8358", "2454"])
            self.assertEqual(first["imported"], 2)
            self.assertEqual(second["imported"], 1)

            status = database_status(db)
            self.assertEqual(status["storage"]["kind"], "sqlite")
            self.assertIsNone(status["storage"]["path"])
        finally:
            db.close()
            engine.dispose()

        # Verify job registry prunes completed jobs beyond _MAX_JOBS.
        _jobs.clear()
        for idx in range(_MAX_JOBS + 25):
            jid = create_job(f"job_{idx}")
            update_job(jid, status="completed")
        self.assertLessEqual(len(_jobs), _MAX_JOBS)
        _jobs.clear()

    def test_gemini_uses_header_and_chart_ai_handles_zero_ma20(self):
        fake_resp = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"candidates": []})
        with patch(
            "backend.services.ai_availability.get_settings",
            return_value=Settings(gemini_api_key="secret-key", gemini_model="gemini-2.5-pro"),
        ), patch("backend.services.ai_availability.requests.post", return_value=fake_resp) as p1:
            _check_gemini()
            self.assertEqual(p1.call_args.kwargs["headers"]["x-goog-api-key"], "secret-key")
            self.assertNotIn("params", p1.call_args.kwargs)

        with patch("backend.services.chart_ai.requests.post", return_value=fake_resp) as p2:
            _gemini_once("sys", "usr", "secret-key", "gemini-2.5-pro", "https://generativelanguage.googleapis.com")
            self.assertEqual(p2.call_args.kwargs["headers"]["x-goog-api-key"], "secret-key")
            self.assertNotIn("params", p2.call_args.kwargs)

        with patch(
            "backend.services.stock_theme_ai_labeler.get_settings",
            return_value=Settings(gemini_api_key="secret-key", gemini_model="gemini-2.5-pro"),
        ), patch("backend.services.stock_theme_ai_labeler.requests.post", return_value=fake_resp) as p3:
            _call_theme_gemini("sys", "usr")
            self.assertEqual(p3.call_args.kwargs["headers"]["x-goog-api-key"], "secret-key")
            self.assertNotIn("params", p3.call_args.kwargs)

        bars = [
            {"date": f"2026-07-{i + 1:02d}", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 1000, "ma20": 0.0}
            for i in range(6)
        ]
        res = rule_based_analysis("8358", "金居", bars)
        self.assertIn("medium_term", res)
        self.assertEqual(res["medium_term"]["stance"], "hold")

    def test_fastapi_lifespan_cors_404_admin_guard_folder_confinement_and_seven_factors_cache(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            import backend.main as main_mod

            # Check no FastAPI on_event deprecation warnings.
            self.assertFalse(
                any("on_event is deprecated" in str(w.message) for w in caught),
                msg=[str(w.message) for w in caught],
            )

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

        async def _run_lifespan_smoke():
            async with main_mod.lifespan(main_mod.app):
                return True

        engine, db = _make_memory_session()
        try:
            def _override_db():
                try:
                    yield db
                finally:
                    pass

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                with patch.object(main_mod, "init_database_schema", lambda: None), patch(
                    "backend.main.get_settings",
                    return_value=Settings(scheduler_enabled=False, admin_refresh_token="top-secret"),
                ):
                    self.assertTrue(asyncio.run(_run_lifespan_smoke()))

                    # 1. Health + CORS does NOT reflect arbitrary untrusted origin with credentials.
                    st, hdrs, _ = asyncio.run(
                        _asgi_request(main_mod.app, "GET", "/api/health", headers={"Origin": "https://evil.example"})
                    )
                    self.assertEqual(st, 200)
                    self.assertNotEqual(hdrs.get("access-control-allow-origin"), "https://evil.example")

                    # 2. Missing stock analysis returns 404 instead of 500.
                    st_404, _, _ = asyncio.run(_asgi_request(main_mod.app, "GET", "/api/stocks/9999/analysis"))
                    self.assertEqual(st_404, 404)

                    # 3. Destructive clear-kline-before enforces ADMIN_REFRESH_TOKEN when set.
                    st_forbid, _, _ = asyncio.run(
                        _asgi_request(main_mod.app, "POST", "/api/data/clear-kline-before", "cutoff=2020-01-01")
                    )
                    self.assertEqual(st_forbid, 403)

                    # 4. Folder import rejects paths outside allowed root.
                    st_escape, _, _ = asyncio.run(
                        _asgi_request(
                            main_mod.app,
                            "POST",
                            "/api/data/import-tpex-broker-csv-folder",
                            "folder=/etc",
                            headers={"x-admin-token": "top-secret"},
                        )
                    )
                    self.assertEqual(st_escape, 400)

                    # 5. Seven-factors shares min_bull=0 cache entry across different min_bull filters.
                    sample_items = [
                        {"stock_id": "2330", "count_bull": 6},
                        {"stock_id": "8358", "count_bull": 2},
                    ]
                    with patch("backend.main.screening_seven_factors", return_value=sample_items) as mocked_sf:
                        st1, _, b1 = asyncio.run(
                            _asgi_request(main_mod.app, "GET", "/api/screen/seven-factors", "as_of=2026-07-13&min_bull=0")
                        )
                        st2, _, b2 = asyncio.run(
                            _asgi_request(main_mod.app, "GET", "/api/screen/seven-factors", "as_of=2026-07-13&min_bull=4")
                        )
                        self.assertEqual(st1, 200)
                        self.assertEqual(st2, 200)
                        self.assertEqual(json.loads(b1)["count"], 2)
                        self.assertEqual(json.loads(b2)["count"], 1)
                        # Cached once under min_bull=0!
                        self.assertEqual(mocked_sf.call_count, 1)
            finally:
                main_mod.app.dependency_overrides.clear()
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
