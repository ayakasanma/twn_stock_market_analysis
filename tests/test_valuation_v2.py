from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.data_quality import audit_valuation_data, latest_valuation_quality_audit
from backend.services.db_migrations import apply_sqlite_readonly_pragmas, run_migrations
from backend.services.eps_loader import (
    OPENAPI_EPS_URLS,
    _parse_openapi_quarter,
    load_latest_eps_openapi,
    load_real_eps_mops,
)
from backend.services.financial_loader import (
    _decode_mops_csv_bytes,
    _fetch_tpex_per_map,
    _fetch_twse_monthly_revenue,
    _fetch_twse_per_map,
    _load_eps_by_per_quarter,
    _parse_twse_monthly_csv,
    _pick_eps_from_fs,
    _recalc_monthly_revenue_yoy,
    load_latest_monthly_revenue,
)
from backend.services.refresh_pipeline import ensure_valuation_inputs
from backend.services.sinotrade_market_loader import _parse_dj_quarterly_eps_html
from backend.services.valuation_engine import (
    TIERS,
    _ttm_eps_at,
    build_monthly_pe,
    estimate_eps,
    get_valuation,
    list_valuations,
    rebuild_valuation_snapshot,
    robust_six_anchors,
    valid_price_anchors,
    valuation_detail_index,
)
from backend.services.valuation_inputs import (
    _parse_optional_dividend_year,
    _roc_date,
    approved_consensus,
    approved_consensus_map,
    catalyst_scenarios,
    latest_capital,
    latest_daily_market_valuation,
    latest_daily_market_valuation_map,
    sync_capital_snapshots,
    sync_curated_valuation_inputs,
    sync_daily_market_valuation,
)


class ValuationMathTests(unittest.TestCase):
    def test_robust_six_anchors_accepts_twenty_months(self):
        anchors = robust_six_anchors([10 + idx for idx in range(20)])
        self.assertIsNotNone(anchors)
        self.assertEqual(len(anchors or []), 6)
        self.assertTrue(all((anchors or [])[idx] < (anchors or [])[idx + 1] for idx in range(5)))

    def test_missing_values_never_become_zero_anchors(self):
        self.assertIsNone(robust_six_anchors([None, 0, -3, 10]))

    def test_rounded_zero_or_duplicate_price_anchors_are_rejected(self):
        self.assertFalse(valid_price_anchors([0.0, 0.0, 0.01, 0.01, 0.01, 0.01]))
        self.assertTrue(valid_price_anchors([10, 20, 30, 40, 50, 60]))


