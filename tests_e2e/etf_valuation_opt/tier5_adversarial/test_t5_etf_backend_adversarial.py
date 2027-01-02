"""Tier 5 White-Box Adversarial Tests — ETF Backend, API & Export Hardening.

Covers empirically discovered bugs & coverage gaps:
- ETF-BUG-4 / ETF-GAP-3: `best_similarity_matches` excludes `low_weight_coverage` and ranks same-date ready partners first.
- ETF-BUG-6: `GET /api/etf/stock/{stock_id}` returns 13-key `stock_etf_exposure` superset matching `preload_etf_exposure_by_stock` 1-to-1.
- ETF-BUG-7 / ETF-GAP-4 / ETF-R2-BUG-3: `_scoped_etf_ids` tracked-universe isolation across `stock_etf_exposure`, `preload_etf_exposure_by_stock`, `data_status.stock_data_coverage`, and `etf_toolkit_payload`, while preserving minimal English-`fund_type` fallback compatibility.
- ETF-BUG-10: `_etf_theme` ASCII letter-boundary matching for `"AI"` and `refresh_etf_price_history` rejection of sub-unit fractional volumes (`0 < volume < 1`).
- ETF-GAP-5: `POST /api/etf/ensure-history-job` fails closed on 0/N total holdings load failure even when `include_toolkit=false`.
- ETF-R2-BUG-2 / ETF-R2-GAP-2: `POST /api/etf/load-holdings` fails closed (`status="failed"`, diagnostic `result` saved, finite JSON) on 0/2 total failure while completing cleanly on 1/2 partial load.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    init_schema_on_engine,
    initialize_db_file,
    open_db_session,
)
from tests_e2e.helpers.contracts import asgi_request_json, assert_all_finite


class TestT5EtfBackendAdversarial(unittest.TestCase):
    """White-box adversarial backend regressions for the ETF domain stack."""

    def test_etf_bug4_best_similarity_matches_excludes_low_coverage_and_prefers_same_date_ready(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        with tempfile.TemporaryDirectory(prefix="t5_etf_sim_") as tmp:
            db_path = Path(tmp) / "etf_sim.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                # Tracked domestic equity ETFs:
                # - 0050 (ready, 100% cov on 2026-06-30)
                # - 006208 (ready, 100% cov on 2026-06-30, 80% overlap with 0050)
                # - 00999A (low_weight_coverage, 15% cov on 2026-06-30 -> artificial 100% normalized overlap)
                # - 00998A (ready coverage 100%, but stale date 2026-06-25, 95% overlap)
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('0050', '元大台灣50', '元大台灣50', '元大', '國內成分證券股票ETF', 0, 1, '2003-06-30', 5000000, '2026-06-30T18:00:00'),
                          ('006208', '富邦台50', '富邦台50', '富邦', '國內成分證券股票ETF', 0, 1, '2012-07-17', 3000000, '2026-06-30T18:00:00'),
                          ('00999A', '主動低覆蓋', '主動低覆蓋', '國泰', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00'),
                          ('00998A', '主動舊日期', '主動舊日期', '群益', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                        VALUES
                          ('2026-06-30', '0050', '2330', '台積電', 60.0, 100000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '0050', '2317', '鴻海', 40.0, 200000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '006208', '2330', '台積電', 80.0, 120000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '006208', '2317', '鴻海', 20.0, 90000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '00999A', '2330', '台積電', 9.0, 10000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '00999A', '2317', '鴻海', 6.0, 10000, '2026-06-30T18:00:00'),
                          ('2026-06-25', '00998A', '2330', '台積電', 65.0, 50000, '2026-06-25T18:00:00'),
                          ('2026-06-25', '00998A', '2317', '鴻海', 35.0, 50000, '2026-06-25T18:00:00')
                        """
                    )
                )
                for eid in ("0050", "006208", "00999A", "00998A"):
                    db.execute(
                        text(
                            """
                            INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                            VALUES ('2026-06-29', :eid, 100.0, 101.0, 99.0, 100.0, 1000),
                                   ('2026-06-30', :eid, 100.0, 102.0, 100.0, 101.0, 1200)
                            """
                        ),
                        {"eid": eid},
                    )
                db.commit()

                payload = etf_toolkit_payload(db, as_of=date(2026, 6, 30))
                assert_all_finite(self, payload, path="etf_toolkit_payload")
                perf_by_id = {row["etf_id"]: row for row in payload["performance"]["items"]}
                matches_0050 = perf_by_id["0050"]["best_similarity_matches"]

                # Low-coverage 00999A must NEVER enter best_similarity_matches
                match_ids = [row["etf_id"] for row in matches_0050]
                self.assertNotIn("00999A", match_ids, f"Low-coverage ETF leaked into best_similarity_matches: {matches_0050}")
                # Same-date ready 006208 (80%) must rank STRICTLY ahead of cross-date 00998A (95%)
                self.assertEqual(match_ids, ["006208", "00998A"])
                # Output schema stays verbatim {etf_id, weighted_overlap_pct}
                for row in matches_0050:
                    self.assertEqual(set(row.keys()), {"etf_id", "weighted_overlap_pct"})
                # Low-coverage 00999A itself has no ready pairs -> empty matches
                self.assertEqual(perf_by_id["00999A"]["best_similarity_matches"], [])

    def test_etf_bug6_api_etf_stock_returns_13_key_exposure_superset_for_held_no_kline_stock(self) -> None:
        import backend.main as main_mod
        from backend.services.etf_holdings_loader import stock_etf_exposure
        from scripts.export_static_api import preload_etf_exposure_by_stock

        with tempfile.TemporaryDirectory(prefix="t5_etf_stock_") as tmp:
            db_path = Path(tmp) / "etf_stock.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                db.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('6805', '富世達', '電子零組件業', 'twse')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00981A', '主動統一台股增長', '主動統一台股增長', '統一', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00'),
                          ('00982A', '主動群益台灣強棒', '主動群益台灣強棒', '群益', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                        VALUES
                          ('2026-06-29', '00981A', '6805', '富世達', 5.0, 20000, '2026-06-29T18:00:00'),
                          ('2026-06-30', '00981A', '6805', '富世達', 6.5, 30000, '2026-06-30T18:00:00'),
                          ('2026-06-29', '00982A', '6805', '富世達', 2.0, 5000, '2026-06-29T18:00:00'),
                          ('2026-06-30', '00982A', '2330', '台積電', 10.0, 10000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.commit()

                expected = stock_etf_exposure(db, "6805")
                preloaded = preload_etf_exposure_by_stock(db)
                self.assertIsNotNone(preloaded)
                self.assertEqual(preloaded["6805"], expected)

                def _override_db():
                    yield db

                main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
                try:
                    # 6805 has 0 K-line bars -> /analysis returns 404
                    st_ana, _ = asgi_request_json(main_mod.app, "GET", "/api/stocks/6805/analysis")
                    self.assertEqual(st_ana, 404)

                    # /api/etf/stock/6805 returns 200 with exact 14-key stock_etf_exposure superset (including trend)
                    st_etf, payload = asgi_request_json(main_mod.app, "GET", "/api/etf/stock/6805")
                    self.assertEqual(st_etf, 200)
                    assert_all_finite(self, payload, path="/api/etf/stock/6805")
                    self.assertEqual(payload, expected)
                    expected_keys = {
                        "stock_id",
                        "holder_count",
                        "items",
                        "exited_etf_count",
                        "recent_exits",
                        "total_weight_pct",
                        "net_change_shares",
                        "buying_etf_count",
                        "selling_etf_count",
                        "signal",
                        "top_holdings",
                        "top_buying",
                        "top_selling",
                        "trend",
                    }
                    self.assertEqual(set(payload.keys()), expected_keys)
                    self.assertEqual(payload["holder_count"], 1)
                    self.assertEqual(payload["exited_etf_count"], 1)
                    self.assertEqual(payload["buying_etf_count"], 1)
                    self.assertEqual(payload["selling_etf_count"], 1)
                    self.assertEqual(payload["net_change_shares"], 5000)
                    self.assertEqual(payload["signal"], "net_inflow")
                    self.assertEqual(payload["trend"]["windows"]["1d"]["net_change_shares"], 5000)
                    self.assertEqual(payload["trend"]["windows"]["1d"]["exited_etf_count"], 1)
                    self.assertEqual(payload["trend"]["available_sessions"], 2)
                finally:
                    main_mod.app.dependency_overrides.clear()

    def test_etf_bug7_tracked_universe_isolation_and_minimal_fixture_fallback(self) -> None:
        from backend.services.data_status import stock_data_coverage
        from backend.services.etf_holdings_loader import (
            empty_etf_exposure_payload,
            stock_etf_exposure,
        )
        from backend.services.etf_toolkit import etf_toolkit_payload
        from scripts.export_static_api import preload_etf_exposure_by_stock

        with tempfile.TemporaryDirectory(prefix="t5_etf_scope_") as tmp:
            # Part A: TWSE-classified DB with tracked + untracked inverse/overseas ETFs
            db_a = Path(tmp) / "scoped.db"
            initialize_db_file(db_a)
            with open_db_session(db_a) as db:
                db.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('2330', '台積電', '半導體業', 'twse'),
                               ('2317', '鴻海', '其他電子業', 'twse')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00981A', '主動統一台股增長', '主動統一台股增長', '統一', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00'),
                          ('00632R', '元大台灣50反1', '元大台灣50反1', '元大', '槓桿型及反向型ETF', 0, 1, '2014-10-31', 9000000, '2026-06-30T18:00:00'),
                          ('00952', '凱基台灣AI50海外', '凱基海外', '凱基', '國外成分證券ETF', 0, 0, '2024-09-05', 5000000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                        VALUES
                          ('2026-06-29', '00981A', '2330', '台積電', 8.0, 10000, '2026-06-29T18:00:00'),
                          ('2026-06-30', '00981A', '2330', '台積電', 8.5, 12000, '2026-06-30T18:00:00'),
                          ('2026-06-29', '00632R', '2330', '台積電', 5.0, 50000, '2026-06-29T18:00:00'),
                          ('2026-06-29', '00632R', '2317', '鴻海', 3.0, 30000, '2026-06-29T18:00:00'),
                          ('2026-06-30', '00632R', '2330', '台積電', 5.0, 50000, '2026-06-30T18:00:00'),
                          ('2026-06-30', '00952', '2330', '台積電', 12.0, 80000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.commit()

                exp_2330 = stock_etf_exposure(db, "2330")
                preloaded = preload_etf_exposure_by_stock(db)
                self.assertIsNotNone(preloaded)
                self.assertEqual(preloaded["2330"], exp_2330)
                self.assertEqual([item["etf_id"] for item in exp_2330["items"]], ["00981A"])
                self.assertEqual(exp_2330["holder_count"], 1)
                self.assertEqual(exp_2330["total_weight_pct"], 8.5)

                # Untracked 00632R exit on 2317 must NOT leak
                exp_2317 = stock_etf_exposure(db, "2317")
                self.assertEqual(exp_2317, empty_etf_exposure_payload("2317"))
                self.assertNotIn("2317", preloaded)

                # stock_data_coverage etf_holder_count must also match tracked count == 1
                cov = stock_data_coverage(db, q="2330")
                cov_by_id = {row["stock_id"]: row for row in cov["items"]}
                self.assertEqual(cov_by_id["2330"]["etf_holder_count"], 1)

            # Part B: TWSE-classified DB with ZERO tracked domestic equity ETFs
            db_b = Path(tmp) / "zero_tracked.db"
            initialize_db_file(db_b)
            with open_db_session(db_b) as db:
                db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00632R', '元大台灣50反1', '元大台灣50反1', '元大', '槓桿型及反向型ETF', 0, 1, '2014-10-31', 9000000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                        VALUES ('2026-06-30', '00632R', '2330', '台積電', 5.0, 50000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES
                          ('2026-06-29', '00632R', 3.5, 3.6, 3.4, 3.55, 50000),
                          ('2026-06-30', '00632R', 3.55, 3.65, 3.5, 3.60, 60000)
                        """
                    )
                )
                db.commit()

                self.assertEqual(stock_etf_exposure(db, "2330"), empty_etf_exposure_payload("2330"))
                self.assertEqual(preload_etf_exposure_by_stock(db), {})
                cov_b = stock_data_coverage(db, q="2330")
                self.assertEqual(cov_b["items"][0]["etf_holder_count"], 0)
                tk_b = etf_toolkit_payload(db, as_of=date(2026, 6, 30))
                assert_all_finite(self, tk_b, path="etf_toolkit_zero_tracked_twse")
                self.assertEqual(tk_b["performance"]["items"], [])
                self.assertEqual(tk_b["availability"]["performance"], "unavailable")

            # Part C: Minimal English-fund_type fixture retains backward-compatible unscoped fallback
            db_c = Path(tmp) / "minimal.db"
            initialize_db_file(db_c)
            with open_db_session(db_c) as db:
                db.execute(text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')"))
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00999A', 'Minimal Test', 'Minimal Test', 'Test', 'equity', 1, 1, '2025-01-01', 1000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                        VALUES ('2026-06-30', '00999A', '2330', '台積電', 10.0, 5000, '2026-06-30T18:00:00')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES
                          ('2026-06-29', '00999A', 15.0, 15.2, 14.9, 15.1, 1000),
                          ('2026-06-30', '00999A', 15.1, 15.4, 15.0, 15.3, 1200)
                        """
                    )
                )
                db.commit()

                exp_c = stock_etf_exposure(db, "2330")
                pre_c = preload_etf_exposure_by_stock(db)
                self.assertIsNotNone(pre_c)
                self.assertEqual(pre_c["2330"], exp_c)
                self.assertEqual(exp_c["holder_count"], 1)
                cov_c = stock_data_coverage(db, q="2330")
                self.assertEqual(cov_c["items"][0]["etf_holder_count"], 1)
                tk_c = etf_toolkit_payload(db, as_of=date(2026, 6, 30))
                assert_all_finite(self, tk_c, path="etf_toolkit_minimal_fixture")
                self.assertEqual([item["etf_id"] for item in tk_c["performance"]["items"]], ["00999A"])

    def test_etf_bug10_ai_theme_word_boundary_and_fractional_volume_rejection(self) -> None:
        from backend.services.etf_holdings_loader import etf_recommendations
        from backend.services.etf_toolkit import refresh_etf_price_history

        with tempfile.TemporaryDirectory(prefix="t5_etf_bug10_") as tmp:
            db_path = Path(tmp) / "bug10.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                db.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00905', 'FT Taiwan Smart', 'FT Taiwan Smart', '富蘭克林', '國內成分證券股票ETF', 0, 1, '2022-04-21', 500000, '2026-06-30T18:00:00'),
                          ('00906', '國泰TAIEX加權', '國泰TAIEX加權', '國泰', '國內成分證券股票ETF', 0, 1, '2022-04-21', 500000, '2026-06-30T18:00:00'),
                          ('00952', '凱基台灣AI50', '凱基台灣AI50', '凱基', '國內成分證券股票ETF', 0, 1, '2024-09-05', 500000, '2026-06-30T18:00:00'),
                          ('00953', '富邦AI智能', '富邦AI智能', '富邦', '國內成分證券股票ETF', 0, 1, '2024-09-05', 500000, '2026-06-30T18:00:00')
                        """
                    )
                )
                for eid in ("00905", "00906", "00952", "00953"):
                    db.execute(
                        text(
                            """
                            INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                            VALUES ('2026-06-30', :eid, '2330', '台積電', 50.0, 10000, '2026-06-30T18:00:00')
                            """
                        ),
                        {"eid": eid},
                    )
                db.commit()

                recs = etf_recommendations(db, limit=50)
                theme_by_id = {row["etf_id"]: row["theme"] for row in recs["items"]}
                # "TAIWAN" and "TAIEX" must NOT falsely trigger "AI 與算力"
                self.assertNotEqual(theme_by_id["00905"], "AI 與算力")
                self.assertNotEqual(theme_by_id["00906"], "AI 與算力")
                # Genuine AI tokens ("AI50", "AI智能") MUST still match "AI 與算力"
                self.assertEqual(theme_by_id["00952"], "AI 與算力")
                self.assertEqual(theme_by_id["00953"], "AI 與算力")

                # Fractional volume 0.5 must be rejected (never truncated to volume=0 in kline_technical):
                # - 00905 has valid target bar (volume=120) and fractional prior bar (volume=0.5) -> only 2026-06-30 written
                # - 00906 has ONLY fractional target bar (volume=0.5) -> 0 rows written (never volume=0)
                def _fake_stock_day(etf_id: str, start: date, end: date):
                    if etf_id == "00905":
                        return [
                            {"date": "2026-06-29", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 0.5},
                            {"date": "2026-06-30", "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.4, "volume": 120},
                        ]
                    return [
                        {"date": "2026-06-30", "open": 20.0, "high": 20.5, "low": 19.8, "close": 20.2, "volume": 0.5},
                    ]

                with patch("backend.services.public_data_loader._fetch_twse_stock_day", side_effect=_fake_stock_day):
                    refresh_res = refresh_etf_price_history(
                        db,
                        etf_ids=["00905", "00906"],
                        as_of=date(2026, 6, 30),
                        max_workers=1,
                    )

                self.assertFalse(refresh_res["coverage_ok"])
                vol_rows_905 = db.execute(
                    text("SELECT date, volume FROM kline_technical WHERE stock_id = '00905' ORDER BY date")
                ).fetchall()
                self.assertEqual([(str(r[0]), int(r[1])) for r in vol_rows_905], [("2026-06-30", 120)])
                vol_rows_906 = db.execute(
                    text("SELECT date, volume FROM kline_technical WHERE stock_id = '00906' ORDER BY date")
                ).fetchall()
                self.assertEqual(vol_rows_906, [])
                zero_vol = db.execute(
                    text("SELECT COUNT(*) FROM kline_technical WHERE stock_id IN ('00905', '00906') AND volume <= 0")
                ).scalar()
                self.assertEqual(int(zero_vol or 0), 0)

    def test_etf_gap5_ensure_history_job_fails_closed_on_zero_of_n_even_without_toolkit(self) -> None:
        import backend.database as db_mod
        import backend.main as main_mod

        with tempfile.TemporaryDirectory(prefix="t5_etf_gap5_") as tmp:
            db_path = Path(tmp) / "gap5.db"
            iso_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
            init_schema_on_engine(iso_engine)
            IsoSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=iso_engine)

            seed = IsoSessionLocal()
            try:
                seed.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00981A', '主動統一台股增長', '主動統一台股增長', '統一', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00'),
                          ('0050', '元大台灣50', '元大台灣50', '元大', '國內成分證券股票ETF', 0, 1, '2003-06-30', 5000000, '2026-06-30T18:00:00')
                        """
                    )
                )
                seed.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES ('2026-06-30', '2330', 1000.0, 1010.0, 995.0, 1005.0, 15000)
                        """
                    )
                )
                seed.commit()
            finally:
                seed.close()

            def _poll(job_id: str) -> dict:
                deadline = time.monotonic() + 10.0
                last = {}
                while time.monotonic() < deadline:
                    st, body = asgi_request_json(main_mod.app, "GET", f"/api/jobs/{job_id}")
                    if st == 200 and isinstance(body, dict):
                        last = body
                        if str(body.get("status") or "").lower() in {"completed", "failed"}:
                            return last
                    time.sleep(0.05)
                self.fail(f"Job {job_id} did not finish in time: {last}")

            total_fail_load = {
                "etf_requested": 2,
                "etf_loaded": 0,
                "holdings_upserted": 0,
                "failed": [
                    {"etf_id": "00981A", "error": "MoneyDJ 503"},
                    {"etf_id": "0050", "error": "MoneyDJ 503"},
                ],
            }

            with ExitStack() as stack:
                stack.callback(iso_engine.dispose)
                stack.enter_context(patch.object(db_mod, "SessionLocal", IsoSessionLocal))
                stack.enter_context(patch.object(main_mod, "import_github_active_etf_history", return_value={"status": "ok"}))
                stack.enter_context(patch.object(main_mod, "load_etf_holdings", return_value=total_fail_load))
                stack.enter_context(
                    patch.object(
                        main_mod,
                        "refresh_etf_price_history",
                        return_value={"status": "success", "coverage_ok": True, "rows_upserted": 2},
                    )
                )
                stack.enter_context(
                    patch.object(
                        main_mod,
                        "load_etf_dividend_calendar",
                        return_value={"status": "success", "covered_etfs": 2, "tracked_etfs": 2},
                    )
                )

                # Case 1: include_toolkit=false with 0/2 holdings load -> MUST fail closed
                st1, b1 = asgi_request_json(
                    main_mod.app,
                    "POST",
                    "/api/etf/ensure-history-job",
                    query_string="include_toolkit=false",
                )
                self.assertEqual(st1, 200)
                job1 = _poll(str(b1["job_id"]))
                assert_all_finite(self, job1, path="ensure_history_job_no_toolkit_fail")
                self.assertEqual(job1["status"], "failed")
                self.assertIsInstance(job1["result"], dict)
                self.assertEqual(job1["result"]["status"], "failed")
                self.assertTrue(job1["result"]["errors"])
                self.assertIn("00981A", str(job1["error"]))
                self.assertEqual(job1["result"]["moneydj_load"]["etf_loaded"], 0)
                # Strict finite JSON check
                json.dumps(job1, allow_nan=False)

                # Case 2: include_toolkit=true with 0/2 holdings load (even if price/div succeed) -> MUST fail closed
                st2, b2 = asgi_request_json(
                    main_mod.app,
                    "POST",
                    "/api/etf/ensure-history-job",
                    query_string="include_toolkit=true",
                )
                self.assertEqual(st2, 200)
                job2 = _poll(str(b2["job_id"]))
                assert_all_finite(self, job2, path="ensure_history_job_with_toolkit_fail")
                self.assertEqual(job2["status"], "failed")
                self.assertEqual(job2["result"]["status"], "failed")
                self.assertTrue(job2["result"]["errors"])
                self.assertIn("all 2 requested ETFs", str(job2["error"]))

    def test_etf_r2_bug2_load_holdings_job_fails_closed_on_zero_of_n_and_completes_on_partial(self) -> None:
        import backend.database as db_mod
        import backend.main as main_mod

        with tempfile.TemporaryDirectory(prefix="t5_etf_r2_bug2_") as tmp:
            db_path = Path(tmp) / "r2_bug2.db"
            iso_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
            init_schema_on_engine(iso_engine)
            IsoSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=iso_engine)

            seed = IsoSessionLocal()
            try:
                seed.execute(
                    text(
                        """
                        INSERT INTO etf_basic(
                          etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                          listed_date, units_outstanding, updated_at
                        ) VALUES
                          ('00981A', '主動統一台股增長', '主動統一台股增長', '統一', '主動式股票型ETF', 1, 1, '2025-05-01', 100000, '2026-06-30T18:00:00'),
                          ('0050', '元大台灣50', '元大台灣50', '元大', '國內成分證券股票ETF', 0, 1, '2003-06-30', 5000000, '2026-06-30T18:00:00')
                        """
                    )
                )
                seed.commit()
            finally:
                seed.close()

            def _poll(job_id: str) -> dict:
                deadline = time.monotonic() + 10.0
                last = {}
                while time.monotonic() < deadline:
                    st, body = asgi_request_json(main_mod.app, "GET", f"/api/jobs/{job_id}")
                    if st == 200 and isinstance(body, dict):
                        last = body
                        if str(body.get("status") or "").lower() in {"completed", "failed"}:
                            return last
                    time.sleep(0.05)
                self.fail(f"Job {job_id} did not finish in time: {last}")

            def _override_db():
                s = IsoSessionLocal()
                try:
                    yield s
                finally:
                    s.close()

            total_fail_load = {
                "etf_requested": 2,
                "etf_loaded": 0,
                "holdings_upserted": 0,
                "elapsed_sec": float("nan"),
                "failed": [
                    {"etf_id": "00981A", "error": "MoneyDJ 503"},
                    {"etf_id": "0050", "error": "MoneyDJ 503"},
                ],
            }
            partial_ok_load = {
                "etf_requested": 2,
                "etf_loaded": 1,
                "holdings_upserted": 35,
                "elapsed_sec": 1.25,
                "failed": [
                    {"etf_id": "0050", "error": "MoneyDJ timeout"},
                ],
            }

            with ExitStack() as stack:
                stack.callback(iso_engine.dispose)
                stack.callback(main_mod.app.dependency_overrides.clear)
                main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
                stack.enter_context(patch.object(db_mod, "SessionLocal", IsoSessionLocal))

                # Case 1: 0/2 total outage MUST fail closed with diagnostic result & strictly finite JSON
                with patch.object(main_mod, "load_etf_holdings", return_value=total_fail_load):
                    st1, b1 = asgi_request_json(main_mod.app, "POST", "/api/etf/load-holdings")
                    self.assertEqual(st1, 200)
                    job1 = _poll(str(b1["job_id"]))

                assert_all_finite(self, job1, path="load_holdings_zero_of_two")
                json.dumps(job1, allow_nan=False)
                self.assertEqual(job1["status"], "failed")
                self.assertTrue(str(job1["error"] or "").strip())
                self.assertIn("all 2 requested ETFs", str(job1["error"]))
                self.assertIn("00981A", str(job1["error"]))
                self.assertIsInstance(job1["result"], dict)
                self.assertEqual(job1["result"]["etf_requested"], 2)
                self.assertEqual(job1["result"]["etf_loaded"], 0)
                self.assertIsNone(job1["result"]["elapsed_sec"])

                # Case 2: 1/2 partial success MUST complete cleanly with sanitized result
                with patch.object(main_mod, "load_etf_holdings", return_value=partial_ok_load):
                    st2, b2 = asgi_request_json(main_mod.app, "POST", "/api/etf/load-holdings")
                    self.assertEqual(st2, 200)
                    job2 = _poll(str(b2["job_id"]))

                assert_all_finite(self, job2, path="load_holdings_partial_one_of_two")
                json.dumps(job2, allow_nan=False)
                self.assertEqual(job2["status"], "completed")
                self.assertIsNone(job2["error"])
                self.assertIsInstance(job2["result"], dict)
                self.assertEqual(job2["result"]["etf_loaded"], 1)
                self.assertEqual(job2["result"]["holdings_upserted"], 35)


if __name__ == "__main__":
    unittest.main()
