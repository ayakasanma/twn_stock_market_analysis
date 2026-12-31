"""Tier 1 Feature Coverage — Valuation Data Accuracy & Backend Contracts (V-ACC-01..V-ACC-08).

Exercises all 16 valuation archetypes (A1..A16) strictly through public backend services,
mocked `requests.sessions.Session.request`, SQL schema checks, and FastAPI ASGI endpoints.
Never imports private `_`-prefixed backend helpers; never mutates repo `chip_strategy.db`.
"""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd
from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    DAILY_MARKET_VALUATION_COLS,
    VALUATION_AS_OF,
    build_valuation_universe_db,
    collect_database_status_keys,
    has_table_columns,
    initialize_db_file,
    open_db_session,
    open_readonly_session,
    patch_taipei_today,
)
from tests_e2e.helpers.contracts import (
    asgi_request_json,
    assert_all_finite,
    require_contract_attr,
)


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, json_data: Any = None, text_data: str = "", raw_bytes: bytes | None = None) -> None:
        self.status_code = status_code
        self._json = json_data
        self._text = text_data
        self.content = raw_bytes if raw_bytes is not None else text_data.encode("utf-8")
        self.encoding = "utf-8"

    @property
    def text(self) -> str:
        return self._text

    def json(self) -> Any:
        if self._json is not None:
            return self._json
        return json.loads(self._text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestT1ValuationAccuracy(unittest.TestCase):
    """Feature coverage for V-ACC-01 through V-ACC-08."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t1_val_acc_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "valuation_universe.db"
        self.meta = build_valuation_universe_db(self.db_path, as_of=VALUATION_AS_OF)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. V-ACC-01: Strict 4Q contiguous TTM across build_monthly_pe, estimate_eps, rebuild & PIT
    def test_v_acc_01_strict_4q_contiguous_ttm_across_pipeline(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            estimate_eps,
            evaluate_valuation_pit,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            # 8358 early months (2021-11..2022-04, before 4th quarter 2022Q1 becomes available 2022-05-15) MUST exist & have NULL pe!
            early_total_rows = int(
                db.execute(
                    text("SELECT COUNT(*) FROM monthly_pe WHERE stock_id='8358' AND ym < '2022-05'")
                ).scalar()
                or 0
            )
            self.assertGreaterEqual(
                early_total_rows,
                6,
                f"V-ACC-01: 8358 must have >= 6 early (<4Q) monthly_pe rows (2021-11..2022-04), got {early_total_rows}",
            )
            early_pe_rows = db.execute(
                text(
                    "SELECT ym, pe FROM monthly_pe "
                    "WHERE stock_id='8358' AND ym < '2022-05' AND pe IS NOT NULL"
                )
            ).fetchall()
            self.assertEqual(
                early_pe_rows,
                [],
                f"V-ACC-01: 8358 months with <4Q available must have NULL monthly_pe.pe, got {early_pe_rows}",
            )

            # Partial (<4Q: 7001..7003) and gap (7004) never had 4 contiguous quarters -> 0 non-null monthly_pe rows across all months
            for sid in ("7001", "7002", "7003", "7004"):
                est = estimate_eps(db, sid, as_of=VALUATION_AS_OF)
                self.assertIsNone(est["ttm"], f"V-ACC-01: {sid} must have ttm=None, got {est['ttm']}")
                pe_cnt = int(
                    db.execute(
                        text("SELECT COUNT(*) FROM monthly_pe WHERE stock_id=:sid AND pe IS NOT NULL"),
                        {"sid": sid},
                    ).scalar()
                    or 0
                )
                self.assertEqual(pe_cnt, 0, f"V-ACC-01: {sid} must have 0 non-null monthly_pe rows, got {pe_cnt}")

            # Stale 2023 EPS (7005): valid in mid-2024, MUST be stale (ttm=None & 0 non-null monthly_pe) in 2025-06..2026-07!
            est_7005 = estimate_eps(db, "7005", as_of=VALUATION_AS_OF)
            self.assertIsNone(est_7005["ttm"], f"V-ACC-01: stale 7005 must have ttm=None at 2026-07-15, got {est_7005['ttm']}")
            stale_pe_7005 = int(
                db.execute(
                    text("SELECT COUNT(*) FROM monthly_pe WHERE stock_id='7005' AND ym >= '2025-06' AND pe IS NOT NULL")
                ).scalar()
                or 0
            )
            self.assertEqual(stale_pe_7005, 0, f"V-ACC-01: stale 7005 must have 0 non-null monthly_pe rows in 2025-06+, got {stale_pe_7005}")

            # 7006 (8Q constant-15x): zero inflated PE rows > 15.01!
            inflated = db.execute(
                text("SELECT ym, pe FROM monthly_pe WHERE stock_id='7006' AND pe > 15.01")
            ).fetchall()
            self.assertEqual(
                inflated,
                [],
                f"V-ACC-01: 7006 constant-15x trap must never emit inflated PE > 15.01, got {inflated}",
            )

        with open_readonly_session(self.db_path) as ro_db:
            pit = evaluate_valuation_pit(ro_db, as_of=VALUATION_AS_OF, stock_ids=["7001", "7004", "7005", "8358"])
        for sid in ("7001", "7004", "7005"):
            self.assertIsNone(pit[sid]["ttm_eps"], f"V-ACC-01 PIT: {sid} must have ttm_eps=None")
        self.assertAlmostEqual(float(pit["8358"]["ttm_eps"]), 10.0, places=3)

    # 2. V-ACC-01 (Part B): MOPS 20Q backfill triggered in ensure_valuation_inputs when eps_rows < 16 or source='pe_implied' (with 20Q-fresh negative control)
    def test_v_acc_01_ensure_valuation_inputs_triggers_mops_20q_backfill(self) -> None:
        from backend.services.refresh_pipeline import ensure_valuation_inputs

        def _make_fake_req(url_sink: list[str]):
            def _fake_req(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                url_sink.append(str(url))
                if "t163sb04" in url.lower():
                    return _FakeResponse(status_code=200, text_data="<html><body></body></html>")
                if "BWIBBU_ALL" in url or "peratio_analysis" in url or "t187ap" in url:
                    return _FakeResponse(status_code=200, json_data=[])
                return _FakeResponse(status_code=200, text_data="<html></html>")

            return _fake_req

        # Positive case: shallow (<16Q) + source='pe_implied' MUST trigger MOPS ajax_t163sb04 backfill
        small_db = self.tmp_dir / "short_eps.db"
        initialize_db_file(small_db)
        requested_urls: list[str] = []
        with open_db_session(small_db) as db:
            db.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('8358', '金居', '電子零組件業', '2015-01-01', 'tpex', '2026-07-15T18:00:00')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-07-15', '8358', 150, 152, 148, 150, 3000)"
                )
            )
            db.execute(
                text(
                    "INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at) "
                    "VALUES ('2026-03-31', '8358', 2.5, 'pe_implied', 2026, 1, '2026-07-15')"
                )
            )
            db.commit()

            with (
                patch_taipei_today(VALUATION_AS_OF),
                patch("requests.sessions.Session.request", _make_fake_req(requested_urls)),
                patch("time.sleep", lambda *_a, **_k: None),
            ):
                pos_res = ensure_valuation_inputs(db)

        t163_urls = [u for u in requested_urls if "t163sb04" in u.lower()]
        self.assertGreater(
            len(t163_urls),
            0,
            f"V-ACC-01: ensure_valuation_inputs must request MOPS ajax_t163sb04 when eps_rows < 16 or source='pe_implied'; urls={requested_urls[:10]}",
        )
        self.assertIsNotNone(
            pos_res.get("mops_backfill"),
            "V-ACC-01: ensure_valuation_inputs must return non-None mops_backfill report when backfill triggers",
        )

        # Negative control: 20 consecutive fresh mops quarters (2021Q2..2026Q1) MUST NOT trigger MOPS ajax_t163sb04
        fresh_db = self.tmp_dir / "fresh_20q.db"
        initialize_db_file(fresh_db)
        control_urls: list[str] = []
        q_ends = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
        with open_db_session(fresh_db) as db:
            db.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('8358', '金居', '電子零組件業', '2015-01-01', 'tpex', '2026-07-15T18:00:00')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-07-15', '8358', 150, 152, 148, 150, 3000)"
                )
            )
            yq_list: list[tuple[int, int]] = []
            cy, cq = 2021, 2
            for _ in range(20):
                yq_list.append((cy, cq))
                cq += 1
                if cq > 4:
                    cq = 1
                    cy += 1
            for y, q in yq_list:
                db.execute(
                    text(
                        "INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at) "
                        "VALUES (:d, '8358', 2.5, 'mops', :y, :q, '2026-07-15')"
                    ),
                    {"d": f"{y:04d}-{q_ends[q]}", "y": y, "q": q},
                )
            db.commit()

            with (
                patch_taipei_today(VALUATION_AS_OF),
                patch("requests.sessions.Session.request", _make_fake_req(control_urls)),
                patch("time.sleep", lambda *_a, **_k: None),
            ):
                control_res = ensure_valuation_inputs(db)

        ctrl_t163_urls = [u for u in control_urls if "t163sb04" in u.lower()]
        self.assertEqual(
            ctrl_t163_urls,
            [],
            f"V-ACC-01 negative control: 20Q-fresh mops DB must NOT trigger MOPS t163sb04 backfill; got {ctrl_t163_urls}",
        )
        self.assertIsNone(
            control_res.get("mops_backfill"),
            f"V-ACC-01 negative control: expected mops_backfill=None on 20Q-fresh DB, got {control_res.get('mops_backfill')}",
        )

    # 3. V-ACC-02: OpenAPI 6 industry templates, Q2/Q3/Q4 cumulative->single, refusal if prior missing, source precedence
    def test_v_acc_02_openapi_six_templates_cumulative_subtraction_and_precedence(self) -> None:
        from backend.services.eps_loader import load_latest_eps_openapi

        fresh = self.tmp_dir / "openapi_eps.db"
        initialize_db_file(fresh)
        with open_db_session(fresh) as db:
            # Seed verified Q1 mops EPS for 2330 (10.0) and 2881 (2.0), plus verified Q2 mops for 2454 (15.0).
            # Leave 2317 WITHOUT Q1 so Q2 write for 2317 MUST be refused!
            db.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at)
                    VALUES
                      ('2026-03-31', '2330', 10.0, 'mops', 2026, 1, '2026-05-15'),
                      ('2026-03-31', '2881', 2.0,  'mops', 2026, 1, '2026-05-15'),
                      ('2026-03-31', '2454', 12.0, 'mops', 2026, 1, '2026-05-15'),
                      ('2026-06-30', '2454', 15.0, 'mops', 2026, 2, '2026-08-14')
                    """
                )
            )
            db.commit()

            fetched_urls: list[str] = []

            def fake_openapi(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                fetched_urls.append(str(url))
                if url.endswith("t187ap06_L_ci"):
                    return _FakeResponse(
                        json_data=[
                            {"公司代號": "2330", "年度": "115", "季別": "2", "基本每股盈餘（元）": "22.5"},  # Q1=10 -> single Q2 = 12.5!
                            {"公司代號": "2317", "年度": "115", "季別": "2", "基本每股盈餘（元）": "6.0"},   # No Q1 -> MUST refuse!
                            {"公司代號": "2454", "年度": "115", "季別": "2", "基本每股盈餘（元）": "99.0"},  # Existing mops Q2 -> MUST NOT overwrite!
                        ]
                    )
                if url.endswith("t187ap06_L_fh"):
                    # Financial holding template (_fh) for 2881!
                    return _FakeResponse(
                        json_data=[
                            {"公司代號": "2881", "年度": "115", "季別": "2", "基本每股盈餘（元）": "4.6"},  # Q1=2.0 -> single Q2 = 2.6!
                        ]
                    )
                return _FakeResponse(json_data=[])

            with patch("requests.sessions.Session.request", fake_openapi):
                load_latest_eps_openapi(db)

            rows = {
                (r[0], r[1]): (float(r[2]), str(r[3]))
                for r in db.execute(
                    text("SELECT stock_id, date, eps_basic, source FROM quarterly_eps")
                ).fetchall()
            }

        # Verify all 6 TWSE + 6 TPEx industry templates were queried
        for suffix in ("_ci", "_basi", "_bd", "_fh", "_ins", "_mim"):
            self.assertTrue(
                any(u.endswith(f"t187ap06_L{suffix}") for u in fetched_urls),
                f"V-ACC-02: load_latest_eps_openapi missing TWSE template {suffix}; fetched={fetched_urls}",
            )
            self.assertTrue(
                any(u.endswith(f"t187ap06_O{suffix}") for u in fetched_urls),
                f"V-ACC-02: load_latest_eps_openapi missing TPEx template {suffix}; fetched={fetched_urls}",
            )

        # Q2 cumulative 22.5 - Q1 10.0 = single-quarter 12.5!
        self.assertIn(("2330", "2026-06-30"), rows)
        self.assertAlmostEqual(
            rows[("2330", "2026-06-30")][0],
            12.5,
            places=3,
            msg=f"V-ACC-02: Q2 cumulative YTD 22.5 minus Q1 10.0 must store single-quarter 12.5, got {rows[('2330', '2026-06-30')]}",
        )
        # Financial holding _fh template converted 4.6 - 2.0 = 2.6!
        self.assertIn(("2881", "2026-06-30"), rows, "V-ACC-02: 2881 from _fh financial template must be ingested")
        self.assertAlmostEqual(rows[("2881", "2026-06-30")][0], 2.6, places=3)
        # 2317 missing Q1 -> MUST refuse Q2 write!
        self.assertNotIn(("2317", "2026-06-30"), rows, "V-ACC-02: Q2 write must be refused when prior Q1 is missing")
        # 2454 existing verified mops Q2 (15.0) must NOT be overwritten by twse_openapi!
        self.assertEqual(rows[("2454", "2026-06-30")], (15.0, "mops"))

    # 4. V-ACC-02 (Part B): pe_implied never writes 4Q TTM as single-quarter; FinMind single-quarter selection; Sinotrade DJ header validation
    def test_v_acc_02_no_pe_implied_4x_finmind_and_sinotrade_header_guard(self) -> None:
        from backend.services.eps_loader import load_real_eps_finmind
        from backend.services.financial_loader import load_financial_two_years
        from backend.services.sinotrade_market_loader import load_real_eps_sinotrade

        fresh = self.tmp_dir / "loaders_guard.db"
        initialize_db_file(fresh)
        with open_db_session(fresh) as db:
            db.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('2330', '台積電', '半導體業', '2010-01-01', 'twse', '2026-07-15'), "
                    "('8358', '金居', '電子零組件業', '2015-01-01', 'tpex', '2026-07-15')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-03-31', '2330', 1000, 1000, 1000, 1000, 5000)"
                )
            )
            db.commit()

            # A) load_financial_two_years must NOT insert 4Q TTM close/pe (1000/20 = 50.0) into single-quarter quarterly_eps!
            def fake_per(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                if "BWIBBU_d" in url:
                    return _FakeResponse(json_data={"stat": "OK", "data": [["2330", "台積電", "1.5", "115", "20.0", "5.0", "115/1"]]})
                if "tpex" in url.lower():
                    return _FakeResponse(json_data={"aaData": [["8358", "金居", "15.0", "4.0", "115", "4.0", "3.0"]]})
                return _FakeResponse(json_data=[])

            with (
                patch("requests.sessions.Session.request", fake_per),
                patch.dict(sys.modules, {"playwright.sync_api": None}),
                patch("time.sleep", lambda *_a, **_k: None),
            ):
                load_financial_two_years(db, years=1)

            pe_implied_rows = db.execute(
                text("SELECT stock_id, eps_basic FROM quarterly_eps WHERE source='pe_implied'")
            ).fetchall()
            self.assertEqual(
                pe_implied_rows,
                [],
                f"V-ACC-02: load_financial_two_years must NEVER insert 4Q TTM close/pe as single-quarter quarterly_eps; got {pe_implied_rows}",
            )

            # B) Sinotrade DJ header validation: reject shifted/non-EPS table (0 rows written)
            bad_dj_html = (
                "<html><body><table>"
                "<tr><td>季別</td><td>營收(百萬)</td><td>股本(億)</td></tr>"
                "<tr><td class='t3n0'>115.1Q</td><td class='t3n1'>9999</td><td class='t3n1'>888.8</td></tr>"
                "</table></body></html>"
            ).encode("big5", errors="ignore")

            def fake_dj(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                return _FakeResponse(status_code=200, raw_bytes=bad_dj_html)

            with patch("requests.sessions.Session.request", fake_dj):
                load_real_eps_sinotrade(db, ["2330"], max_workers=1)

            sino_rows = db.execute(
                text("SELECT stock_id, eps_basic FROM quarterly_eps WHERE source='sinotrade'")
            ).fetchall()
            self.assertEqual(
                sino_rows,
                [],
                f"V-ACC-02: Sinotrade DJ loader must reject non-EPS table headers instead of reading tds[-1]; got {sino_rows}",
            )

            # C) FinMind single-quarter EPS selection (must NOT blindly take .max() across duplicate rows!)
            class _FakeLoader:
                def login_by_token(self, api_token: str) -> None:
                    return None

                def taiwan_stock_financial_statement(self, stock_id: str, start_date: str, end_date: str) -> pd.DataFrame:
                    if stock_id != "2330":
                        return pd.DataFrame()
                    return pd.DataFrame(
                        [
                            {"date": "2026-03-31", "stock_id": "2330", "type": "EPS", "origin_name": "基本每股盈餘", "value": 12.0},
                            {"date": "2026-03-31", "stock_id": "2330", "type": "OtherEPS", "origin_name": "基本每股盈餘（稀釋前累計）", "value": 48.0},
                        ]
                    )

            fake_fm_pkg = types.ModuleType("FinMind")
            fake_fm_data = types.ModuleType("FinMind.data")
            fake_fm_data.DataLoader = _FakeLoader  # type: ignore[attr-defined]
            fake_settings = types.SimpleNamespace(finmind_token="dummy-test-token")
            with (
                patch.dict(sys.modules, {"FinMind": fake_fm_pkg, "FinMind.data": fake_fm_data}),
                patch("backend.services.eps_loader.get_settings", return_value=fake_settings),
            ):
                load_real_eps_finmind(db, years=1, sleep_sec=0.0)

            fm_eps = db.execute(
                text("SELECT eps_basic FROM quarterly_eps WHERE stock_id='2330' AND date='2026-03-31' AND source='finmind'")
            ).scalar()
            self.assertIsNotNone(fm_eps)
            self.assertAlmostEqual(
                float(fm_eps),
                12.0,
                places=3,
                msg=f"V-ACC-02: FinMind EPS picker must prefer exact single-quarter EPS (12.0), not .max() ({fm_eps})",
            )

    # 5. V-ACC-03: Symmetric downside EPS on cyclical peak (7101), seasonality-adjusted YTD (7104), 3.0x rev cap (7105), non-degenerate TTM bounds (8358)
    def test_v_acc_03_symmetric_downside_seasonality_cap_and_non_degenerate_range(self) -> None:
        from backend.services.valuation_engine import estimate_eps

        with open_db_session(self.db_path) as db:
            est_7101 = estimate_eps(db, "7101", as_of=VALUATION_AS_OF)
            est_7104 = estimate_eps(db, "7104", as_of=VALUATION_AS_OF)
            est_7105 = estimate_eps(db, "7105", as_of=VALUATION_AS_OF)
            est_8358 = estimate_eps(db, "8358", as_of=VALUATION_AS_OF)

        assert_all_finite(self, {"7101": est_7101, "7104": est_7104, "7105": est_7105, "8358": est_8358})

        # 7101: TTM = 12.50, Q4=-66.7% YoY, Q1=-75% YoY, 3M rev YoY = -40% -> MUST downgrade below 12.50!
        self.assertAlmostEqual(float(est_7101["ttm"]), 12.50, places=2)
        self.assertLess(
            float(est_7101["forecast_eps"]),
            12.50,
            f"V-ACC-03: Cyclical peak deteriorating 7101 must downgrade forecast_eps below TTM 12.50 (got {est_7101['forecast_eps']}, method={est_7101['forecast_method']})",
        )
        self.assertGreater(float(est_7101["forecast_eps"]), 0.0)
        self.assertNotEqual(est_7101["forecast_method"], "ttm")

        # 7104: Q1-heavy seasonal stock (Q1 = 50% of annual 10.0 across 3 prior years) -> ytd_annualized near 10.0, NOT naive 20.0!
        self.assertIsNotNone(est_7104["ytd_annualized"])
        self.assertLess(
            float(est_7104["ytd_annualized"]),
            15.0,
            f"V-ACC-03: Seasonality-adjusted ytd_annualized on 7104 must be ~10.0 (< 15.0), not naive 20.0 (got {est_7104['ytd_annualized']})",
        )

        # 7105: +1000% revenue spike on TTM=2.0 -> revenue_adjusted capped <= 3.0 * ttm == 6.0!
        self.assertIsNotNone(est_7105["revenue_adjusted"])
        self.assertLessEqual(
            float(est_7105["revenue_adjusted"]),
            6.01,
            f"V-ACC-03: revenue_adjusted upper factor must be capped <= 3.0x TTM (<= 6.0), got {est_7105['revenue_adjusted']}",
        )

        # 8358: TTM baseline must emit meaningful non-degenerate [low < base < high] range!
        self.assertEqual(est_8358["forecast_method"], "ttm")
        self.assertLess(
            float(est_8358["forecast_low_eps"]),
            float(est_8358["forecast_eps"]),
            f"V-ACC-03: TTM baseline 8358 must have forecast_low_eps < forecast_eps (got {est_8358['forecast_low_eps']} vs {est_8358['forecast_eps']})",
        )
        self.assertGreater(
            float(est_8358["forecast_high_eps"]),
            float(est_8358["forecast_eps"]),
            f"V-ACC-03: TTM baseline 8358 must have forecast_high_eps > forecast_eps (got {est_8358['forecast_high_eps']} vs {est_8358['forecast_eps']})",
        )

    # 6. V-ACC-04: Industry code normalization ("24" + "半導體業"), leave-one-out peer pool, current_ps & NULL current_pe on P/S
    def test_v_acc_04_industry_normalization_leave_one_out_and_ps_cleanliness(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            val_7201 = get_valuation(db, "7201", as_of=VALUATION_AS_OF)
            val_3363 = get_valuation(db, "3363", as_of=VALUATION_AS_OF)
            rows_semi = list_valuations(db, q="半導體業", limit=200)
            rows_3363 = list_valuations(db, stock_ids="3363", limit=10)

        # 7201 (raw industry="24"): merged with 33 raw-"24" + 32 Chinese-"半導體業" peers (+ 2330 + 7407? check >= 65 and subject excluded!)
        snap_7201 = val_7201["snapshot"]
        self.assertEqual(snap_7201["status"], "ok_peer_pe")
        self.assertEqual(snap_7201["band_source"], "industry")
        self.assertEqual(val_7201["industry"], "半導體業", f"V-ACC-04: expected normalized 半導體業, got {val_7201['industry']!r}")
        self.assertGreaterEqual(
            int(snap_7201["peer_count"]),
            65,
            f"V-ACC-04: 7201 must merge all '24' and '半導體業' peers (>= 65), got {snap_7201['peer_count']}",
        )
        self.assertIn("半導體業", str(snap_7201.get("status_reason") or ""))
        self.assertNotIn("改用24", str(snap_7201.get("status_reason") or ""))
        # list_valuations(q="半導體業") must find raw-"24" stock 7201!
        self.assertIn("7201", {r["stock_id"] for r in rows_semi}, "V-ACC-04: list_valuations(q='半導體業') must match normalized '24' stocks")

        # 3363 (negative EPS P/S): pe_q1..pe_q5 == None, current_pe == None in BOTH get_valuation & list_valuations, current_ps == 5.0!
        self.assertEqual(val_3363["snapshot"]["status"], "ok_peer_ps")
        self.assertEqual(val_3363["snapshot"]["band_metric"], "ps")
        self.assertEqual(val_3363["snapshot"]["peer_count"], 9, "V-ACC-04: 3363 leave-one-out peer_count must be 9 (excluding self)")
        for qk in ("pe_q1", "pe_q2", "pe_q3", "pe_q4", "pe_q5"):
            self.assertIsNone(val_3363["snapshot"][qk], f"P/S row must have {qk} == None")
        self.assertIsNone(
            val_3363["snapshot"].get("current_pe"),
            "V-ACC-04: get_valuation snapshot.current_pe must be None for band_metric='ps'",
        )
        self.assertAlmostEqual(float(val_3363["snapshot"].get("current_ps") or 0.0), 5.0, places=2)
        self.assertEqual(len(rows_3363), 1)
        self.assertIsNone(
            rows_3363[0].get("current_pe"),
            "V-ACC-04: list_valuations current_pe must be None for band_metric='ps'",
        )
        self.assertAlmostEqual(float(rows_3363[0].get("current_ps") or 0.0), 5.0, places=2)

    # 7. V-ACC-05: daily_market_valuation schema, fail-soft BWIBBU_ALL + TPEx sync, additive P/B reference preserving 7 status & 6 TIERS
    def test_v_acc_05_daily_market_valuation_schema_sync_and_pb_reference(self) -> None:
        from backend.services.refresh_pipeline import ensure_valuation_inputs
        from backend.services.valuation_engine import (
            TIERS,
            build_monthly_pe,
            get_valuation,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            ok, cols = has_table_columns(db, "daily_market_valuation", DAILY_MARKET_VALUATION_COLS)
            self.assertTrue(
                ok,
                f"V-ACC-05: daily_market_valuation missing required columns: {sorted(DAILY_MARKET_VALUATION_COLS - cols)} (actual={sorted(cols)})",
            )

            # Verify TWSE BWIBBU_ALL + TPEx tpex_mainboard_peratio_analysis sync wired into ensure_valuation_inputs
            seen_urls: list[str] = []

            def fake_sync(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                seen_urls.append(str(url))
                if "BWIBBU_ALL" in url:
                    return _FakeResponse(
                        json_data=[
                            {"Code": "2881", "Name": "富邦金", "PEratio": "11.40", "DividendYield": "5.10", "PBratio": "1.25", "DividendYear": "114", "FiscalYearQuarter": "115Q1"},
                        ]
                    )
                if "tpex_mainboard_peratio_analysis" in url:
                    return _FakeResponse(
                        json_data=[
                            {"SecuritiesCompanyCode": "8358", "CompanyName": "金居", "PriceEarningRatio": "15.00", "DividendPerShare": "6.30", "YieldRatio": "4.20", "PriceBookRatio": "3.10"},
                        ]
                    )
                return _FakeResponse(json_data=[])

            with (
                patch_taipei_today(VALUATION_AS_OF),
                patch("requests.sessions.Session.request", fake_sync),
                patch("time.sleep", lambda *_a, **_k: None),
            ):
                ensure_valuation_inputs(db)

            self.assertTrue(
                any("BWIBBU_ALL" in u for u in seen_urls),
                f"V-ACC-05: ensure_valuation_inputs must call TWSE BWIBBU_ALL; seen={seen_urls}",
            )
            self.assertTrue(
                any("tpex_mainboard_peratio_analysis" in u for u in seen_urls),
                f"V-ACC-05: ensure_valuation_inputs must call TPEx tpex_mainboard_peratio_analysis; seen={seen_urls}",
            )

            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            val_2881 = get_valuation(db, "2881", as_of=VALUATION_AS_OF)
            row_2881 = list_valuations(db, stock_ids="2881", limit=5)[0]

        allowed_statuses = {"ok_own_pe", "ok_peer_pe", "ok_peer_ps", "no_eps", "no_shares", "insufficient_peers", "no_price"}
        self.assertIn(row_2881["status"], allowed_statuses)
        self.assertEqual(TIERS, ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"])
        self.assertIsNotNone(row_2881.get("pb_ratio"), "V-ACC-05: 2881 pb_ratio must be populated")
        self.assertIsNotNone(row_2881.get("dividend_yield"), "V-ACC-05: 2881 dividend_yield must be populated")
        self.assertIsNotNone(row_2881.get("official_pe"), "V-ACC-05: 2881 official_pe must be populated")
        self.assertAlmostEqual(float(row_2881["pb_ratio"]), 1.25, places=2)
        self.assertAlmostEqual(float(row_2881["dividend_yield"]), 5.10, places=2)
        self.assertAlmostEqual(float(row_2881["official_pe"]), 11.40, places=2)
        self.assertIsNotNone(row_2881["market_cap_billion"])
        self.assertIsInstance(
            val_2881["snapshot"].get("pb_reference") or val_2881.get("pb_reference"),
            dict,
            "V-ACC-05: Financial stock 2881 must expose additive pb_reference dict without mutating status enum",
        )

    # 8. V-ACC-06: Taipei timezone alignment, snapshot/detail as_of parity, pe_hist/rev_hist filters, delisted purge, revenue YoY recalc, detail-index statutory lag + source
    def test_v_acc_06_as_of_alignment_filters_delisted_purge_and_revenue_yoy(self) -> None:
        from backend.services.financial_loader import load_latest_monthly_revenue
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
            valuation_detail_index,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            # Inject an outlier monthly_pe row (pe=350) AND a future monthly_pe row (2026-09) on 8358
            db.execute(
                text(
                    "INSERT OR REPLACE INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe, updated_at) "
                    "VALUES ('2023-01', '8358', 3500.0, 10.0, 350.0, '2026-07-15'), "
                    "('2026-09', '8358', 200.0, 10.0, 20.0, '2026-09-30')"
                )
            )
            db.commit()

            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            # 1) Delisted 9998 (pre-seeded in valuation_snapshot only) MUST be purged!
            rem_9998 = db.execute(text("SELECT COUNT(*) FROM valuation_snapshot WHERE stock_id='9998'")).scalar()
            self.assertEqual(rem_9998, 0, "V-ACC-06: rebuild_valuation_snapshot must purge delisted stock 9998")

            # 2) Default get_valuation(db, '8358') without as_of must align with snap.as_of (2026-07-15), NOT wall-clock date.today()!
            v_default = get_valuation(db, "8358")
            self.assertEqual(
                v_default["as_of"],
                VALUATION_AS_OF.isoformat(),
                f"V-ACC-06: get_valuation default as_of must align with snapshot.as_of={VALUATION_AS_OF.isoformat()}, got {v_default['as_of']}",
            )
            # 3) pe_history must be non-empty and enforce pe < 200 and ym <= as_of_ym ('2026-07')
            self.assertGreater(
                len(v_default["pe_history"]),
                0,
                "V-ACC-06: 8358 pe_history must not be empty",
            )
            for pt in v_default["pe_history"]:
                self.assertLess(float(pt["pe"]), 200.0, f"V-ACC-06: pe_history must filter pe < 200, saw {pt}")
                self.assertLessEqual(str(pt["ym"]), "2026-07", f"V-ACC-06: pe_history must filter ym <= as_of, saw {pt}")

            # 4) rev_history on 7302 must enforce date <= as_of (exclude unfiled 2026-07 rev!) and compute revenue_avg_yoy == 20.0 (yoy_pct IS NOT NULL before LIMIT 3)
            v_7302 = get_valuation(db, "7302", as_of=VALUATION_AS_OF)
            self.assertAlmostEqual(
                float(v_7302["estimates"]["revenue_avg_yoy"]),
                20.0,
                places=2,
                msg=f"V-ACC-06: 7302 revenue_avg_yoy must ignore NULL newest YoY and unfiled 2026-07 (expected 20.0, got {v_7302['estimates']['revenue_avg_yoy']})",
            )

            # 5) valuation_detail_index must include `source` on recent_quarters
            d_idx = valuation_detail_index(db, quarters=8)
            row_8358_idx = next(x for x in d_idx["items"] if x["stock_id"] == "8358")
            self.assertIn(
                "source",
                row_8358_idx["recent_quarters"][0],
                "V-ACC-06: valuation_detail_index recent_quarters entries must include 'source'",
            )

            # 6) load_latest_monthly_revenue must recalculate YoY from prior year when OpenAPI YoY is blank!
            db.execute(
                text(
                    "INSERT OR REPLACE INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) "
                    "VALUES ('2025-07-01', '8358', 100000.0, 2025, 7, 5.0, '2025-08-10')"
                )
            )
            db.commit()

            def fake_rev(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                if "t187ap05_L" in url:
                    return _FakeResponse(
                        json_data=[
                            {"公司代號": "8358", "資料年月": "11507", "營業收入-當月營收": "125000", "營業收入-去年同月增減(%)": ""},
                        ]
                    )
                return _FakeResponse(json_data=[])

            with patch("requests.sessions.Session.request", fake_rev):
                load_latest_monthly_revenue(db)

            calc_yoy = db.execute(
                text("SELECT yoy_pct FROM monthly_revenue WHERE stock_id='8358' AND date='2026-07-01'")
            ).scalar()
            self.assertIsNotNone(calc_yoy, "V-ACC-06: load_latest_monthly_revenue must backfill blank YoY from prior year")
            self.assertAlmostEqual(float(calc_yoy), 25.0, places=2)

    # 9. V-ACC-07 (Part A): Consistent pe_percentile + peer_pe_percentile, Q1-Q3 current-year consensus, JSON prune on sync
    def test_v_acc_07_pe_percentile_consensus_horizon_and_curated_prune(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )
        from backend.services.valuation_inputs import (
            approved_consensus,
            sync_curated_valuation_inputs,
        )

        with open_db_session(self.db_path) as db:
            # 1) Q1-Q3 current-year consensus on 7401 (as_of=2026-07-15, target_year=2026)
            # Check BEFORE rebuild_valuation_snapshot runs sync_curated_valuation_inputs (which prunes non-JSON approved rows).
            cons_7401 = approved_consensus(db, "7401", as_of=VALUATION_AS_OF)
            self.assertIsNotNone(
                cons_7401,
                "V-ACC-07: approved_consensus must support current-year (2026) consensus during Q1-Q3 (2026-07-15)",
            )
            self.assertTrue(cons_7401["is_recommended"])
            self.assertAlmostEqual(float(cons_7401["median_eps"]), 18.0, places=2)
            self.assertEqual(cons_7401["target_year"], 2026)

            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            # 2) Peer-PE stock 7201 (<20 own months): pe_percentile MUST be None, peer_pe_percentile in [0, 100]!
            v_7201 = get_valuation(db, "7201", as_of=VALUATION_AS_OF)
            self.assertIsNone(
                v_7201["snapshot"]["pe_percentile"],
                "V-ACC-07: peer_pe stock (<20 own months) must have pe_percentile=None",
            )
            peer_pct = v_7201["snapshot"].get("peer_pe_percentile")
            self.assertIsNotNone(peer_pct, "V-ACC-07: peer_pe stock must expose peer_pe_percentile")
            self.assertTrue(0.0 <= float(peer_pct) <= 100.0)

            # 3) sync_curated_valuation_inputs must prune stale approved rows removed from JSON while preserving pending RSS rows!
            db.execute(
                text(
                    "INSERT OR REPLACE INTO forward_eps_estimate("
                    "estimate_id, stock_id, target_year, eps, institution, source_url, source_title, "
                    "published_at, discovered_at, review_status, reviewed_at, notes, updated_at"
                    ") VALUES ("
                    "'stale-removed-json-row', '2330', 2027, 99.0, '已移除機構', 'https://example.test/old', '舊預估', "
                    "'2026-05-01', '2026-05-01', 'approved', '2026-05-01', '', '2026-05-01'"
                    ")"
                )
            )
            db.commit()
            sync_curated_valuation_inputs(db)

            stale_status = db.execute(
                text("SELECT review_status FROM forward_eps_estimate WHERE estimate_id='stale-removed-json-row'")
            ).scalar()
            pending_cnt = int(
                db.execute(
                    text("SELECT COUNT(*) FROM forward_eps_estimate WHERE stock_id='7404' AND review_status='pending'")
                ).scalar()
                or 0
            )
            self.assertNotEqual(
                stale_status,
                "approved",
                "V-ACC-07: sync_curated_valuation_inputs must prune/revoke approved rows removed from valuation_estimates.json",
            )
            self.assertEqual(pending_cnt, 3, "V-ACC-07: pending RSS rows must be preserved on curated sync")

    # 10. V-ACC-07 (Part B): >35% split quarantine, 91xx TDR exclusion, CB dilution flag, data_quality.audit_valuation_data & data_status metrics
    def test_v_acc_07_split_quarantine_tdr_cb_dilution_audit_and_status(self) -> None:
        import backend.services.data_quality as dq_mod
        from backend.services.data_status import database_status
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )
        from backend.services.valuation_inputs import sync_capital_snapshots

        audit_fn = require_contract_attr(self, dq_mod, "audit_valuation_data")

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            # 1) Split quarantine on 7405 (25 clean post-split months ~10x, pre-split was 20x!)
            v_7405 = get_valuation(db, "7405", as_of=VALUATION_AS_OF)
            self.assertLess(
                float(v_7405["snapshot"]["pe_q3"] or 99.0),
                15.0,
                f"V-ACC-07: 7405 pre-split 20x months must be quarantined; got pe_q3={v_7405['snapshot']['pe_q3']}",
            )
            # 7407 (only 14 post-split months < 20) -> peer fallback + split_discontinuity_quarantined flag!
            v_7407 = get_valuation(db, "7407", as_of=VALUATION_AS_OF)
            self.assertEqual(v_7407["snapshot"]["status"], "ok_peer_pe")
            self.assertIn(
                "split_discontinuity_quarantined",
                v_7407["snapshot"].get("quality_flags") or [],
                f"V-ACC-07: 7407 must include 'split_discontinuity_quarantined' in quality_flags, got {v_7407['snapshot'].get('quality_flags')}",
            )

            # 2) CB dilution flag on 7406
            v_7406 = get_valuation(db, "7406", as_of=VALUATION_AS_OF)
            self.assertIn(
                "convertible_dilution_possible",
                v_7406["snapshot"].get("quality_flags") or [],
                f"V-ACC-07: 7406 with active CB must flag 'convertible_dilution_possible', got {v_7406['snapshot'].get('quality_flags')}",
            )

            # 3) 91xx TDR exclusion in sync_capital_snapshots
            def fake_cap(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeResponse:
                if "t187ap03_L" in url:
                    return _FakeResponse(
                        json_data=[
                            {"公司代號": "9103", "已發行普通股數或TDR原股發行股數": "500000000", "實收資本額": "5000000000"},
                            {"公司代號": "2330", "已發行普通股數或TDR原股發行股數": "25932733242", "實收資本額": "259327332420"},
                        ]
                    )
                return _FakeResponse(json_data=[])

            with patch("requests.sessions.Session.request", fake_cap):
                sync_capital_snapshots(db)
            tdr_cnt = int(
                db.execute(text("SELECT COUNT(*) FROM stock_capital_snapshot WHERE stock_id='9103'")).scalar() or 0
            )
            self.assertEqual(tdr_cnt, 0, "V-ACC-07: 91xx TDR stock 9103 must be excluded from stock_capital_snapshot")

            # 4) data_quality.audit_valuation_data(db) runs cleanly and returns structured dict
            audit_res = audit_fn(db)
            self.assertIsInstance(audit_res, dict)
            assert_all_finite(self, audit_res)

            # 5) data_status.database_status(db) exposes valuation/EPS/rev/PE metrics
            status_res = database_status(db)
            assert_all_finite(self, status_res)
            status_keys = collect_database_status_keys(status_res)
            has_eps = any(
                k == "eps" or "quarterly_eps" in k or k.startswith("eps_") or k.endswith("_eps")
                for k in status_keys
            )
            has_rev = any(
                k == "revenue" or "monthly_revenue" in k or k.startswith("revenue_") or k.endswith("_revenue")
                for k in status_keys
            )
            has_pe = any(
                "monthly_pe" in k or k in {"pe", "pe_history", "valuation_pe", "pe_coverage"}
                for k in status_keys
            )
            self.assertTrue(
                has_eps and has_rev and has_pe,
                f"V-ACC-07: database_status(db) must expose EPS/revenue/monthly_pe coverage metrics "
                f"(has_eps={has_eps}, has_rev={has_rev}, has_pe={has_pe}, keys={sorted(status_keys)})",
            )

    # 11. V-ACC-08: All 14 derived/additive fields present & strictly finite on /api/valuation, /api/valuation/{sid}, /api/stocks/{sid}/analysis
    def test_v_acc_08_all_derived_fields_present_and_finite_across_endpoints(self) -> None:
        import backend.main as main_mod
        from backend.services.valuation_engine import build_monthly_pe, rebuild_valuation_snapshot

        required_fields = (
            "fair_price",
            "upside_to_fair_pct",
            "current_ps",
            "pb_ratio",
            "dividend_yield",
            "official_pe",
            "market_cap_billion",
            "revenue_avg_yoy",
            "latest_eps_quarter",
            "eps_quarters_count",
            "eps_source",
            "has_consensus",
            "has_catalyst",
            "quality_flags",
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            def _override_db():
                yield db

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                st_list, p_list = asgi_request_json(main_mod.app, "GET", "/api/valuation", query_string="stock_ids=2330,8358,3363")
                st_det, p_det = asgi_request_json(main_mod.app, "GET", "/api/valuation/2330")
                st_ana, p_ana = asgi_request_json(main_mod.app, "GET", "/api/stocks/8358/analysis")
            finally:
                main_mod.app.dependency_overrides.clear()

        self.assertEqual(st_list, 200)
        self.assertEqual(st_det, 200)
        self.assertEqual(st_ana, 200)
        assert_all_finite(self, p_list)
        assert_all_finite(self, p_det)
        assert_all_finite(self, p_ana)

        list_by_id = {x["stock_id"]: x for x in p_list["items"]}
        for sid in ("2330", "8358", "3363"):
            item = list_by_id[sid]
            for field in required_fields:
                self.assertIn(field, item, f"V-ACC-08: /api/valuation item {sid} missing required field '{field}'")

        # Check exact mathematical values for 2330
        i2330 = list_by_id["2330"]
        self.assertTrue(i2330["has_consensus"])
        self.assertFalse(i2330["has_catalyst"])
        self.assertEqual(i2330["latest_eps_quarter"], "2026Q1")
        self.assertEqual(i2330["eps_quarters_count"], 24)
        self.assertAlmostEqual(float(i2330["fair_price"]), round((i2330["price_b2"] + i2330["price_b3"]) / 2.0, 2), delta=0.05)
        expected_upside = round((float(i2330["fair_price"]) / float(i2330["current_close"]) - 1.0) * 100.0, 2)
        self.assertAlmostEqual(float(i2330["upside_to_fair_pct"]), expected_upside, delta=0.1)
        self.assertIn("forward_consensus_vs_ttm_multiple", i2330["quality_flags"])

        # Same fields on /api/valuation/2330 and /api/stocks/8358/analysis#.valuation
        for field in required_fields:
            self.assertIn(field, p_det["snapshot"], f"V-ACC-08: /api/valuation/2330 snapshot missing '{field}'")
            self.assertIn(field, p_ana["valuation"]["snapshot"], f"V-ACC-08: /analysis#.valuation.snapshot missing '{field}'")

    # 12. V-ACC-06 (Part B): taipei_today() alignment on UTC/Taipei midnight crossover (00:30+08:00 == May 15 Taipei vs May 14 UTC)
    def test_v_acc_06_taipei_today_used_instead_of_utc_date_today(self) -> None:
        import backend.services.valuation_engine as ve_mod

        # 2026Q1 statutory availability is 2026-05-15!
        with patch_taipei_today(date(2026, 5, 15)):
            with open_db_session(self.db_path) as db:
                est = ve_mod.estimate_eps(db, "8358")
        self.assertEqual(
            est["as_of"],
            "2026-05-15",
            f"V-ACC-06: estimate_eps default as_of must use taipei_today() (2026-05-15), got {est['as_of']}",
        )


if __name__ == "__main__":
    unittest.main()