class ValuationEngineV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        run_migrations(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_basic (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_theme_cache (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT,
                      precise_group TEXT, hot_tags TEXT, updated_at TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date TEXT NOT NULL, stock_id TEXT NOT NULL, close REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            stocks = [
                {"sid": "2330", "name": "台積電", "industry": "半導體業", "group": "晶圓代工"},
                {"sid": "2465", "name": "麗臺", "industry": "電腦及週邊設備業", "group": "AI伺服器"},
                {"sid": "3363", "name": "上詮", "industry": "通信網路業", "group": "光通訊-CPO"},
            ]
            stocks.extend(
                {"sid": f"8{idx:03d}", "name": f"同業{idx}", "industry": "通信網路業", "group": "光通訊-CPO"}
                for idx in range(1, 9)
            )
            conn.execute(
                text("INSERT INTO stock_basic(stock_id,name,industry) VALUES(:sid,:name,:industry)"),
                stocks,
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id,name,industry,precise_group,hot_tags,updated_at)
                    VALUES(:sid,:name,:industry,:group,'[]','2026-07-11')
                    """
                ),
                stocks,
            )
            conn.execute(
                text("INSERT INTO kline_technical(date,stock_id,close) VALUES('2026-07-10',:sid,:close)"),
                [
                    {"sid": "2330", "close": 2415},
                    {"sid": "2465", "close": 89.5},
                    {"sid": "3363", "close": 608},
                    *[{"sid": f"8{idx:03d}", "close": 40 + idx * 5} for idx in range(1, 9)],
                ],
            )
            eps_rows = []
            for sid, values in {
                "2330": [16.0, 18.0, 19.0, 22.08],
                "2465": [0.24, 0.27, -0.43, 1.15],
                "3363": [-0.20, -0.25, -0.22, -0.21],
            }.items():
                for idx, eps in enumerate(values, start=1):
                    year = 2025 if idx < 4 else 2026
                    quarter = idx + 1 if idx < 4 else 1
                    eps_rows.append(
                        {
                            "date": f"{year}-{quarter * 3:02d}-28",
                            "sid": sid,
                            "eps": eps,
                            "year": year,
                            "quarter": quarter,
                        }
                    )
            conn.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date,stock_id,eps_basic,eps_diluted,source,year,quarter,updated_at)
                    VALUES(:date,:sid,:eps,:eps,'fixture',:year,:quarter,'2026-07-11')
                    """
                ),
                eps_rows,
            )
            pe_rows = []
            for idx in range(60):
                pe_rows.append({"ym": f"{2021 + idx // 12}-{idx % 12 + 1:02d}", "sid": "2330", "pe": 15 + idx * 0.25})
            for idx in range(20):
                pe_rows.append({"ym": f"{2024 + idx // 12}-{idx % 12 + 1:02d}", "sid": "2465", "pe": 10 + idx * 0.5})
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_pe(ym,stock_id,close_avg,ttm_eps,pe,updated_at)
                    VALUES(:ym,:sid,100,5,:pe,'2026-07-11')
                    """
                ),
                pe_rows,
            )
            revenue_rows = []
            for idx in range(12):
                ry = 2025 + ((6 + idx) // 12)
                rm = ((6 + idx) % 12) + 1
                rev_date = f"{ry:04d}-{rm:02d}-28"
                revenue_rows.append(
                    {"date": rev_date, "sid": "3363", "revenue": 160_000, "ry": ry, "rm": rm}
                )
                for peer_idx in range(1, 9):
                    revenue_rows.append(
                        {
                            "date": rev_date,
                            "sid": f"8{peer_idx:03d}",
                            "revenue": 80_000 + peer_idx * 5_000,
                            "ry": ry,
                            "rm": rm,
                        }
                    )
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_revenue(date,stock_id,revenue,revenue_year,revenue_month,yoy_pct,updated_at)
                    VALUES(:date,:sid,:revenue,:ry,:rm,10,'2026-07-11')
                    """
                ),
                revenue_rows,
            )
            capital_rows = [
                {"sid": "3363", "shares": 113_640_567},
                *[{"sid": f"8{idx:03d}", "shares": 100_000_000} for idx in range(1, 9)],
            ]
            conn.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot(
                      date,stock_id,issued_common_shares,diluted_shares,source_name,source_url,updated_at
                    ) VALUES('2026-07-11',:sid,:shares,:shares,'fixture','https://example.test','2026-07-11')
                    """
                ),
                capital_rows,
            )

    def test_consensus_uses_distinct_approved_sources(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            consensus = approved_consensus(db, "2330", date(2026, 7, 11))
        self.assertIsNotNone(consensus)
        self.assertEqual(consensus["source_count"], 3)
        self.assertEqual(consensus["median_eps"], 130.72)
        self.assertTrue(consensus["is_recommended"])

    def test_regression_stocks_use_expected_valuation_path(self):
        with Session(self.engine) as db:
            result = rebuild_valuation_snapshot(db, date(2026, 7, 11))
            self.assertEqual(result["stocks"], 11)
            lite = get_valuation(db, "2465", date(2026, 7, 11))
            wave = get_valuation(db, "3363", date(2026, 7, 11))
            tsmc = get_valuation(db, "2330", date(2026, 7, 11))

        self.assertEqual(lite["snapshot"]["status"], "ok_own_pe")
        self.assertEqual(lite["primary_valuation"]["band_metric"], "pe")
        self.assertTrue(all(value > 0 for value in lite["primary_valuation"]["price_boundaries"]))

        self.assertEqual(wave["snapshot"]["status"], "ok_peer_ps")
        self.assertEqual(wave["primary_valuation"]["band_metric"], "ps")
        self.assertTrue(all(value is None for value in wave["pe_quantiles"]))
        self.assertEqual(len(wave["catalyst_scenarios"]), 1)
        self.assertIn("不影響自動推薦", wave["catalyst_scenarios"][0]["warning"])

        self.assertEqual(tsmc["snapshot"]["forecast_method"], "analyst_consensus")
        self.assertEqual(tsmc["snapshot"]["forecast_eps"], 130.72)
        self.assertIn(tsmc["snapshot"]["tier"], {"特價", "便宜"})

        for payload in (lite, wave, tsmc):
            bounds = payload["primary_valuation"]["price_boundaries"]
            self.assertTrue(all(bounds[idx] < bounds[idx + 1] for idx in range(len(bounds) - 1)))

    def test_expired_consensus_does_not_drive_recommendation(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            db.execute(
                text("UPDATE forward_eps_estimate SET published_at='2025-01-01' WHERE stock_id='2330'")
            )
            db.commit()
            self.assertIsNone(approved_consensus(db, "2330", date(2026, 7, 11)))

    def test_pending_and_small_samples_never_become_recommended(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            db.execute(
                text("UPDATE forward_eps_estimate SET review_status='pending' WHERE institution='兆豐國際投顧'")
            )
            db.commit()
            consensus = approved_consensus(db, "2330", date(2026, 7, 11))
        self.assertIsNotNone(consensus)
        self.assertEqual(consensus["source_count"], 2)
        self.assertFalse(consensus["is_recommended"])


class ValuationAccuracyV2Tests(unittest.TestCase):
    def _new_engine(self, db_path: Path | None = None):
        url = f"sqlite+pysqlite:///{db_path}" if db_path is not None else "sqlite+pysqlite:///:memory:"
        engine = create_engine(url)
        run_migrations(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS stock_basic (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, type TEXT, list_date TEXT, updated_at TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS stock_theme_cache (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT,
                      precise_group TEXT, hot_tags TEXT, updated_at TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS kline_technical (
                      date TEXT NOT NULL, stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
        return engine

    # ---- V-ACC-01: Strict 4Q Contiguous TTM, Staleness, pe_implied Exclusion & Backfill Trigger ----
    def test_ttm_requires_four_strictly_contiguous_non_stale_quarters_and_excludes_pe_implied(self):
        as_of = date(2026, 7, 11)
        # Positive control: 4 contiguous quarters 2025Q2..2026Q1
        df_ok = pd.DataFrame(
            [
                {"date": pd.Timestamp("2025-06-30"), "eps": 2.0, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": 2.5, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 3.0, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 3.5, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        self.assertAlmostEqual(_ttm_eps_at(df_ok, as_of), 11.0, places=4)

        # Fewer than 4 quarters -> None
        self.assertIsNone(_ttm_eps_at(df_ok.iloc[:3], as_of))
        self.assertIsNone(_ttm_eps_at(df_ok.iloc[:1], as_of))

        # Gap in quarter sequence (missing 2025Q3) -> None
        df_gap = pd.DataFrame(
            [
                {"date": pd.Timestamp("2025-03-31"), "eps": 2.0, "year": 2025, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2025-06-30"), "eps": 2.0, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 2.0, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 2.0, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        self.assertIsNone(_ttm_eps_at(df_gap, as_of))

        # Stale >2 quarters behind statutory latest (2024Q1 on 2026-07-11) -> None
        df_stale = pd.DataFrame(
            [
                {"date": pd.Timestamp("2023-06-30"), "eps": 2.0, "year": 2023, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2023-09-30"), "eps": 2.0, "year": 2023, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2023-12-31"), "eps": 2.0, "year": 2023, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2024-03-31"), "eps": 2.0, "year": 2024, "quarter": 1, "source": "mops"},
            ]
        )
        self.assertIsNone(_ttm_eps_at(df_stale, as_of))

        # pe_implied rows excluded even when 4 contiguous quarters exist
        df_pe_imp = df_ok.copy()
        df_pe_imp["source"] = "pe_implied"
        self.assertIsNone(_ttm_eps_at(df_pe_imp, as_of))

        # Minimal schema (no year/quarter/source columns) derives (y, q) from date
        df_min = df_ok[["date", "eps"]].copy()
        self.assertAlmostEqual(_ttm_eps_at(df_min, as_of), 11.0, places=4)

        # build_monthly_pe writes close_avg with ttm_eps=None, pe=None when <4Q or gapped
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','台積電','半導體業'), ('2317','鴻海','其他電子業')"))
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-06-15', '2330', 110, 112, 108, 110.0, 2000),
                      ('2026-06-15', '2317', 100, 102, 98, 100.0, 2000)
                    """
                )
            )
            for qd, y, q, ev in [("2025-06-30", 2025, 2, 2.0), ("2025-09-30", 2025, 3, 2.5), ("2025-12-31", 2025, 4, 3.0), ("2026-03-31", 2026, 1, 3.5)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', :e, :y, :q, 'mops')"),
                    {"d": qd, "e": ev, "y": y, "q": q},
                )
            # 2317 has only 3 quarters -> close_avg written, ttm_eps=None, pe=None
            for qd, y, q in [("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2317', 2.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
        with Session(engine) as db:
            build_monthly_pe(db, years=5, as_of=as_of)
            rows = {
                r[0]: (r[1], r[2], r[3])
                for r in db.execute(
                    text("SELECT stock_id, close_avg, ttm_eps, pe FROM monthly_pe WHERE ym='2026-06'")
                ).fetchall()
            }
        self.assertAlmostEqual(rows["2330"][0], 110.0)
        self.assertAlmostEqual(rows["2330"][1], 11.0)
        self.assertAlmostEqual(rows["2330"][2], 10.0)
        self.assertAlmostEqual(rows["2317"][0], 100.0)
        self.assertIsNone(rows["2317"][1])
        self.assertIsNone(rows["2317"][2])
        engine.dispose()

    def test_ensure_valuation_inputs_triggers_mops_sinotrade_and_daily_market_valuation(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, list_date) VALUES
                      ('2330', '台積電', '半導體業', '1994-09-05'),
                      ('2317', '鴻海', '其他電子業', '1991-06-18'),
                      ('8358', '金居', '電子零組件業', '2010-09-29'),
                      ('6770', '新股IPO', '半導體業', '2024-06-01')
                    """
                )
            )
            conn.execute(
                text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', '2330', 1000, 1010, 990, 1000, 5000)")
            )
            # 2330: 16 real quarters ending 2026-03-31 -> already deep & fresh
            for idx in range(16):
                y = 2022 + ((idx + 1) // 4)
                q = ((idx + 1) % 4) + 1
                mm, dd = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 10.0, :y, :q, 'mops')"),
                    {"d": f"{y:04d}-{mm:02d}-{dd:02d}", "y": y, "q": q},
                )
            # 2317: only 8 real quarters -> shallow (<16) -> must trigger backfill!
            for idx in range(8):
                y = 2024 + ((idx + 1) // 4)
                q = ((idx + 1) % 4) + 1
                mm, dd = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2317', 2.5, :y, :q, 'sinotrade')"),
                    {"d": f"{y:04d}-{mm:02d}-{dd:02d}", "y": y, "q": q},
                )
            # 8358: contaminated by pe_implied -> must trigger backfill!
            conn.execute(
                text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES ('2026-03-31', '8358', 8.0, 2026, 1, 'pe_implied')")
            )
            # 6770: listed 2024-06-01 (~2y old -> target_depth ~7) with 8 real quarters -> already satisfies IPO cap!
            for idx in range(8):
                y = 2024 + ((idx + 1) // 4)
                q = ((idx + 1) % 4) + 1
                mm, dd = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '6770', 1.5, :y, :q, 'sinotrade')"),
                    {"d": f"{y:04d}-{mm:02d}-{dd:02d}", "y": y, "q": q},
                )

        captured_sino_ids: list[str] = []
        captured_mv_as_of: list[date | None] = []
        captured_mpe_as_of: list[date | None] = []

        def fake_mv(db, as_of=None, timeout=30):
            captured_mv_as_of.append(as_of)
            return {"rows": 4, "twse_rows": 3, "tpex_rows": 1, "errors": []}

        def fake_sino(db, sids, **kwargs):
            captured_sino_ids.extend(sids)
            return {"stocks_requested": len(sids), "stocks_loaded": len(sids), "rows_upserted": len(sids) * 20, "failed_count": 0, "failed": []}

        def fake_mpe(db, years=5, as_of=None):
            captured_mpe_as_of.append(as_of)
            return {"rows_upserted": 10, "stocks": 4}

        with Session(engine) as db:
            with patch("backend.services.refresh_pipeline.taipei_today", return_value=date(2026, 7, 11)), \
                 patch("backend.services.refresh_pipeline.sync_curated_valuation_inputs", return_value={"approved_estimates": 0, "approved_catalysts": 0}), \
                 patch("backend.services.refresh_pipeline.discover_forward_eps_candidates", return_value={"discovered": 0}), \
                 patch("backend.services.refresh_pipeline.sync_capital_snapshots", return_value={"rows": 0, "errors": []}), \
                 patch("backend.services.refresh_pipeline.sync_daily_market_valuation", side_effect=fake_mv), \
                 patch("backend.services.refresh_pipeline.load_latest_monthly_revenue", return_value={"rows_upserted": 0}), \
                 patch("backend.services.refresh_pipeline.load_real_eps_mops", side_effect=RuntimeError("mops waf")) as mock_mops, \
                 patch("backend.services.refresh_pipeline.load_real_eps_sinotrade", side_effect=fake_sino), \
                 patch("backend.services.refresh_pipeline.build_monthly_pe", side_effect=fake_mpe):
                res = ensure_valuation_inputs(db)

        self.assertEqual(captured_mv_as_of, [date(2026, 7, 10)])
        self.assertEqual(captured_mpe_as_of, [date(2026, 7, 10)])
        mock_mops.assert_called_once()
        self.assertEqual(res["mops_backfill"]["status"], "failed")
        self.assertEqual(res["pe_implied_stocks_before"], 1)
        self.assertEqual(set(captured_sino_ids), {"2317", "8358"})
        self.assertNotIn("2330", captured_sino_ids)
        self.assertNotIn("6770", captured_sino_ids)
        engine.dispose()

    # ---- V-ACC-02: OpenAPI 12 Templates, Cumulative YTD Subtraction, Precedence & Loaders ----
    def test_load_latest_eps_openapi_12_templates_ytd_subtraction_zero_eps_and_precedence(self):
        self.assertEqual(len(OPENAPI_EPS_URLS), 12)
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at) VALUES
                      ('2026-03-31', '2330', 22.07, 22.00, 'mops', 2026, 1, '2026-05-15'),
                      ('2026-06-30', '2330', 27.25, 27.20, 'mops', 2026, 2, '2026-08-14'),
                      ('2026-09-30', '2330', 30.00, 29.50, 'sinotrade', 2026, 3, '2026-11-14'),
                      ('2026-03-31', '8358', 2.05, NULL, 'sinotrade', 2026, 1, '2026-05-15'),
                      ('2026-06-30', '8358', 2.16, NULL, 'sinotrade', 2026, 2, '2026-08-14')
                    """
                )
            )

        payload_by_url = {
            "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci": [
                {"公司代號": "2330", "年度": "115", "季別": "3", "基本每股盈餘（元）": "78.75"},
                {"公司代號": "6547", "年度": "115", "季別": "1", "基本每股盈餘（元）": 0.0},
                {"公司代號": "9103", "年度": "115", "季別": "1", "基本每股盈餘（元）": "1.20"},
            ],
            "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh": [
                # Missing 2026Q1 in DB -> MUST refuse writing cumulative Q2!
                {"公司代號": "2881", "年度": "115", "季別": "2", "基本每股盈餘（元）": "5.40"},
            ],
            "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci": [
                # Live-verified TPEx schema: SecuritiesCompanyCode / Year / Season
                {"SecuritiesCompanyCode": "8358", "Year": "115", "Season": "3", "基本每股盈餘（元）": "6.62"},
            ],
        }

        def fake_get(url, **kwargs):
            if url.endswith("_mim"):
                raise RuntimeError("simulated exchange timeout")
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = payload_by_url.get(url, [])
            return resp

        with Session(engine) as db:
            with patch("backend.services.eps_loader.requests.get", side_effect=fake_get):
                res = load_latest_eps_openapi(db)
            rows = {
                (str(r[0]), int(r[3]), int(r[4])): (float(r[1]), r[2], str(r[5]))
                for r in db.execute(
                    text("SELECT stock_id, eps_basic, eps_diluted, year, quarter, source FROM quarterly_eps")
                ).fetchall()
            }

        self.assertEqual(res["templates_fetched"], 10)
        self.assertEqual(res["templates_failed"], 2)
        self.assertEqual(res["skipped_missing_prior"], 1)
        # 2330 verified sinotrade Q3 + eps_diluted NEVER overwritten by twse_openapi
        self.assertEqual(rows[("2330", 2026, 3)], (30.0, 29.5, "sinotrade"))
        # 8358 TPEx Q3 cumulative 6.62 - (2.05 + 2.16) = 2.41
        self.assertAlmostEqual(rows[("8358", 2026, 3)][0], 2.41, places=4)
        self.assertEqual(rows[("8358", 2026, 3)][2], "twse_openapi")
        # 6547 numeric 0.0 preserved
        self.assertEqual(rows[("6547", 2026, 1)][0], 0.0)
        # 2881 Q2 refused (missing Q1) & 9103 TDR skipped
        self.assertNotIn(("2881", 2026, 2), rows)
        self.assertNotIn(("9103", 2026, 1), rows)
        engine.dispose()

    def test_load_real_eps_mops_waf_circuit_breaker_exits_early(self):
        engine = self._new_engine()
        with Session(engine) as db:
            with patch("backend.services.eps_loader._mops_session", return_value=MagicMock()), \
                 patch("backend.services.eps_loader._fetch_mops_quarter", return_value=[]) as mock_fetch, \
                 patch("backend.services.eps_loader.time.sleep"):
                res = load_real_eps_mops(db, years=5)
        self.assertEqual(mock_fetch.call_count, 4)
        self.assertEqual(res["status"], "unreachable_or_blocked")
        self.assertEqual(res["rows_upserted"], 0)
        engine.dispose()

    def test_financial_loader_per_noop_twse_tpex_parsers_pick_eps_and_rev_yoy(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','台積電','半導體業'), ('8358','金居','電子零組件業')"))
            conn.execute(
                text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter) VALUES ('2026-03-31', '2330', 12.34, 'sinotrade', 2026, 1)")
            )
            conn.execute(
                text("INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) VALUES ('2025-05-01', '2330', 200000, 2025, 5, 10.0)")
            )
        with Session(engine) as db:
            # 1. _load_eps_by_per_quarter writes 0 rows and preserves real EPS
            written = _load_eps_by_per_quarter(db, date(2026, 3, 1), date(2026, 4, 1))
            self.assertEqual(written, 0)
            eps_rows = db.execute(text("SELECT stock_id, eps_basic, source FROM quarterly_eps")).fetchall()
            self.assertEqual(len(eps_rows), 1)
            self.assertEqual(eps_rows[0], ("2330", 12.34, "sinotrade"))

            # 2. load_latest_monthly_revenue recalculates missing YoY immediately
            rev_resp = MagicMock()
            rev_resp.raise_for_status.return_value = None
            rev_resp.json.return_value = [
                {"公司代號": "2330", "資料年月": "11505", "營業收入-當月營收": "300000", "營業收入-去年同月增減(%)": "-"},
            ]
            with patch("backend.services.financial_loader.requests.get", return_value=rev_resp):
                rev_res = load_latest_monthly_revenue(db)
            self.assertGreaterEqual(rev_res["yoy_updated"], 1)
            yoy_val = db.execute(
                text("SELECT yoy_pct FROM monthly_revenue WHERE stock_id='2330' AND date='2026-05-01'")
            ).scalar()
            self.assertAlmostEqual(float(yoy_val), 50.0, places=4)

        # 3. _fetch_twse_per_map reads r[5] (本益比) NOT r[4] (股利年度=114), with weekend fallback
        called_twse_dates: list[str] = []

        def fake_twse_get(url, params=None, **kwargs):
            called_twse_dates.append(params["date"])
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if params["date"] == "20260529":
                resp.json.return_value = {
                    "stat": "OK",
                    "fields": ["證券代號", "證券名稱", "收盤價", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
                    "data": [["2330", "台積電", "1000", "1.50", "114", "18.50", "6.20", "115Q1"]],
                }
            else:
                resp.json.return_value = {"stat": "很抱歉，沒有符合條件的資料!"}
            return resp

        with patch("backend.services.financial_loader.requests.get", side_effect=fake_twse_get):
            twse_map = _fetch_twse_per_map(date(2026, 5, 31))  # Sunday -> falls back to Friday 20260529
        self.assertEqual(called_twse_dates, ["20260529"])
        self.assertAlmostEqual(twse_map["2330"], 18.5, places=4)

        # 4. _fetch_tpex_per_map parses list-of-lists data with weekend fallback
        def fake_tpex_get(url, params=None, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if params["d"] == "115/05/29":
                resp.json.return_value = {
                    "tables": [
                        {
                            "fields": ["股票代號", "公司名稱", "本益比", "每股股利", "股利年度", "殖利率(%)", "股價淨值比", "財報年/季"],
                            "data": [
                                ["8358", "金居", "22.40", "3.00", 114, "4.20", "3.10", "115Q1"],
                                ["1569", "濱川", "N/A", "0", 114, "0.00", "2.10", "115Q1"],
                            ],
                        }
                    ]
                }
            else:
                resp.json.return_value = {"tables": []}
            return resp

        with patch("backend.services.financial_loader.requests.get", side_effect=fake_tpex_get):
            tpex_map = _fetch_tpex_per_map(date(2026, 5, 31))
        self.assertAlmostEqual(tpex_map["8358"], 22.4, places=4)
        self.assertNotIn("1569", tpex_map)

        # 5. _pick_eps_from_fs deterministic priority (never .max() inflating with 繼續營業/稅前)
        fs_df = pd.DataFrame(
            [
                {"date": "2026-03-31", "stock_id": "2330", "type": "稅前每股盈餘", "value": 12.0},
                {"date": "2026-03-31", "stock_id": "2330", "type": "繼續營業單位基本每股盈餘", "value": 9.5},
                {"date": "2026-03-31", "stock_id": "2330", "type": "基本每股盈餘", "value": 3.2},
                {"date": "2026-03-31", "stock_id": "2330", "type": "稀釋每股盈餘", "value": 3.1},
                {"date": "2026-03-31", "stock_id": "2330", "type": "停業單位基本每股盈餘", "value": 99.0},
            ]
        )
        picked = _pick_eps_from_fs(fs_df)
        self.assertEqual(len(picked), 1)
        self.assertAlmostEqual(float(picked.iloc[0]["eps_basic"]), 3.2, places=4)
        self.assertAlmostEqual(float(picked.iloc[0]["eps_diluted"]), 3.1, places=4)
        engine.dispose()

    def test_sinotrade_eps_parser_header_validation(self):
        # Extra trailing column after 稅後每股盈餘(元) proves we use header index, NOT tds[-1]!
        html_reordered = """
        <html><body><table>
          <tr><td class="t10" colspan="9">台積電(2330)之經營績效</td></tr>
          <tr>
            <td class="t2">季別</td><td class="t2">加權平均股數</td><td class="t2">營業收入</td>
            <td class="t2">稅前淨利</td><td class="t2">稅後淨利</td><td class="t2">每股營收(元)</td>
            <td class="t2">稅前每股盈餘(元)</td><td class="t2">稅後每股盈餘(元)</td><td class="t2">每股淨值(元)</td>
          </tr>
          <tr>
            <td class="t3n0">115.1Q</td><td>25932</td><td>900000</td><td>400000</td><td>350000</td>
            <td>35.0</td><td>15.40</td><td>13.50</td><td>180.00</td>
          </tr>
        </table></body></html>
        """
        parsed = _parse_dj_quarterly_eps_html(html_reordered, "2330")
        self.assertEqual(len(parsed), 1)
        self.assertAlmostEqual(parsed[0]["eps_basic"], 13.50, places=4)
        self.assertEqual(parsed[0]["year"], 2026)
        self.assertEqual(parsed[0]["quarter"], 1)

        # Missing after-tax EPS header (only 稅前每股盈餘 / 每股淨值) -> refuse & return []
        html_bad_header = """
        <html><body><table>
          <tr><td class="t2">季別</td><td class="t2">稅前每股盈餘(元)</td><td class="t2">每股淨值(元)</td></tr>
          <tr><td class="t3n0">115.1Q</td><td>15.40</td><td>180.00</td></tr>
        </table></body></html>
        """
        self.assertEqual(_parse_dj_quarterly_eps_html(html_bad_header, "2330"), [])

        # No header row at all -> return []
        html_no_header = """
        <html><body><table>
          <tr><td class="t3n0">115.1Q</td><td>15.40</td><td>13.50</td></tr>
        </table></body></html>
        """
        self.assertEqual(_parse_dj_quarterly_eps_html(html_no_header, "2330"), [])

    # ---- V-ACC-03: Symmetric Downside EPS, Seasonality, Conservative Cap, Loss Guard & Bounds ----
    def test_estimate_eps_symmetric_downside_seasonality_cap_loss_guard_and_non_degenerate_range(self):
        as_of = date(2026, 6, 1)
        # 1. Symmetric downside contraction
        df_down = pd.DataFrame(
            [
                {"date": pd.Timestamp("2025-03-31"), "eps": 2.4, "year": 2025, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2025-06-30"), "eps": 2.4, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": 2.2, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 2.2, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 0.8, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        est_down = estimate_eps(
            None,
            "1101",
            as_of,
            prefetched_eps=df_down,
            prefetched_rev_yoys=[-35.0, -35.0, -35.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="一般電子",
        )
        self.assertAlmostEqual(est_down["ttm"], 7.6, places=4)
        self.assertLess(est_down["forecast_eps"], est_down["ttm"])
        self.assertIn(est_down["forecast_method"], {"deteriorating_run_rate", "downward_revenue_run_rate"})
        self.assertIn("earnings_deceleration", est_down["risk_flags"])
        self.assertGreater(est_down["forecast_low_eps"], 0.0)
        self.assertLess(est_down["forecast_low_eps"], est_down["forecast_eps"])
        self.assertLess(est_down["forecast_eps"], est_down["forecast_high_eps"])

        # 2. Seasonality-adjusted YTD (Q1 historically 40% of annual EPS for 2 prior full years)
        df_season = pd.DataFrame(
            [
                {"date": pd.Timestamp("2024-03-31"), "eps": 4.0, "year": 2024, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2024-06-30"), "eps": 2.0, "year": 2024, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2024-09-30"), "eps": 2.0, "year": 2024, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2024-12-31"), "eps": 2.0, "year": 2024, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2025-03-31"), "eps": 4.0, "year": 2025, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2025-06-30"), "eps": 2.0, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": 2.0, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 2.0, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 5.0, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        est_season = estimate_eps(
            None,
            "2002",
            as_of,
            prefetched_eps=df_season,
            prefetched_rev_yoys=[10.0, 10.0, 10.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="一般製造",
        )
        self.assertTrue(est_season["ytd_seasonality_adjusted"])
        self.assertAlmostEqual(est_season["ytd_annualized"], 12.5, places=4)

        # 3. Tightened revenue_adjusted caps (<= 1.8x std, <= 1.5x lumpy 建材營造, <= 1.45x cyclical, None for 金融保險)
        est_cap_std = estimate_eps(
            None,
            "2330",
            as_of,
            prefetched_eps=df_season.tail(5),
            prefetched_rev_yoys=[900.0, 900.0, 900.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="一般科技",
            prefetched_industry="半導體業",
        )
        est_cap_lumpy = estimate_eps(
            None,
            "2501",
            as_of,
            prefetched_eps=df_season.tail(5),
            prefetched_rev_yoys=[900.0, 900.0, 900.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="建案入帳",
            prefetched_industry="建材營造",
        )
        est_cap_cyc = estimate_eps(
            None,
            "2408",
            as_of,
            prefetched_eps=df_season.tail(5),
            prefetched_rev_yoys=[900.0, 900.0, 900.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="DRAM",
            prefetched_industry="半導體業",
        )
        est_cap_fin = estimate_eps(
            None,
            "2881",
            as_of,
            prefetched_eps=df_season.tail(5),
            prefetched_rev_yoys=[120.0, 120.0, 120.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="金控",
            prefetched_industry="金融保險",
        )
        self.assertAlmostEqual(est_cap_std["revenue_adjusted"], est_cap_std["ttm"] * 1.80, places=4)
        self.assertAlmostEqual(est_cap_lumpy["revenue_adjusted"], est_cap_lumpy["ttm"] * 1.50, places=4)
        self.assertTrue(est_cap_cyc["is_cyclical"])
        self.assertAlmostEqual(est_cap_cyc["revenue_adjusted"], est_cap_cyc["ttm"] * 1.45, places=4)
        self.assertIsNone(est_cap_fin["revenue_adjusted"])
        self.assertIn("aggressive_run_rate_extrapolation", est_cap_std["risk_flags"])

        # 4. Unprofitable quarter guard: improving loss (-0.30 -> -0.10) accumulates 0 positive signals
        df_loss = pd.DataFrame(
            [
                {"date": pd.Timestamp("2025-03-31"), "eps": -1.0, "year": 2025, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2025-06-30"), "eps": -0.6, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": -0.5, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": -0.3, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": -0.1, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        est_loss = estimate_eps(
            None,
            "9999",
            as_of,
            prefetched_eps=df_loss,
            prefetched_rev_yoys=[80.0, 80.0, 80.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="一般科技",
        )
        self.assertEqual(est_loss["forecast_signal_count"], 0)

        # 5. Neutral TTM baseline has strict non-degenerate 0 < low < base < high
        df_flat = pd.DataFrame(
            [
                {"date": pd.Timestamp("2025-06-30"), "eps": 2.0, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": 2.0, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 2.0, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 2.0, "year": 2026, "quarter": 1, "source": "mops"},
            ]
        )
        est_flat = estimate_eps(
            None,
            "2412",
            as_of,
            prefetched_eps=df_flat,
            prefetched_rev_yoys=[2.0, 2.0, 2.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="電信",
        )
        self.assertEqual(est_flat["forecast_method"], "ttm")
        self.assertGreater(est_flat["forecast_low_eps"], 0.0)
        self.assertLess(est_flat["forecast_low_eps"], est_flat["forecast_eps"])
        self.assertLess(est_flat["forecast_eps"], est_flat["forecast_high_eps"])

    # ---- V-ACC-04: Industry Normalization, LOO Peer Pools & PS current_pe NULL Guard ----
    def test_industry_normalization_leave_one_out_peer_pool_and_ps_null_current_pe(self):
        as_of = date(2026, 7, 11)

        def _run_with_subject_close(
            subject_close: float,
            total_stocks: int = 13,
            precise_group: str | None = None,
        ):
            engine = self._new_engine()
            with engine.begin() as conn:
                for i in range(total_stocks):
                    sid = f"31{i:02d}"
                    # Half raw code "24", half Chinese "半導體業" -> must unify into "半導體業"!
                    raw_ind = "24" if i % 2 == 0 else "半導體業"
                    conn.execute(
                        text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :s, :ind)"),
                        {"s": sid, "ind": raw_ind},
                    )
                    if precise_group:
                        conn.execute(
                            text(
                                "INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group) "
                                "VALUES (:s, :s, :ind, :pg)"
                            ),
                            {"s": sid, "ind": raw_ind, "pg": precise_group},
                        )
                    close_px = subject_close if i == 0 else (100.0 + i * 15.0)
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', :s, :c, :c, :c, :c, 2000)"),
                        {"s": sid, "c": close_px},
                    )
                    for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                        conn.execute(
                            text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, :s, 2.5, :y, :q, 'mops')"),
                            {"d": qd, "s": sid, "y": y, "q": q},
                        )
            with Session(engine) as db:
                rebuild_valuation_snapshot(db, as_of)
                detail = get_valuation(db, "3100", as_of)
                items = list_valuations(db, industry="半導體業", limit=50)
            engine.dispose()
            return detail, items

        detail_low, items_low = _run_with_subject_close(150.0, total_stocks=13)       # PE = 15x, 12 OTHER peers
        detail_outlier, _ = _run_with_subject_close(1950.0, total_stocks=13)          # PE = 195x (<200, in pool)
        detail_excluded, _ = _run_with_subject_close(2500.0, total_stocks=13)         # PE = 250x (>=200, outside pool)
        detail_12, _ = _run_with_subject_close(150.0, total_stocks=12)                # 11 OTHER peers -> insufficient
        detail_pg_9, _ = _run_with_subject_close(150.0, total_stocks=9, precise_group="AI晶片")   # 8 OTHER peers -> ok
        detail_pg_8, _ = _run_with_subject_close(150.0, total_stocks=8, precise_group="AI晶片")   # 7 OTHER peers -> insufficient

        # Normalized industry across all 13 stocks & no raw "24" in status_reason
        self.assertEqual(detail_low["industry"], "半導體業")
        self.assertEqual(len(items_low), 13)
        self.assertTrue(all(item["industry"] == "半導體業" for item in items_low))
        self.assertNotIn("改用24前瞻PE", detail_low["snapshot"]["status_reason"])

        # Strict LOO: mutating subject stock's PE across 15x / 195x / 250x leaves peer_count=12 & anchors 100% IDENTICAL!
        self.assertEqual(detail_low["snapshot"]["status"], "ok_peer_pe")
        self.assertEqual(detail_low["snapshot"]["peer_count"], 12)
        self.assertEqual(detail_outlier["snapshot"]["peer_count"], 12)
        self.assertEqual(detail_excluded["snapshot"]["peer_count"], 12)
        self.assertEqual(
            detail_low["primary_valuation"]["metric_anchors"],
            detail_outlier["primary_valuation"]["metric_anchors"],
        )
        self.assertEqual(
            detail_low["primary_valuation"]["metric_anchors"],
            detail_excluded["primary_valuation"]["metric_anchors"],
        )
        # 12-stock industry (11 OTHER peers < 12) -> insufficient_peers
        self.assertEqual(detail_12["snapshot"]["status"], "insufficient_peers")
        # 9-stock precise_group (8 OTHER peers == 8) passes; 8-stock precise_group (7 OTHER peers < 8) -> insufficient_peers
        self.assertEqual(detail_pg_9["snapshot"]["status"], "ok_peer_pe")
        self.assertEqual(detail_pg_9["snapshot"]["band_source"], "precise_group")
        self.assertEqual(detail_pg_9["snapshot"]["peer_count"], 8)
        self.assertEqual(detail_pg_8["snapshot"]["status"], "insufficient_peers")

        # PS row exposes current_ps and ALWAYS returns current_pe=None in SQL & Python
        engine_ps = self._new_engine()
        with engine_ps.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('3363','上詮','通信網路業')"))
            conn.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(
                      stock_id, as_of, forecast_eps, annual_eps_est, current_close,
                      tier, status, band_metric, valuation_method, current_ps
                    ) VALUES ('3363', '2026-07-10', 2.0, 2.0, 600.0, '合理', 'ok_peer_ps', 'ps', 'peer_ps', 35.5)
                    """
                )
            )
        with Session(engine_ps) as db:
            ps_list = list_valuations(db, stock_ids="3363")
            ps_detail = get_valuation(db, "3363", as_of)
        self.assertEqual(len(ps_list), 1)
        self.assertIsNone(ps_list[0]["current_pe"])
        self.assertAlmostEqual(ps_list[0]["current_ps"], 35.5, places=4)
        self.assertIsNone(ps_detail["snapshot"]["current_pe"])
        engine_ps.dispose()

    # ---- V-ACC-05: Daily Market Valuation Sync & Additive pb_reference ----
    def test_sync_daily_market_valuation_twse_tpex_failsoft_and_pb_reference(self):
        engine = self._new_engine()
        twse_payload = [
            {"Date": "1150710", "Code": "2330", "Name": "台積電", "PEratio": "22.50", "DividendYield": "1.80", "PBratio": "6.10"},
            {"Date": "1150710", "Code": "1213", "Name": "大飲", "PEratio": "", "DividendYield": "", "PBratio": "0.65"},
            {"Date": "1150710", "Code": "9103", "Name": "美德醫-DR", "PEratio": "15.0", "DividendYield": "2.0", "PBratio": "1.2"},
        ]
        tpex_payload = [
            {"Date": "1150710", "SecuritiesCompanyCode": "8358", "CompanyName": "金居", "PriceEarningRatio": "N/A", "YieldRatio": "0.00", "PriceBookRatio": "2.85"},
        ]

        # 1. Fail-soft when TPEx fails: TWSE still commits cleanly
        def fake_partial(url, **kwargs):
            if "tpex" in url:
                raise RuntimeError("tpex down")
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = twse_payload
            return resp

        with Session(engine) as db:
            with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_partial):
                res_partial = sync_daily_market_valuation(db, as_of=date(2026, 7, 10))
            self.assertEqual(res_partial["twse_rows"], 2)
            self.assertEqual(res_partial["tpex_rows"], 0)
            self.assertEqual(len(res_partial["errors"]), 1)

            # 2. Both exchanges succeed: preserve 0.0 yield, PB on empty PE, skip 91xx TDR
            def fake_both(url, **kwargs):
                resp = MagicMock()
                resp.raise_for_status.return_value = None
                resp.json.return_value = tpex_payload if "tpex" in url else twse_payload
                return resp

            with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_both):
                res_both = sync_daily_market_valuation(db, as_of=date(2026, 7, 10))
            self.assertEqual(res_both["rows"], 3)
            self.assertEqual(res_both["errors"], [])

            dmv_rows = {
                str(r[0]): (r[1], r[2], r[3], r[4])
                for r in db.execute(
                    text("SELECT stock_id, date, official_pe, pb_ratio, dividend_yield FROM daily_market_valuation")
                ).fetchall()
            }
            self.assertNotIn("9103", dmv_rows)
            self.assertEqual(dmv_rows["2330"], ("2026-07-10", 22.5, 6.1, 1.8))
            self.assertEqual(dmv_rows["1213"], ("2026-07-10", None, 0.65, None))
            self.assertEqual(dmv_rows["8358"], ("2026-07-10", None, 2.85, 0.0))

            # 3. Additive pb_reference on financial stock without mutating 7 status codes or 6 TIERS
            db.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2881','富邦金','金融保險')"))
            db.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10','2881',90,91,89,90.0,3000)"))
            db.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at)
                    VALUES ('2026-07-01', '2881', 13000000000.0, 13000000000.0, 'mops', 'https://mops.twse.com.tw', '2026-07-01')
                    """
                )
            )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                db.execute(
                    text(
                        """
                        INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at)
                        VALUES (:d, '2881', 11.0, :pb, 4.5, 'twse_openapi', '2026-07-10')
                        """
                    ),
                    {"d": f"{yr:04d}-{mo:02d}-15", "pb": 0.9 + idx * 0.04},
                )
            db.commit()

            rebuild_valuation_snapshot(db, date(2026, 7, 10))
            fin_detail = get_valuation(db, "2881", date(2026, 7, 10))
            fin_list = list_valuations(db, stock_ids="2881")[0]

        self.assertEqual(fin_detail["snapshot"]["status"], "ok_own_pb")
        self.assertEqual(fin_detail["snapshot"]["band_metric"], "pb")
        self.assertEqual(fin_detail["snapshot"]["valuation_method"], "own_pb")
        self.assertIsNone(fin_list["current_pe"])
        self.assertEqual(fin_detail["tiers"], TIERS)
        self.assertAlmostEqual(fin_list["market_cap_billion"], 11700.0, places=2)  # 90 * 13e9 / 1e8 = 11700 億元
        self.assertAlmostEqual(fin_list["dividend_yield"], 4.5, places=4)
        self.assertIsNotNone(fin_list["pb_reference"])
        self.assertEqual(fin_list["pb_reference"]["source"], "own_history")
        self.assertTrue(fin_list["pb_reference"]["is_pb_preferred"])
        self.assertEqual(len(fin_list["pb_reference"]["price_bounds"]), 5)
        engine.dispose()

    # ---- V-ACC-06: as_of Alignment, Delisted Purge, Scenario Anchors & Contiguous Revenue ----
    def test_as_of_alignment_delisted_purge_scenario_anchors_and_contiguous_revenue(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','台積電','半導體業')"))
            conn.execute(
                text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10','2330',1000,1010,990,1000.0,5000)")
            )
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 10.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2330', 500, 40, :pe)"),
                    {"ym": f"{yr:04d}-{mo:02d}", "pe": 12.0 + idx * 0.4},
                )
            # Poison outlier PE >= 200 and future ym > 2026-07
            conn.execute(
                text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES ('2026-07', '2330', 1000, 2, 250.0), ('2026-08', '2330', 1000, 40, 25.0)")
            )
            # Latest month has NULL yoy_pct; previous 3 months have finite yoy_pct -> must skip NULL before LIMIT 3!
            for d_s, ry, rm, yoy in [
                ("2026-03-01", 2026, 3, 20.0),
                ("2026-04-01", 2026, 4, 30.0),
                ("2026-05-01", 2026, 5, 40.0),
                ("2026-06-01", 2026, 6, None),
                ("2026-07-01", 2026, 7, 999.0),  # unfiled on 2026-07-10!
            ]:
                conn.execute(
                    text("INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) VALUES (:d, '2330', 100000, :ry, :rm, :yoy)"),
                    {"d": d_s, "ry": ry, "rm": rm, "yoy": yoy},
                )
            # Stale delisted stock in valuation_snapshot
            conn.execute(
                text("INSERT INTO valuation_snapshot(stock_id, as_of, status) VALUES ('9998', '2025-01-01', 'no_price')")
            )

        with Session(engine) as db:
            with patch("backend.services.valuation_engine.taipei_today", return_value=date(2026, 7, 12)):
                res = rebuild_valuation_snapshot(db)
                detail = get_valuation(db, "2330")
                remaining = {r[0] for r in db.execute(text("SELECT stock_id FROM valuation_snapshot")).fetchall()}

        self.assertEqual(res["as_of"], "2026-07-10")
        self.assertEqual(res["purged_stale"], 1)
        self.assertNotIn("9998", remaining)
        self.assertEqual(detail["as_of"], "2026-07-10")
        self.assertTrue(all(item["pe"] < 200 and item["ym"] <= "2026-07" for item in detail["pe_history"]))
        self.assertTrue(all(item["date"] < "2026-07-01" for item in detail["revenue_history"]))
        self.assertAlmostEqual(detail["estimates"]["revenue_avg_yoy"], 30.0, places=4)
        for sc in detail["scenario_valuations"]:
            self.assertTrue(valid_price_anchors(sc["price_anchors"]))
        engine.dispose()

    # ---- V-ACC-07: TTM pe_percentile, peer_pe_percentile, Split Quarantine, Dual-Horizon Consensus, Prune, TDR, CB & Audit ----
    def test_pe_percentile_ttm_basis_peer_pe_percentile_and_split_quarantine(self):
        as_of = date(2026, 7, 11)
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','台積電','半導體業')"))
            conn.execute(text("INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags) VALUES ('2330','台積電','半導體業','晶圓代工','[]')"))
            # 25 monthly K-lines for 2330 with no split; close on 2026-07-10 = 1200
            for idx in range(25):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                px = 1200.0 if idx == 24 else 900.0 + idx * 10.0
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :p, :p, :p, :p, 5000)"),
                    {"d": f"{yr:04d}-{mo:02d}-10", "p": px},
                )
            # 4Q TTM = 60.0 -> ttm_pe = 1200 / 60 = 20.0 (strictly inside [10..29], ~50th pct!)
            # While curated consensus for 2330 is 130.72 -> fwd_pe = 9.18 (below all 10..29 -> 0th pct!)
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 15.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(20):
                yr = 2024 + ((10 + idx) // 12)
                mo = ((10 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2330', 1000, 50, :pe)"),
                    {"ym": f"{yr:04d}-{mo:02d}", "pe": 10.0 + idx * 1.0},
                )

            # Split stock 2454: 24 months of clean K-line + -50% split jump on 2025-07-10!
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2454','聯發科','半導體業')"))
            conn.execute(text("INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags) VALUES ('2454','聯發科','半導體業','IC設計','[]')"))
            for qd, y, q in [
                ("2023-06-30", 2023, 2), ("2023-09-30", 2023, 3), ("2023-12-31", 2023, 4), ("2024-03-31", 2024, 1),
                ("2024-06-30", 2024, 2), ("2024-09-30", 2024, 3), ("2024-12-31", 2024, 4), ("2025-03-31", 2025, 1),
                ("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2454', 5.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(25):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                ym = f"{yr:04d}-{mo:02d}"
                px = 400.0 if ym < "2025-07" else 200.0
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2454', :p, :p, :p, :p, 3000)"),
                    {"d": f"{ym}-10", "p": px},
                )

            # 8 peers in IC設計 so 2454 falls back to ok_peer_pe after split quarantine leaves <20m
            for idx in range(8):
                psid = f"500{idx}"
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :s, '半導體業')"), {"s": psid})
                conn.execute(text("INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags) VALUES (:s, :s, '半導體業', 'IC設計', '[]')"), {"s": psid})
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', :s, :p, :p, :p, :p, 2000)"),
                    {"s": psid, "p": 100.0 + idx * 20.0},
                )
                for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, :s, 2.5, :y, :q, 'mops')"),
                        {"d": qd, "s": psid, "y": y, "q": q},
                    )

        with Session(engine) as db:
            build_monthly_pe(db, years=5, as_of=as_of)
            # Re-seed 2330 monthly_pe with clean 10..29 ladder for deterministic percentile check
            db.execute(text("DELETE FROM monthly_pe WHERE stock_id='2330'"))
            for idx in range(20):
                yr = 2024 + ((10 + idx) // 12)
                mo = ((10 + idx) % 12) + 1
                db.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2330', 1000, 50, :pe)"),
                    {"ym": f"{yr:04d}-{mo:02d}", "pe": 10.0 + idx * 1.0},
                )
            db.commit()
            rebuild_valuation_snapshot(db, as_of)
            tsmc = get_valuation(db, "2330", as_of)
            mtk = get_valuation(db, "2454", as_of)
            pre_split_pe = db.execute(
                text("SELECT pe FROM monthly_pe WHERE stock_id='2454' AND ym='2025-06'")
            ).scalar()

        # 2330: ttm_pe=20.0 -> 11 of 20 values <= 20.0 -> 55.0% (NOT 0.0% from fwd_pe=9.18!)
        self.assertEqual(tsmc["snapshot"]["forecast_method"], "analyst_consensus")
        self.assertAlmostEqual(tsmc["snapshot"]["pe_percentile"], 55.0, places=2)
        self.assertIn("forward_consensus_vs_ttm_multiple", tsmc["quality_flags"])

        # 2454: pre-split monthly_pe scrubbed, falls back to ok_peer_pe, pe_percentile=None, peer_pe_percentile set!
        self.assertIsNone(pre_split_pe)
        self.assertEqual(mtk["snapshot"]["status"], "ok_peer_pe")
        self.assertIsNone(mtk["snapshot"]["pe_percentile"])
        self.assertIsNotNone(mtk["snapshot"]["peer_pe_percentile"])
        self.assertTrue(all(item["ym"] > "2025-07" for item in mtk["pe_history"]))
        self.assertIn("split_discontinuity_quarantined", mtk["quality_flags"])
        self.assertIn("short_history_peer_fallback", mtk["quality_flags"])
        engine.dispose()

    def test_dual_horizon_consensus_curated_pruning_tdr_capital_cb_dilution_and_audit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "val_audit.db"
            engine = self._new_engine(db_path)

            with Session(engine) as db:
                # 1. Curated pruning: remove stale approved rows while preserving pending & rejected!
                db.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(
                          estimate_id, stock_id, target_year, eps, institution, source_url,
                          published_at, discovered_at, review_status, updated_at
                        ) VALUES
                          ('stale-approved-1', '9999', 2027, 10.0, 'OldBroker', 'https://a.test', '2026-04-01', '2026-04-01', 'approved', '2026-04-01'),
                          ('rss-pending-1', '9999', 2027, 11.0, 'RssBroker', 'https://b.test', '2026-04-02', '2026-04-02', 'pending', '2026-04-02'),
                          ('manual-rejected-1', '9999', 2027, 9.0, 'RejBroker', 'https://c.test', '2026-04-02', '2026-04-02', 'rejected', '2026-04-02')
                        """
                    )
                )
                db.commit()
                sync_res = sync_curated_valuation_inputs(db)
                self.assertEqual(sync_res["pruned_estimates"], 1)
                eids = {r[0]: r[1] for r in db.execute(text("SELECT estimate_id, review_status FROM forward_eps_estimate")).fetchall()}
                self.assertNotIn("stale-approved-1", eids)
                self.assertEqual(eids["rss-pending-1"], "pending")
                self.assertEqual(eids["manual-rejected-1"], "rejected")

                # 2. Dual-horizon consensus: Q1-Q3 prefers current year when both recommended; Q4 prefers next year; never pools across years
                for eid, yr, inst, eps_v in [
                    ("c1", 2026, "BrokerA", 95.0),
                    ("c2", 2026, "BrokerB", 100.0),
                    ("c3", 2026, "BrokerC", 105.0),
                    ("mix1", 2026, "MixA", 10.0),
                    ("mix2", 2026, "MixB", 11.0),
                    ("mix3", 2027, "MixC", 12.0),
                    ("mix4", 2027, "MixD", 13.0),
                ]:
                    sid = "2330" if eid.startswith("c") else "2317"
                    db.execute(
                        text(
                            """
                            INSERT INTO forward_eps_estimate(
                              estimate_id, stock_id, target_year, eps, institution, source_url,
                              published_at, discovered_at, review_status, updated_at
                            ) VALUES (:eid, :sid, :yr, :eps, :inst, 'https://x.test', '2026-05-01', '2026-05-01', 'approved', '2026-05-01')
                            """
                        ),
                        {"eid": eid, "sid": sid, "yr": yr, "eps": eps_v, "inst": inst},
                    )
                db.commit()

                # In Q2 (2026-06-01): 2330 has 3x 2026 AND 3x 2027 -> chooses 2026!
                c_q2 = approved_consensus(db, "2330", date(2026, 6, 1))
                c_q2_map = approved_consensus_map(db, date(2026, 6, 1))["2330"]
                self.assertEqual(c_q2["target_year"], 2026)
                self.assertEqual(c_q2["horizon_type"], "current_year")
                self.assertFalse(c_q2["forward_consensus_vs_ttm_multiple"])
                self.assertEqual(len(c_q2["alternate_horizons"]), 1)
                self.assertEqual(c_q2["alternate_horizons"][0]["target_year"], 2027)
                self.assertEqual(c_q2["target_year"], c_q2_map["target_year"])

                # In Q4 (2026-10-15): chooses 2027 only!
                c_q4 = approved_consensus(db, "2330", date(2026, 10, 15))
                self.assertEqual(c_q4["target_year"], 2027)
                self.assertEqual(c_q4["horizon_type"], "next_year")
                self.assertTrue(c_q4["forward_consensus_vs_ttm_multiple"])

                # Never pools 2x 2026 + 2x 2027 into is_recommended=True!
                c_mix = approved_consensus(db, "2317", date(2026, 6, 1))
                self.assertIsNotNone(c_mix)
                self.assertEqual(c_mix["source_count"], 2)
                self.assertFalse(c_mix["is_recommended"])

                # 3. sync_capital_snapshots excludes 91xx TDRs & industry_code='91'
                def fake_cap_get(url, **kwargs):
                    resp = MagicMock()
                    resp.raise_for_status.return_value = None
                    if "twse" in url:
                        resp.json.return_value = [
                            {"公司代號": "2330", "已發行普通股數或TDR原股發行股數": "25,932,000,000", "出表日期": "1150710", "產業別": "24"},
                            {"公司代號": "9103", "已發行普通股數或TDR原股發行股數": "500,000,000", "出表日期": "1150710", "產業別": "91"},
                            {"公司代號": "910322", "已發行普通股數或TDR原股發行股數": "500,000,000", "出表日期": "1150710", "產業別": "91"},
                            {"公司代號": "8499", "已發行普通股數或TDR原股發行股數": "100,000,000", "出表日期": "1150710", "產業別": "91"},
                        ]
                    else:
                        resp.json.return_value = []
                    return resp

                with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_cap_get):
                    cap_sync = sync_capital_snapshots(db)
                self.assertEqual(cap_sync["rows"], 1)
                self.assertGreaterEqual(cap_sync["skipped_tdr_or_non_common"], 3)

                # 4. Convertible bond dilution metadata in latest_capital
                db.execute(
                    text(
                        """
                        INSERT INTO convertible_bond_snapshot(
                          date, stock_id, bond_code, short_name, maturity_date,
                          issue_amount, outstanding_amount, conversion_price, listing_status, updated_at
                        ) VALUES
                          ('2026-07-01', '2330', '23301', '台積電一', '2029-07-01', 10000000000.0, 5000000000.0, 1000.0, '上市', '2026-07-01'),
                          ('2026-07-01', '2330', '23302', '已到期債', '2025-01-01', 5000000000.0, 5000000000.0, 500.0, '上市', '2026-07-01')
                        """
                    )
                )
                db.commit()
                cap_2330 = latest_capital(db, "2330", as_of=date(2026, 7, 10))
                self.assertTrue(cap_2330["convertible_dilution_possible"])
                self.assertEqual(cap_2330["active_convertible_bonds"], 1)
                self.assertAlmostEqual(cap_2330["estimated_cb_conversion_shares"], 5_000_000.0, places=2)

                # 5. Seed defects for audit_valuation_data()
                db.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330','台積電','半導體業'), ('8358','金居','電子零組件業')"))
                db.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter) VALUES
                          ('2026-03-31', '8358', 9.9, 'pe_implied', 2026, 1),
                          ('2025-03-31', '2330', 2.0, 'mops', 2025, 1),
                          ('2025-06-30', '2330', 2.0, 'mops', 2025, 2),
                          ('2025-09-30', '2330', 12.0, 'twse_openapi', 2025, 3)
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                          ('2026-07-09', '2330', 200, 200, 200, 200, 1000),
                          ('2026-07-10', '2330', 100, 100, 100, 100, 1000)
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at)
                        VALUES ('2026-07-10', '2330', 10.0, 4.0, 2.0, 'twse_openapi', '2026-07-10')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO valuation_snapshot(
                          stock_id, as_of, current_close, ttm_eps, status, status_reason,
                          price_b1, price_b2, price_b3, price_b4, price_b5
                        ) VALUES
                          ('2330', '2026-07-10', 200.0, 10.0, 'ok_own_pe', '改用24前瞻PE', 100, 100, 120, 140, 160)
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT INTO stock_capital_snapshot(date, stock_id, issued_common_shares, source_name, source_url, updated_at)
                        VALUES ('2026-07-10', '9103', 1000000, 'test', 'https://x.test', '2026-07-10')
                        """
                    )
                )
                db.commit()

            # Read-only audit under PRAGMA query_only=ON
            ro_engine = create_engine(f"sqlite+pysqlite:///file:{db_path}?mode=ro&uri=true")
            from sqlalchemy import event
            event.listen(ro_engine, "connect", apply_sqlite_readonly_pragmas)
            with Session(ro_engine) as ro_db:
                audit_ro = audit_valuation_data(ro_db, as_of=date(2026, 7, 10), record_audit=False)
            ro_engine.dispose()

            self.assertEqual(audit_ro["status"], "degraded")
            self.assertFalse(audit_ro["ok"])
            self.assertEqual(audit_ro["pe_implied_stock_count"], 1)
            self.assertGreaterEqual(audit_ro["cumulative_eps_spike_count"], 1)
            self.assertEqual(audit_ro["split_discontinuity_stock_count"], 1)
            self.assertEqual(audit_ro["official_pe_divergence_count"], 1)
            self.assertEqual(audit_ro["invalid_price_bounds_count"], 1)
            self.assertEqual(audit_ro["raw_industry_code_reason_count"], 1)
            self.assertEqual(audit_ro["tdr_in_capital_snapshot_count"], 1)

            # record_audit=True persists and latest_valuation_quality_audit retrieves it
            with Session(engine) as db:
                audit_rw = audit_valuation_data(db, as_of=date(2026, 7, 10), record_audit=True)
                latest = latest_valuation_quality_audit(db)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["affected_count"], audit_rw["affected_count"])
            engine.dispose()

    # ---- V-ACC-08: Precomputed 16 Additive Fields, Sort Keys, Detail Index & Strict Finite JSON ----
    def test_list_valuations_all_16_derived_fields_sorting_and_strict_json(self):
        as_of = date(2026, 7, 11)
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('2330', '台積電', '24'),
                      ('2412', '中華電', '通信網路業')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags) VALUES
                      ('2330', '台積電', '半導體業', '晶圓代工', '["AI"]'),
                      ('2412', '中華電', '通信網路業', '電信', '["高殖利率"]')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-10', '2330', 1000, 1010, 990, 1000.0, 5000),
                      ('2026-07-10', '2412', 120, 121, 119, 120.0, 3000)
                    """
                )
            )
            for sid, eps_v, src in [("2330", 15.0, "mops"), ("2412", 1.2, "sinotrade")]:
                for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, :s, :e, :y, :q, :src)"),
                        {"d": qd, "s": sid, "e": eps_v, "y": y, "q": q, "src": src},
                    )
            # Also insert an unfiled 2026Q2 row and a pe_implied row to verify detail_index filters both!
            conn.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES
                      ('2026-06-30', '2330', 99.0, 2026, 2, 'mops'),
                      ('2024-12-31', '2412', 99.0, 2024, 4, 'pe_implied')
                    """
                )
            )
            for sid, base_pe in [("2330", 12.0), ("2412", 20.0)]:
                for idx in range(24):
                    yr = 2024 + ((6 + idx) // 12)
                    mo = ((6 + idx) % 12) + 1
                    conn.execute(
                        text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, :s, 500, 25, :pe)"),
                        {"ym": f"{yr:04d}-{mo:02d}", "s": sid, "pe": base_pe + idx * 0.5},
                    )
            for idx in range(12):
                ry = 2025 + ((6 + idx) // 12)
                rm = ((6 + idx) % 12) + 1
                conn.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) VALUES
                          (:d, '2330', 250000000, :ry, :rm, 25.0),
                          (:d, '2412', 18000000, :ry, :rm, 4.0)
                        """
                    ),
                    {"d": f"{ry:04d}-{rm:02d}-01", "ry": ry, "rm": rm},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) VALUES
                      ('2026-07-01', '2330', 25932000000.0, 25932000000.0, 'mops', 'https://mops.twse.com.tw', '2026-07-01'),
                      ('2026-07-01', '2412', 7757000000.0, 7757000000.0, 'mops', 'https://mops.twse.com.tw', '2026-07-01')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at) VALUES
                      ('2026-07-10', '2330', 18.0, 5.8, 1.5, 'twse_openapi', '2026-07-10'),
                      ('2026-07-10', '2412', 25.0, 2.4, 4.1, 'twse_openapi', '2026-07-10')
                    """
                )
            )

        with Session(engine) as db:
            rebuild_valuation_snapshot(db, as_of)
            items_by_yield = list_valuations(db, sort="dividend_yield", direction="desc", limit=10)
            items_by_upside = list_valuations(db, sort="upside_to_fair_pct", direction="desc", limit=10)
            detail_2330 = get_valuation(db, "2330", as_of)
            d_index = valuation_detail_index(db, quarters=8, as_of=as_of)

        self.assertEqual([x["stock_id"] for x in items_by_yield], ["2412", "2330"])
        self.assertEqual(len(items_by_upside), 2)
        required_16 = (
            "fair_price",
            "upside_to_fair_pct",
            "current_ps",
            "pb_ratio",
            "dividend_yield",
            "official_pe",
            "market_cap_billion",
            "peer_pe_percentile",
            "revenue_avg_yoy",
            "latest_eps_quarter",
            "eps_quarters_count",
            "eps_source",
            "has_consensus",
            "has_catalyst",
            "quality_flags",
            "pb_reference",
        )
        for item in items_by_yield:
            for key in required_16:
                self.assertIn(key, item, f"Missing {key} on list_valuations item")
            expected_fp = round((item["price_b2"] + item["price_b3"]) / 2.0, 2)
            self.assertAlmostEqual(item["fair_price"], expected_fp, places=2)
            expected_up = round((expected_fp / item["current_close"] - 1.0) * 100.0, 2)
            self.assertAlmostEqual(item["upside_to_fair_pct"], expected_up, places=2)
            self.assertIsInstance(item["has_consensus"], bool)
            self.assertIsInstance(item["has_catalyst"], bool)
            self.assertIsInstance(item["quality_flags"], list)

        for key in required_16:
            self.assertIn(key, detail_2330, f"Missing top-level {key} on get_valuation")
            self.assertIn(key, detail_2330["snapshot"], f"Missing snapshot {key} on get_valuation")
        self.assertEqual(detail_2330["latest_eps_quarter"], "2026Q1")
        self.assertEqual(detail_2330["eps_quarters_count"], 4)
        self.assertEqual(detail_2330["eps_source"], "mops")
        self.assertTrue(detail_2330["has_consensus"])

        # valuation_detail_index excludes unfiled 2026Q2 & pe_implied rows
        idx_map = {item["stock_id"]: item["recent_quarters"] for item in d_index["items"]}
        self.assertEqual(len(idx_map["2330"]), 4)
        self.assertTrue(all((q["year"], q["quarter"]) != (2026, 2) for q in idx_map["2330"]))
        self.assertEqual(len(idx_map["2412"]), 4)
        self.assertTrue(all(q.get("source") != "pe_implied" for q in idx_map["2412"]))

        # Strict JSON finiteness across all outputs
        json.dumps(items_by_yield, allow_nan=False)
        json.dumps(detail_2330, allow_nan=False)
        json.dumps(d_index, allow_nan=False)
        engine.dispose()

    # ---- Round 2 Hardening Regressions (FIX-1..3, FIX-9, FIX-11..16) ----
    def test_roc_date_all_formats_and_end_to_end_dmv_and_capital_dates(self):
        cases = [
            ("1150529", "2026-05-29"),
            ("1150711", "2026-07-11"),
            ("1151231", "2026-12-31"),
            ("115/07/11", "2026-07-11"),
            ("115年7月11日", "2026-07-11"),
            ("2026-07-11", "2026-07-11"),
            ("2026/05/29", "2026-05-29"),
            ("20260529", "2026-05-29"),
            ("  115.07.11  ", "2026-07-11"),
            ("1150230", None),
            ("20260230", None),
            ("", None),
            (None, None),
        ]
        for raw, expected in cases:
            self.assertEqual(_roc_date(raw), expected, f"_roc_date({raw!r}) mismatch")

        engine = self._new_engine()

        def fake_dmv_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "BWIBBU_ALL" in url:
                resp.json.return_value = [
                    {
                        "Date": "1150711",
                        "Code": "2330",
                        "PEratio": "18.5",
                        "PBratio": "5.2",
                        "DividendYield": "1.6",
                        "DividendYear": "114",
                    }
                ]
            else:
                resp.json.return_value = [
                    {
                        "Date": "1151231",
                        "SecuritiesCompanyCode": "8358",
                        "PriceEarningRatio": "21.0",
                        "PriceBookRatio": "3.1",
                        "YieldRatio": "2.4",
                        "DividendYear": "114",
                    }
                ]
            return resp

        def fake_cap_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "t187ap03_L" in url:
                resp.json.return_value = [
                    {
                        "公司代號": "2330",
                        "已發行普通股數或TDR原股發行股數": "25,932,000,000",
                        "出表日期": "1150529",
                        "產業別": "24",
                    }
                ]
            else:
                resp.json.return_value = [
                    {
                        "SecuritiesCompanyCode": "8358",
                        "IssueShares": "252,000,000",
                        "Date": "1151231",
                        "SecuritiesIndustryCode": "28",
                    }
                ]
            return resp

        with Session(engine) as db:
            with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_dmv_get):
                dmv_res = sync_daily_market_valuation(db, as_of=date(2026, 7, 11))
            with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_cap_get):
                cap_res = sync_capital_snapshots(db)
            dmv_dates = {
                r[0]: r[1]
                for r in db.execute(text("SELECT stock_id, date FROM daily_market_valuation")).fetchall()
            }
            cap_dates = {
                r[0]: r[1]
                for r in db.execute(text("SELECT stock_id, date FROM stock_capital_snapshot")).fetchall()
            }

        self.assertEqual(dmv_res["rows"], 2)
        self.assertEqual(cap_res["rows"], 2)
        self.assertEqual(dmv_dates, {"2330": "2026-07-11", "8358": "2026-12-31"})
        self.assertEqual(cap_dates, {"2330": "2026-05-29", "8358": "2026-12-31"})
        engine.dispose()

    def test_dmv_poisoned_dividend_year_does_not_wipe_market_or_crash_get_valuation(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('2330', '台積電', '24'),
                      ('2317', '鴻海', '31'),
                      ('9999', '毒資料', '24')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_market_valuation(
                      date, stock_id, official_pe, pb_ratio, dividend_yield, dividend_year, source, updated_at
                    ) VALUES
                      ('2026-07-10', '2330', 18.0, 5.5, 1.8, 2025, 'twse_openapi', '2026-07-10'),
                      ('2026-07-10', '9999', 15.0, 2.0, 3.0, 9e999, 'twse_openapi', '2026-07-10'),
                      ('2026-07-10', '2317', 14.0, 1.9, 4.2, 'bad_year', 'twse_openapi', '2026-07-10')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(
                      stock_id, as_of, current_close, annual_eps_est, forecast_eps,
                      status, tier, band_metric
                    ) VALUES
                      ('2317', '2026-07-10', 180.0, 12.0, 12.0, 'ok_own_pe', '合理', 'pe')
                    """
                )
            )

        with Session(engine) as db:
            dmv_map = latest_daily_market_valuation_map(db, as_of=date(2026, 7, 10))
            dmv_2317 = latest_daily_market_valuation(db, "2317", as_of=date(2026, 7, 10))
            detail_2317 = get_valuation(db, "2317", date(2026, 7, 10))

        self.assertIn("2330", dmv_map)
        self.assertAlmostEqual(dmv_map["2330"]["pb_ratio"], 5.5)
        self.assertEqual(dmv_map["2330"]["dividend_year"], 2025)
        self.assertIsNone(dmv_map["9999"]["dividend_year"])
        self.assertIsNone(dmv_map["2317"]["dividend_year"])
        self.assertIsNotNone(dmv_2317)
        self.assertIsNone(dmv_2317["dividend_year"])
        self.assertAlmostEqual(detail_2317["pb_ratio"], 1.9)
        self.assertAlmostEqual(detail_2317["dividend_yield"], 4.2)
        json.dumps(detail_2317, allow_nan=False)
        engine.dispose()

    def test_get_valuation_catalyst_as_of_whitespace_industry_minimal_theme_and_unrounded_bps(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('3363', '上詮', '24'),
                      ('2881', '富邦金', '17')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags) VALUES
                      ('3363', '上詮', '   ', '光通訊', '["CPO"]')
                    """
                )
            )
            # 2881: 20m own P/B history [1.0..5.0] and current_close=10.0, pb_ratio=3.0
            # implied_bps_raw = 10/3 = 3.333333..., implied_bps = 3.33; unrounded anchor*raw avoids 3dp drift.
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-04-01', '3363', 100, 100, 100, 100, 1000), "
                    "('2026-04-25', '3363', 100, 100, 100, 100, 1000), "
                    "('2026-07-10', '2881', 10.0, 10.0, 10.0, 10.0, 1000)"
                )
            )
            for idx in range(20):
                yr = 2024 + ((10 + idx) // 12)
                mo = ((10 + idx) % 12) + 1
                pb_v = 1.0 + (idx / 19.0) * 4.0
                conn.execute(
                    text(
                        "INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) "
                        "VALUES (:d, '2881', :pb, 'twse_openapi', :d)"
                    ),
                    {"d": f"{yr:04d}-{mo:02d}-15", "pb": pb_v},
                )
            conn.execute(
                text(
                    "INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) "
                    "VALUES ('2026-07-10', '2881', 3.0, 'twse_openapi', '2026-07-10')"
                )
            )

        with Session(engine) as db:
            # Real curated catalyst 3363-cpo-fau-2027 (published_at='2026-04-20') synced by rebuild
            rebuild_valuation_snapshot(db, date(2026, 4, 1))
            self.assertEqual(catalyst_scenarios(db, "3363", as_of=date(2026, 4, 1)), [])
            self.assertEqual(len(catalyst_scenarios(db, "3363", as_of=date(2026, 4, 20))), 1)
            self.assertEqual(len(catalyst_scenarios(db, "3363")), 1)

            det_before = get_valuation(db, "3363", date(2026, 4, 1))
            self.assertFalse(det_before["has_catalyst"])
            self.assertEqual(det_before["catalyst_scenarios"], [])
            # Whitespace stock_theme_cache.industry falls back to stock_basic.industry ('24' -> '半導體業')
            self.assertEqual(det_before["industry"], "半導體業")

            rebuild_valuation_snapshot(db, date(2026, 4, 25))
            det_after = get_valuation(db, "3363", date(2026, 4, 25))
            self.assertTrue(det_after["has_catalyst"])
            self.assertEqual(len(det_after["catalyst_scenarios"]), 1)

            rebuild_valuation_snapshot(db, date(2026, 7, 10))
            det_2881 = get_valuation(db, "2881", date(2026, 7, 10))
            pb_ref = det_2881["pb_reference"]
            self.assertIsNotNone(pb_ref)
            self.assertEqual(pb_ref["implied_bps"], 3.33)
            # Check unrounded implied_bps_raw = 10/3 used in price_bounds
            expected_bounds = [round(a * (10.0 / 3.0), 2) for a in pb_ref["pb_anchors"][1:]]
            self.assertEqual(pb_ref["price_bounds"], expected_bounds)
        engine.dispose()

        # Minimal stock_theme_cache schema (only stock_id, precise_group) works in get_valuation & list_valuations
        min_eng = create_engine("sqlite+pysqlite:///:memory:")
        with min_eng.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE valuation_snapshot (
                      stock_id TEXT PRIMARY KEY, as_of TEXT, current_close REAL,
                      annual_eps_est REAL, forecast_eps REAL, tier TEXT, status TEXT, band_metric TEXT
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '24')"))
            conn.execute(text("INSERT INTO stock_theme_cache VALUES ('2330', '晶圓代工')"))
            conn.execute(
                text("INSERT INTO valuation_snapshot VALUES ('2330', '2026-07-10', 1000.0, 50.0, 50.0, '合理', 'ok_own_pe', 'pe')")
            )
        with Session(min_eng) as db:
            det_min = get_valuation(db, "2330", date(2026, 7, 10))
            lst_min = list_valuations(db)
        self.assertEqual(det_min["industry"], "半導體業")
        self.assertEqual(det_min["precise_group"], "晶圓代工")
        self.assertEqual(len(lst_min), 1)
        self.assertEqual(lst_min[0]["industry"], "半導體業")
        min_eng.dispose()

    def test_sinotrade_eps_parser_multi_table_colspan_and_header_exclusions(self):
        # 1. Multi-table HTML: Table 1 is quarterly EPS, Table 2 is trailing annual summary with t3n0
        multi_table_html = """
        <html><body>
          <table>
            <tr><td class="t2">季別</td><td class="t2">營業收入</td><td class="t2">稅後每股盈餘(元)</td></tr>
            <tr><td class="t3n0">115.1Q</td><td class="t3n1">100,000</td><td class="t3n1">2.65</td></tr>
          </table>
          <table>
            <tr><td class="t2">年度</td><td class="t2">營業收入</td><td class="t2">毛利率</td></tr>
            <tr><td class="t3n0">114</td><td class="t3n1">400,000</td><td class="t3n1">55.0</td></tr>
          </table>
        </body></html>
        """
        parsed_multi = _parse_dj_quarterly_eps_html(multi_table_html, "2330")
        self.assertEqual(len(parsed_multi), 1)
        self.assertAlmostEqual(parsed_multi[0]["eps_basic"], 2.65)
        self.assertEqual((parsed_multi[0]["year"], parsed_multi[0]["quarter"]), (2026, 1))

        # 2. Header with colspan="2" before 稅後每股盈餘(元): visual column index accurately shifted
        colspan_html = """
        <html><body>
          <table>
            <tr>
              <td class="t2">季別</td>
              <td class="t2" colspan="2">營收與毛利</td>
              <td class="t2">稅後每股盈餘(元)</td>
            </tr>
            <tr>
              <td class="t3n0">115.1Q</td>
              <td class="t3n1">999.0</td>
              <td class="t3n1">15.40</td>
              <td class="t3n1">13.50</td>
            </tr>
          </table>
        </body></html>
        """
        parsed_cs = _parse_dj_quarterly_eps_html(colspan_html, "2330")
        self.assertEqual(len(parsed_cs), 1)
        self.assertAlmostEqual(parsed_cs[0]["eps_basic"], 13.50)

        # 3. Reject diluted / pre-tax basic / discontinued / colspan-on-EPS headers
        for bad_header in (
            "稀釋每股盈餘(元)",
            "稅前基本每股盈餘(元)",
            "停業單位基本每股盈餘(元)",
        ):
            bad_html = f"""
            <html><body><table>
              <tr><td class="t2">季別</td><td class="t2">營收</td><td class="t2">{bad_header}</td></tr>
              <tr><td class="t3n0">115.1Q</td><td class="t3n1">100</td><td class="t3n1">12.0</td></tr>
            </table></body></html>
            """
            self.assertEqual(_parse_dj_quarterly_eps_html(bad_html, "2330"), [], f"Should reject {bad_header}")

        bad_span_eps_html = """
        <html><body><table>
          <tr><td class="t2">季別</td><td class="t2">營收</td><td class="t2" colspan="2">稅後每股盈餘(元)</td></tr>
          <tr><td class="t3n0">115.1Q</td><td class="t3n1">100</td><td class="t3n1">9.0</td><td class="t3n1">12.0</td></tr>
        </table></body></html>
        """
        self.assertEqual(_parse_dj_quarterly_eps_html(bad_span_eps_html, "2330"), [])

    def test_pick_eps_from_fs_finmind_type_eps_with_origin_name_and_tls_verify(self):
        # Case A: type="EPS" with 稅前 before 基本
        df_a = pd.DataFrame(
            [
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "稅前每股盈餘", "value": 9.5},
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "基本每股盈餘", "value": 4.2},
            ]
        )
        res_a = _pick_eps_from_fs(df_a)
        self.assertAlmostEqual(float(res_a.iloc[0]["eps_basic"]), 4.2)

        # Case B: type="EPS" with 停業 before 基本
        df_b = pd.DataFrame(
            [
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "停業單位基本每股盈餘", "value": 99.0},
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "基本每股盈餘", "value": 3.2},
            ]
        )
        res_b = _pick_eps_from_fs(df_b)
        self.assertAlmostEqual(float(res_b.iloc[0]["eps_basic"]), 3.2)

        # Case C: type="EPS" with 繼續營業 before 基本
        df_c = pd.DataFrame(
            [
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "繼續營業單位基本每股盈餘", "value": 8.0},
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "基本每股盈餘", "value": 4.2},
            ]
        )
        res_c = _pick_eps_from_fs(df_c)
        self.assertAlmostEqual(float(res_c.iloc[0]["eps_basic"]), 4.2)

        # Case D: type="EPS" with 稀釋 only -> eps_basic is NaN/None, eps_diluted is 3.9
        df_d = pd.DataFrame(
            [
                {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "稀釋每股盈餘", "value": 3.9},
            ]
        )
        res_d = _pick_eps_from_fs(df_d)
        self.assertTrue(pd.isna(res_d.iloc[0]["eps_basic"]))
        self.assertAlmostEqual(float(res_d.iloc[0]["eps_diluted"]), 3.9)

        # Case E: generic type="EPS" without origin_name still works as fallback
        df_e = pd.DataFrame(
            [{"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "", "value": 5.1}]
        )
        res_e = _pick_eps_from_fs(df_e)
        self.assertAlmostEqual(float(res_e.iloc[0]["eps_basic"]), 5.1)

        # TLS verification enabled in _fetch_twse_monthly_revenue
        seen_verify: list[bool] = []

        def fake_rev_get(url, **kwargs):
            seen_verify.append(bool(kwargs.get("verify")))
            resp = MagicMock()
            resp.status_code = 404
            resp.content = b""
            return resp

        with patch("backend.services.financial_loader.requests.get", side_effect=fake_rev_get):
            _fetch_twse_monthly_revenue(115, 6, "sii")
        self.assertTrue(seen_verify)
        self.assertTrue(all(seen_verify))

    def test_audit_valuation_data_dirty_revenue_inf_jump_integer_split_and_1digit_industry(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        run_migrations(engine)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(
                text(
                    "CREATE TABLE kline_technical ("
                    "date TEXT NOT NULL, stock_id TEXT NOT NULL, "
                    "open INTEGER, high INTEGER, low INTEGER, close INTEGER, volume INTEGER, "
                    "PRIMARY KEY (date, stock_id))"
                )
            )
            conn.execute(text("DROP TABLE IF EXISTS monthly_revenue"))
            conn.execute(
                text(
                    "CREATE TABLE monthly_revenue ("
                    "date TEXT NOT NULL, stock_id TEXT NOT NULL, revenue REAL, "
                    "revenue_year TEXT, revenue_month TEXT, yoy_pct REAL, PRIMARY KEY (date, stock_id))"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO stock_basic VALUES "
                    "('2454', '聯發科', '24'), ('2330', '台積電', '4')"
                )
            )
            # Dirty empty-string revenue_year/month must not crash audit_valuation_data
            conn.execute(
                text(
                    "INSERT INTO monthly_revenue VALUES "
                    "('2026-06-01', '2330', 100000.0, '', '', 10.0), "
                    "('2026-05-01', '2330', 95000.0, 'bad', 'bad', 8.0)"
                )
            )
            # INTEGER close -50% split (100 -> 50) + extreme close (1.0 -> 1e308) producing inf jump*100
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('2026-07-09', '2454', 100, 100, 100, 100, 1000), "
                    "('2026-07-10', '2454', 50, 50, 50, 50, 1000), "
                    "('2026-07-09', '2330', 1, 1, 1, 1.0, 1000), "
                    "('2026-07-10', '2330', 1, 1, 1, 1e308, 1000)"
                )
            )
            # Tiny official_pe = 1e-308 -> rel_diff overflows to inf; 1-digit raw industry code '改用4前瞻PE'
            conn.execute(
                text(
                    "INSERT INTO daily_market_valuation(date, stock_id, official_pe, source, updated_at) "
                    "VALUES ('2026-07-10', '2330', 1e-308, 'twse_openapi', '2026-07-10')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO valuation_snapshot(stock_id, as_of, current_close, ttm_eps, status, status_reason, "
                    "price_b1, price_b2, price_b3, price_b4, price_b5) "
                    "VALUES ('2330', '2026-07-10', 100.0, 10.0, 'ok_peer_pe', '精細族群不足，改用4前瞻PE', 80, 90, 100, 110, 120)"
                )
            )

        with Session(engine) as db:
            report = audit_valuation_data(db, as_of=date(2026, 7, 10), record_audit=True)
        # Strict JSON (allow_nan=False) must succeed with zero NaN/Inf
        json.dumps(report, allow_nan=False)
        self.assertEqual(report["raw_industry_code_reason_count"], 1)
        self.assertEqual(report["split_discontinuity_stock_count"], 2)
        sample_by_sid = {item["stock_id"]: item for item in report["split_discontinuity_sample"]}
        self.assertAlmostEqual(sample_by_sid["2454"]["max_abs_jump_pct"], 50.0, places=2)
        self.assertIsNone(sample_by_sid["2330"]["max_abs_jump_pct"])
        self.assertEqual(report["official_pe_divergence_count"], 1)
        self.assertIsNone(report["official_pe_divergence_sample"][0]["relative_diff_pct"])
        engine.dispose()

    def test_ensure_valuation_inputs_skips_post_cutoff_and_subyear_ipo_mops_loop(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, list_date) VALUES
                      ('2330', '台積電', '半導體業', '2000-01-01'),
                      ('7701', '剛上市股', '半導體業', '2026-06-01'),
                      ('7702', '未滿一年股', '半導體業', '2025-09-01')
                    """
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-07-10', '2330', 1000, 1010, 990, 1000, 5000)"
                )
            )
            # 2330 has 16 real quarters through 2026Q1; 7702 (<1y IPO, listed 2025-09-01, target_depth=2) has 2 quarters;
            # 7701 listed 2026-06-01 (> expected_eps_date 2026-03-31) has 0 quarters.
            for idx in range(16):
                yr = 2022 + ((1 + idx) // 4)
                q = ((1 + idx) % 4) + 1
                m = q * 3
                d = 31 if m in (3, 12) else 30
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 10.0, :y, :q, 'mops')"),
                    {"d": f"{yr:04d}-{m:02d}-{d:02d}", "y": yr, "q": q},
                )
            for qd, y, q in [("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '7702', 2.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )

        with Session(engine) as db:
            with (
                patch("backend.services.refresh_pipeline.taipei_today", return_value=date(2026, 7, 10)),
                patch("backend.services.refresh_pipeline.load_latest_monthly_revenue", return_value={"rows_upserted": 0}),
                patch("backend.services.refresh_pipeline.sync_daily_market_valuation", return_value={"rows": 0}),
                patch("backend.services.refresh_pipeline.sync_curated_valuation_inputs", return_value={"estimates": 0}),
                patch("backend.services.refresh_pipeline.discover_forward_eps_candidates", return_value={"added": 0}),
                patch("backend.services.refresh_pipeline.sync_capital_snapshots", return_value={"rows": 0}),
                patch("backend.services.refresh_pipeline.load_real_eps_mops") as mock_mops,
                patch("backend.services.refresh_pipeline.load_real_eps_sinotrade") as mock_sino,
                patch("backend.services.refresh_pipeline.build_monthly_pe", return_value={"rows_upserted": 0}),
            ):
                res = ensure_valuation_inputs(db)

        mock_mops.assert_not_called()
        mock_sino.assert_not_called()
        self.assertEqual(res["eps_shallow_before"], 0)
        self.assertEqual(res["eps_missing_or_partial"], 0)
        self.assertEqual(res["eps"], {"status": "already_ready"})
        engine.dispose()

    def test_list_valuations_q_search_matches_raw_numeric_industry_codes_without_theme_row(self):
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('3711', '日月光投控', '24'),
                      ('1504', '東元', '5'),
                      ('2882', '國泰金', '17')
                    """
                )
            )
            # Intentionally NO stock_theme_cache rows!
            conn.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(
                      stock_id, as_of, current_close, annual_eps_est, forecast_eps,
                      tier, status, band_metric
                    ) VALUES
                      ('3711', '2026-07-10', 150.0, 10.0, 10.0, '合理', 'ok_own_pe', 'pe'),
                      ('1504', '2026-07-10', 55.0, 3.0, 3.0, '合理', 'ok_own_pe', 'pe'),
                      ('2882', '2026-07-10', 60.0, 5.0, 5.0, '便宜', 'ok_own_pe', 'pe')
                    """
                )
            )
        with Session(engine) as db:
            by_full = list_valuations(db, q="半導體業")
            by_partial = list_valuations(db, q="半導體")
            by_unpadded_code = list_valuations(db, q="電機")
        self.assertEqual([x["stock_id"] for x in by_full], ["3711"])
        self.assertEqual([x["stock_id"] for x in by_partial], ["3711"])
        self.assertEqual([x["stock_id"] for x in by_unpadded_code], ["1504"])
        engine.dispose()

    def test_r3_roc_date_zero_year_unicode_dividend_year_and_openapi_quarter_guards(self):
        # R3-1: ROC year 0 ('0000101') & Unicode digits must return None while valid ROC dates parse cleanly
        self.assertIsNone(_roc_date("0000101"))
        self.assertIsNone(_roc_date("000/01/01"))
        self.assertIsNone(_roc_date("115²²²²"))
        self.assertIsNone(_roc_date("2026²²²²"))
        self.assertIsNone(_roc_date("115/05/²"))
        self.assertEqual(_roc_date("1150529"), "2026-05-29")
        self.assertEqual(_roc_date("115年05月29日"), "2026-05-29")

        # R3-2a: Unicode superscript digits in _parse_optional_dividend_year return None cleanly
        self.assertIsNone(_parse_optional_dividend_year("114²"))
        self.assertIsNone(_parse_optional_dividend_year("²"))
        self.assertIsNone(_parse_optional_dividend_year("0"))
        self.assertEqual(_parse_optional_dividend_year("114"), 2025)
        self.assertEqual(_parse_optional_dividend_year("2025"), 2025)

        # R3-2b: _parse_openapi_quarter rejects Unicode digits, ROC year <= 0, and out-of-range years
        self.assertIsNone(_parse_openapi_quarter({"年度": "²²²", "季別": "1"}))
        self.assertIsNone(_parse_openapi_quarter({"年度": "114", "季別": "²"}))
        self.assertIsNone(_parse_openapi_quarter({"年度": "000", "季別": "1"}))
        self.assertIsNone(_parse_openapi_quarter({"資料年月": "00003"}))
        self.assertIsNone(_parse_openapi_quarter({"資料年月": "114²²"}))
        self.assertIsNone(_parse_openapi_quarter({"年度": "999", "季別": "1"}))
        self.assertEqual(_parse_openapi_quarter({"資料年月": "11403"}), (2025, 1))
        self.assertEqual(_parse_openapi_quarter({"年度": "114", "季別": "2"}), (2025, 2))

        # E2E: '0000101' falls back to as_of / taipei_today AND mid-batch '114²' never aborts TWSE sync
        engine = self._new_engine()

        def fake_dmv_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "BWIBBU_ALL" in url:
                resp.json.return_value = [
                    {"Date": "0000101", "Code": "2330", "PEratio": "18.5", "PBratio": "5.2", "DividendYield": "1.6", "DividendYear": "114"},
                    {"Date": "1150529", "Code": "2317", "PEratio": "14.0", "PBratio": "2.1", "DividendYield": "3.2", "DividendYear": "114²"},
                    {"Date": "1150529", "Code": "2454", "PEratio": "20.0", "PBratio": "4.8", "DividendYield": "2.8", "DividendYear": "114"},
                ]
            else:
                resp.json.return_value = []
            return resp

        def fake_cap_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "t187ap03_L" in url:
                resp.json.return_value = [
                    {"公司代號": "2330", "已發行普通股數或TDR原股發行股數": "25,932,000,000", "出表日期": "0000101", "產業別": "24"},
                ]
            else:
                resp.json.return_value = []
            return resp

        with Session(engine) as db:
            with patch("backend.services.valuation_inputs.requests.get", side_effect=fake_dmv_get):
                dmv_res = sync_daily_market_valuation(db, as_of=date(2026, 5, 29))
            with (
                patch("backend.services.valuation_inputs.taipei_today", return_value=date(2026, 5, 29)),
                patch("backend.services.valuation_inputs.requests.get", side_effect=fake_cap_get),
            ):
                cap_res = sync_capital_snapshots(db)
            # Also poison a DB row with dividend_year='114²' and '²' directly
            db.execute(
                text(
                    "INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, dividend_year, source, updated_at) "
                    "VALUES ('2026-05-29', '9998', 12.0, 1.5, 4.0, '114²', 'twse_openapi', '2026-05-29'), "
                    "('2026-05-29', '9999', 11.0, 1.4, 3.0, '²', 'twse_openapi', '2026-05-29')"
                )
            )
            db.commit()
            dmv_map = latest_daily_market_valuation_map(db, as_of=date(2026, 5, 29))
            cap_date = db.execute(
                text("SELECT date FROM stock_capital_snapshot WHERE stock_id='2330'")
            ).scalar()

        self.assertEqual(dmv_res["errors"], [])
        self.assertEqual(dmv_res["twse_rows"], 3)
        self.assertEqual(cap_res["rows"], 1)
        self.assertEqual(cap_date, "2026-05-29")
        self.assertEqual(dmv_map["2330"]["date"], "2026-05-29")
        self.assertAlmostEqual(dmv_map["2330"]["pb_ratio"], 5.2)
        self.assertIsNone(dmv_map["2317"]["dividend_year"])
        self.assertAlmostEqual(dmv_map["2454"]["pb_ratio"], 4.8)
        self.assertIsNone(dmv_map["9998"]["dividend_year"])
        self.assertIsNone(dmv_map["9999"]["dividend_year"])
        engine.dispose()

    def test_r3_sinotrade_annual_table_before_quarterly_data_colspan_and_dirty_revenue_yoy(self):
        # R3-6a: Earlier '期間' annual table must NOT hijack subsequent '季別' quarterly table
        annual_then_quarterly_html = """
        <html><body>
          <table>
            <tr><td class="t2">期間</td><td class="t2">營業收入</td><td class="t2">稅後每股盈餘(元)</td></tr>
            <tr><td class="t3n0">114年</td><td class="t3n1">400,000</td><td class="t3n1">12.50</td></tr>
          </table>
          <table>
            <tr><td class="t2">季別</td><td class="t2">營業收入</td><td class="t2">稅後每股盈餘(元)</td></tr>
            <tr><td class="t3n0">115.1Q</td><td class="t3n1">100,000</td><td class="t3n1">2.65</td></tr>
          </table>
        </body></html>
        """
        parsed = _parse_dj_quarterly_eps_html(annual_then_quarterly_html, "2330")
        self.assertEqual(len(parsed), 1)
        self.assertAlmostEqual(parsed[0]["eps_basic"], 2.65)
        self.assertEqual((parsed[0]["year"], parsed[0]["quarter"]), (2026, 1))

        # R3-6b: Data row carrying td colspan="2" must be rejected even when len(tds) == total_header_span
        colspan_shift_html = """
        <html><body>
          <table>
            <tr>
              <td class="t2">季別</td>
              <td class="t2">營收</td>
              <td class="t2">稅後每股盈餘(元)</td>
            </tr>
            <tr>
              <td class="t3n0">115.1Q</td>
              <td class="t3n1" colspan="2">100,000</td>
              <td class="t3n1">999.99</td>
            </tr>
            <tr>
              <td class="t3n0">114.4Q</td>
              <td class="t3n1">95,000</td>
              <td class="t3n1">3.25</td>
            </tr>
          </table>
        </body></html>
        """
        parsed_cs = _parse_dj_quarterly_eps_html(colspan_shift_html, "2330")
        self.assertEqual(len(parsed_cs), 1)
        self.assertEqual((parsed_cs[0]["year"], parsed_cs[0]["quarter"]), (2025, 4))
        self.assertAlmostEqual(parsed_cs[0]["eps_basic"], 3.25)

        # R3-7: _recalc_monthly_revenue_yoy survives dirty revenue_year='' / 'bad' / 9e999 without aborting clean stocks
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE monthly_revenue (
                      date TEXT NOT NULL, stock_id TEXT NOT NULL, revenue REAL,
                      revenue_year TEXT, revenue_month TEXT, yoy_pct REAL, updated_at TEXT,
                      PRIMARY KEY (date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) VALUES
                      ('2025-05-01', '9999', 100.0, '', '', NULL),
                      ('2026-05-01', '9999', 120.0, 'bad', 'bad', NULL),
                      ('2026-04-01', '9998', 150.0, 9e999, '²', NULL),
                      ('2025-05-01', '2330', 1000.0, 2025, 5, NULL),
                      ('2026-05-01', '2330', 1250.0, 2026, 5, NULL)
                    """
                )
            )
        with Session(engine) as db:
            updated = _recalc_monthly_revenue_yoy(db)
            yoy_2330 = db.execute(
                text("SELECT yoy_pct FROM monthly_revenue WHERE stock_id='2330' AND date='2026-05-01'")
            ).scalar()
            yoy_9999 = db.execute(
                text("SELECT yoy_pct FROM monthly_revenue WHERE stock_id='9999' AND date='2026-05-01'")
            ).scalar()
        self.assertGreaterEqual(updated, 1)
        self.assertAlmostEqual(float(yoy_2330), 25.0, places=4)
        self.assertAlmostEqual(float(yoy_9999), 20.0, places=4)
        engine.dispose()

    def test_empirical_quantile_anchors_eliminate_right_tail_special_inflation(self):
        # 48 normal months around 12..16x + 12 right-tail spike months around 36..58x.
        # Old linear spacing from p10..p90 put anchor[1] near 21x, mislabeling the 14.5x median as 特價!
        right_skewed = [12.0 + (i % 16) * 0.25 for i in range(48)] + [36.0 + i * 2.0 for i in range(12)]
        anchors = robust_six_anchors(right_skewed)
        self.assertIsNotNone(anchors)
        assert anchors is not None
        self.assertEqual(len(anchors), 6)
        # Strict monotonicity
        self.assertTrue(all(anchors[i] < anchors[i + 1] for i in range(5)))
        # Median (~14.5x) must sit inside the 合理 band (anchors[2] < 14.5 <= anchors[3]), NOT 特價 (<= anchors[1])!
        median_pe = sorted(right_skewed)[len(right_skewed) // 2]
        self.assertGreater(median_pe, anchors[1])
        self.assertGreater(median_pe, anchors[2])
        self.assertLessEqual(median_pe, anchors[3])

    def test_split_and_par_value_change_eps_calibration_via_official_pe(self):
        as_of = date(2026, 7, 10)
        engine = self._new_engine()
        with engine.begin() as conn:
            # 1) 5904 寶雅* (par-value change * stock): pre-split TTM EPS=23.0 vs post-split close=50.6 & official_pe=17.03
            # 2) 6669 緯穎 (non-* scale divergence > 2.2x): stale TTM EPS=345 vs close=2000 & official_pe=14.56
            # 3) 2330 台積電 (normal stock, ratio=1.15 < 2.2): must NOT be calibrated
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('5904', '寶雅*', '貿易百貨'),
                      ('6669', '緯穎', '電腦及週邊設備業'),
                      ('2330', '台積電', '半導體業')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-10', '5904', 50.6, 51.0, 50.0, 50.6, 3000),
                      ('2026-07-10', '6669', 2000.0, 2010.0, 1990.0, 2000.0, 3000),
                      ('2026-07-10', '2330', 1000.0, 1010.0, 990.0, 1000.0, 5000)
                    """
                )
            )
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES
                          (:d, '5904', 5.75, :y, :q, 'mops'),
                          (:d, '6669', 86.25, :y, :q, 'mops'),
                          (:d, '2330', 12.50, :y, :q, 'mops')
                        """
                    ),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                ym = f"{yr:04d}-{mo:02d}"
                for sid, base_pe in [("5904", 16.0), ("6669", 12.0), ("2330", 14.0)]:
                    conn.execute(
                        text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, :sid, 100, 5, :pe)"),
                        {"ym": ym, "sid": sid, "pe": base_pe + idx * 0.5},
                    )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at) VALUES
                      ('2026-07-10', '5904', 17.03, 7.5, 3.0, 'tpex_openapi', '2026-07-10'),
                      ('2026-07-10', '6669', 14.56, 6.2, 2.5, 'twse_openapi', '2026-07-10'),
                      ('2026-07-10', '2330', 23.00, 6.0, 1.8, 'twse_openapi', '2026-07-10')
                    """
                )
            )
        with Session(engine) as db:
            rebuild_valuation_snapshot(db, as_of)
            poya = get_valuation(db, "5904", as_of)
            wiwynn = get_valuation(db, "6669", as_of)
            tsmc = get_valuation(db, "2330", as_of)

        # 5904 calibrated to 50.6 / 17.03 ≈ 2.9712 instead of unadjusted 23.0!
        self.assertAlmostEqual(poya["snapshot"]["ttm_eps"], 50.6 / 17.03, places=3)
        self.assertAlmostEqual(poya["snapshot"]["forecast_eps"], 50.6 / 17.03, places=3)
        self.assertAlmostEqual(poya["estimates"]["forecast_eps"], 50.6 / 17.03, places=3)
        self.assertIn("official_pe_eps_calibrated", poya["quality_flags"])
        self.assertLess(poya["fair_price"], 90.0)

        # 6669 calibrated to 2000 / 14.56 ≈ 137.36 instead of 345.0!
        self.assertAlmostEqual(wiwynn["snapshot"]["forecast_eps"], 2000.0 / 14.56, places=2)
        self.assertIn("official_pe_eps_calibrated", wiwynn["quality_flags"])

        # 2330 stays untouched (50.0 TTM)
        self.assertAlmostEqual(tsmc["snapshot"]["ttm_eps"], 50.0, places=3)
        self.assertNotIn("official_pe_eps_calibrated", tsmc["quality_flags"])
        engine.dispose()

    def test_quarter_seasonality_bounds_and_reported_run_rate_cap_prevent_4967_explosion(self):
        as_of = date(2026, 12, 31)
        # Prior years had distorted Q1-Q3 share of 0.15 (outside [0.58, 0.88] for k=3),
        # while 2026 Q1-Q3 boomed to 75.0 (Q4 2025=15.0 -> TTM=90.0).
        df = pd.DataFrame(
            [
                {"date": pd.Timestamp("2024-03-31"), "eps": 0.5, "year": 2024, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2024-06-30"), "eps": 0.5, "year": 2024, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2024-09-30"), "eps": 0.5, "year": 2024, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2024-12-31"), "eps": 8.5, "year": 2024, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2025-03-31"), "eps": 0.5, "year": 2025, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2025-06-30"), "eps": 0.5, "year": 2025, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2025-09-30"), "eps": 0.5, "year": 2025, "quarter": 3, "source": "mops"},
                {"date": pd.Timestamp("2025-12-31"), "eps": 15.0, "year": 2025, "quarter": 4, "source": "mops"},
                {"date": pd.Timestamp("2026-03-31"), "eps": 15.0, "year": 2026, "quarter": 1, "source": "mops"},
                {"date": pd.Timestamp("2026-06-30"), "eps": 25.0, "year": 2026, "quarter": 2, "source": "mops"},
                {"date": pd.Timestamp("2026-09-30"), "eps": 35.0, "year": 2026, "quarter": 3, "source": "mops"},
            ]
        )
        est = estimate_eps(
            None,
            "4967",
            as_of,
            prefetched_eps=df,
            prefetched_rev_yoys=[200.0, 200.0, 200.0],
            prefetched_consensus=None,
            has_prefetched_consensus=True,
            prefetched_group="記憶體模組",
            prefetched_industry="半導體業",
        )
        # Share 0.15 is rejected for k=3 -> falls back to linear 75/3*4 = 100.0 instead of 75/0.15 = 500.0!
        self.assertFalse(est["ytd_seasonality_adjusted"])
        self.assertAlmostEqual(est["ytd_annualized"], 100.0, places=3)
        self.assertTrue(est["is_cyclical"])
        # Forecast EPS capped at <= TTM * 1.45 (90 * 1.45 = 130.5)
        self.assertLessEqual(est["forecast_eps"], est["ttm"] * 1.45 + 1e-6)

    def test_etf_and_tdr_excluded_and_purged_from_valuation_snapshot(self):
        as_of = date(2026, 7, 10)
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry) VALUES
                      ('0050', '元大台灣50', 'ETF'),
                      ('00878', '國泰永續高股息', 'ETF'),
                      ('9103', '美德醫-DR', '生技醫療業'),
                      ('2330', '台積電', '半導體業')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-10', '0050', 180, 181, 179, 180.0, 9000),
                      ('2026-07-10', '00878', 22, 22.1, 21.9, 22.0, 9000),
                      ('2026-07-10', '9103', 6, 6.1, 5.9, 6.0, 1000),
                      ('2026-07-10', '2330', 1000, 1010, 990, 1000.0, 5000)
                    """
                )
            )
            # Pre-seed stale ETF snapshot row to verify purge on rebuild
            conn.execute(
                text(
                    """
                    INSERT INTO valuation_snapshot(stock_id, as_of, current_close, tier, status)
                    VALUES ('0050', '2026-07-09', 179.0, '未知', 'no_shares')
                    """
                )
            )
        with Session(engine) as db:
            res = rebuild_valuation_snapshot(db, as_of)
            sids = {
                str(r[0])
                for r in db.execute(text("SELECT stock_id FROM valuation_snapshot")).fetchall()
            }
        self.assertEqual(sids, {"2330"})
        self.assertGreaterEqual(res["purged_stale"], 1)
        engine.dispose()

    def test_pb_primary_promotion_for_steel_cyclical_dram_and_loss_rescue(self):
        as_of = date(2026, 7, 10)
        engine = self._new_engine()
        with engine.begin() as conn:
            # 1) 7 steel stocks (2002 + 6 peers >= MIN_PB_INDUSTRY_PEERS=6): 2002 has tiny positive EPS (400x PE)
            #    -> must promote to ok_peer_pb with band_metric='pb', current_pe=None, cyclical_pb_primary flag!
            steel_ids = ["2002", "2006", "2009", "2010", "2012", "2013", "2014"]
            for idx, sid in enumerate(steel_ids):
                conn.execute(
                    text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :n, '鋼鐵工業')"),
                    {"s": sid, "n": f"鋼鐵{sid}"},
                )
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', :s, 20, 21, 19, 20.0, 2000)"),
                    {"s": sid},
                )
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) VALUES ('2026-07-10', :s, :pb, 'twse_openapi', '2026-07-10')"),
                    {"s": sid, "pb": 0.70 + idx * 0.15},
                )
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2002', 0.0125, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )

            # 2) 2408 南亞科 (DRAM cyclical peak with fwd_pe=4.6x < 6.0 and 24m own PB history) -> ok_own_pb!
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2408', '南亞科', '半導體業')"))
            conn.execute(text("INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group) VALUES ('2408', '南亞科', '半導體業', 'DRAM')"))
            conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', '2408', 230, 232, 228, 230.0, 5000)"))
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2408', 12.5, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) VALUES (:d, '2408', :pb, 'twse_openapi', '2026-07-10')"),
                    {"d": f"{yr:04d}-{mo:02d}-15", "pb": 0.90 + idx * 0.08},
                )

            # 3) Loss-making non-cyclical tech stock 6999 without 12M revenue, but 24m own PB history -> rescued to ok_own_pb!
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('6999', '虧損科技', '其他電子業')"))
            conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', '6999', 50, 51, 49, 50.0, 1000)"))
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '6999', -1.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) VALUES (:d, '6999', :pb, 'twse_openapi', '2026-07-10')"),
                    {"d": f"{yr:04d}-{mo:02d}-15", "pb": 1.0 + idx * 0.05},
                )

            # 4) Windfall <4.5x PE stock 4967 (misclassified in non-cyclical group) with 24m own PB -> ok_own_pb!
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('4967', '十銓', '半導體業')"))
            conn.execute(text("INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group) VALUES ('4967', '十銓', '半導體業', '伺服器代工-ODM/OEM')"))
            conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', '4967', 206, 208, 204, 206.0, 4000)"))
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '4967', 22.5, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) VALUES (:d, '4967', :pb, 'twse_openapi', '2026-07-10')"),
                    {"d": f"{yr:04d}-{mo:02d}-15", "pb": 1.1 + idx * 0.06},
                )

            # 5) Healthy financial stock 2882 with 24m own PE (~12x) and ONLY spot PB (no 20m own PB) -> preserves ok_own_pe!
            fin_peers = ["2882", "2883", "2884", "2885", "2886", "2887", "2888"]
            for idx, fsid in enumerate(fin_peers):
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :s, '金融保險')"), {"s": fsid})
                conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-10', :s, 60, 61, 59, 60.0, 3000)"), {"s": fsid})
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, pb_ratio, source, updated_at) VALUES ('2026-07-10', :s, :pb, 'twse_openapi', '2026-07-10')"),
                    {"s": fsid, "pb": 0.70 + idx * 0.12},
                )
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2882', 1.25, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            for idx in range(24):
                yr = 2024 + ((6 + idx) // 12)
                mo = ((6 + idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2882', 60, 5, :pe)"),
                    {"ym": f"{yr:04d}-{mo:02d}", "pe": 9.0 + idx * 0.3},
                )

        with Session(engine) as db:
            rebuild_valuation_snapshot(db, as_of)
            csc = get_valuation(db, "2002", as_of)
            csc_row = list_valuations(db, stock_ids="2002")[0]
            nanya = get_valuation(db, "2408", as_of)
            loss_tech = get_valuation(db, "6999", as_of)
            teamgroup = get_valuation(db, "4967", as_of)
            cathay = get_valuation(db, "2882", as_of)

        # 2002 中鋼 -> ok_peer_pb, current_pe=None, scenario_valuations has pb entry
        self.assertEqual(csc["snapshot"]["status"], "ok_peer_pb")
        self.assertEqual(csc["snapshot"]["band_metric"], "pb")
        self.assertIsNone(csc_row["current_pe"])
        self.assertIn("cyclical_pb_primary", csc["quality_flags"])
        self.assertTrue(csc["pb_reference"]["cross_sectional_only"])
        self.assertEqual(len(csc["scenario_valuations"]), 1)
        self.assertEqual(csc["scenario_valuations"][0]["band_metric"], "pb")

        # 2408 南亞科 (ttm=50, close=230 -> PE=4.6x < 6.0) -> ok_own_pb
        self.assertEqual(nanya["snapshot"]["status"], "ok_own_pb")
        self.assertEqual(nanya["snapshot"]["band_metric"], "pb")
        self.assertIsNone(nanya["snapshot"]["current_pe"])
        self.assertIn("cyclical_pb_primary", nanya["quality_flags"])
        self.assertFalse(nanya["pb_reference"]["cross_sectional_only"])

        # 6999 loss-making rescued by P/B when P/S has no 12M revenue
        self.assertEqual(loss_tech["snapshot"]["status"], "ok_own_pb")
        self.assertEqual(loss_tech["snapshot"]["band_metric"], "pb")
        self.assertNotIn("cyclical_pb_primary", loss_tech["quality_flags"])

        # 4967 windfall PE=2.29x < 4.5x -> ok_own_pb even outside cyclical group labels
        self.assertEqual(teamgroup["snapshot"]["status"], "ok_own_pb")
        self.assertEqual(teamgroup["snapshot"]["band_metric"], "pb")
        self.assertIn("cyclical_pb_primary", teamgroup["quality_flags"])

        # 2882 healthy 12x own PE without 20m own PB history -> keeps ok_own_pe (with pb_reference still attached)
        self.assertEqual(cathay["snapshot"]["status"], "ok_own_pe")
        self.assertEqual(cathay["snapshot"]["band_metric"], "pe")
        self.assertIsNotNone(cathay["pb_reference"])
        engine.dispose()

    def test_mops_utf8_sig_csv_decoding_yoy_parsing_and_12m_backfill(self):
        csv_text = (
            "出表日期,資料年月,公司代號,公司名稱,產業別,營業收入-當月營收,營業收入-上月營收,營業收入-去年當月營收,營業收入-上月比較增減(%),營業收入-去年同月增減(%)\n"
            "115/09/10,115/08,2330,台積電,半導體業,250000000,240000000,200000000,4.17,25.00\n"
            "115/09/10,115/08,8358,金居,電子零組件業,650000,620000,500000,4.84,30.00\n"
        )
        # 1) UTF-8-SIG bytes (modern mopsov format) & CP950 bytes (legacy format) both decode cleanly
        utf8_sig_bytes = csv_text.encode("utf-8-sig")
        cp950_bytes = csv_text.encode("cp950")
        decoded_utf8 = _decode_mops_csv_bytes(utf8_sig_bytes)
        decoded_cp950 = _decode_mops_csv_bytes(cp950_bytes)
        self.assertIn("公司代號", decoded_utf8)
        self.assertIn("公司代號", decoded_cp950)
        parsed = _parse_twse_monthly_csv(decoded_utf8, 2026, 8)
        self.assertEqual(len(parsed), 2)
        by_sid = {r["stock_id"]: r for r in parsed}
        self.assertAlmostEqual(by_sid["2330"]["revenue"], 250000000.0)
        self.assertAlmostEqual(by_sid["2330"]["yoy_pct"], 25.0)
        self.assertAlmostEqual(by_sid["8358"]["yoy_pct"], 30.0)

        # 2) load_latest_monthly_revenue backfills missing trailing months from MOPS UTF-8-SIG CSVs
        engine = self._new_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體業')"))
            # Seed only latest month (2026-11) -> 11 missing months in trailing 12M window
            conn.execute(
                text("INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) VALUES ('2026-11-01', '2330', 300000, 2026, 11, 20.0)")
            )

        def fake_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "openapi" in url:
                resp.status_code = 200
                resp.json.return_value = [
                    {"公司代號": "2330", "資料年月": "11511", "營業收入-當月營收": "300000", "營業收入-去年同月增減(%)": "20.0"},
                ]
                return resp
            if "mopsov.twse.com.tw/nas/t21/sii/" in url:
                resp.status_code = 200
                resp.content = utf8_sig_bytes
                return resp
            resp.status_code = 404
            resp.content = b""
            return resp

        with Session(engine) as db:
            with patch("backend.services.financial_loader.requests.get", side_effect=fake_get):
                res = load_latest_monthly_revenue(db)
            distinct_months = db.execute(
                text("SELECT COUNT(DISTINCT date) FROM monthly_revenue WHERE stock_id='2330'")
            ).scalar()
        self.assertEqual(res["backfill_months_filled"], 11)
        self.assertEqual(int(distinct_months or 0), 12)
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
