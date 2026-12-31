"""Tier 5 White-Box Adversarial Tests — Valuation Backend, Ingestion & Split-Boundary Hardening.

Covers empirically discovered bugs & boundary gaps:
- BUG-VAL-03: `list_valuations(sort="tier", direction="desc")` places `'未知'` LAST and matches `tier_rank=None` across `list_valuations`, `get_valuation`, and `evaluate_valuation_pit`.
- BUG-VAL-04: Zero rounding drift / tier flip between `valuation_snapshot` and `get_valuation().scenario_valuations[0]` (`forecast_eps = 10/3, close = 518.0`).
- BUG-VAL-05: `_parse_mops_eps_html` prefers `基本每股盈餘` over `稀釋`/`稅前`/`停業` and excludes `91xx` TDRs; `load_latest_eps_openapi` updates unprotected `twse_openapi` prior quarters on same-batch Q1+Q2 restatement while keeping protected `mops`/`finmind`/`sinotrade` immutable.
- BUG-VAL-07: All 5 defensive guards (`convertible_dilution_map` ISO date GLOB, `valuation_review_queue` minimal-DB table guard, `sync_curated_valuation_inputs` `stock_id` conflict update, `approved_consensus*` `TRIM(institution)` ordering, `_recalc_monthly_revenue_yoy` raw timestamped date binding).
- BUG-VAL-09: `_parse_mops_eps_html` strictly rejects Taiwan preferred shares (`2881A`, `2002A`), summary rows (`2025年合計`), non-integer decimals (`233.5`), and TDRs (`9103`), preventing common-stock EPS overwrites.
- BUG-VAL-10: `approved_consensus` & `approved_consensus_map` deduplicate institutions in Python across non-ASCII-space whitespace (`\t`, `\u3000`, `\n`) emitting stripped institution names and guarding missing `forward_eps_estimate` tables; `latest_capital` ignores dirty `'N/A'` dates when `as_of=None`.
- Split-quarantine boundaries: exact `-35.0%`/`+35.0%` vs `-35.01%`, multi-split `MAX(date)`, suspension-gap split, and PIT-before-future-split recovery.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    _iter_quarters_back,
    _quarter_end_iso,
    build_valuation_universe_db,
    initialize_db_file,
    open_db_session,
    open_readonly_session,
    patch_taipei_today,
)
from tests_e2e.helpers.contracts import asgi_request_json, assert_all_finite


class TestT5ValuationBackendAdversarial(unittest.TestCase):
    """White-box adversarial backend regressions for the Valuation domain stack."""

    def test_bug_val_03_tier_desc_places_unknown_last_and_tier_rank_parity(self) -> None:
        import backend.main as main_mod
        from backend.services.valuation_engine import (
            evaluate_valuation_pit,
            get_valuation,
            list_valuations,
        )

        with tempfile.TemporaryDirectory(prefix="t5_val_bug03_") as tmp:
            db_path = Path(tmp) / "val_bug03.db"
            meta = build_valuation_universe_db(db_path)
            as_of_d = date.fromisoformat(meta["as_of"])

            with open_db_session(db_path) as db:
                # Ensure we have explicit '特價', '瘋狂', and '未知' rows in snapshot for deterministic sort verification
                db.execute(
                    text(
                        """
                        INSERT OR REPLACE INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('9901', '未知測試股', '半導體業', 'twse'),
                               ('9902', '瘋狂測試股', '半導體業', 'twse'),
                               ('9903', '特價測試股', '半導體業', 'twse')
                        """
                    )
                )
                db.execute(
                    text(
                        """
                        INSERT OR REPLACE INTO valuation_snapshot(
                          stock_id, as_of, current_close, annual_eps_est, forecast_eps,
                          band_metric, status, tier, months_covered, updated_at
                        ) VALUES
                          ('9901', :d, 50.0, NULL, NULL, '', 'no_eps', '未知', 0, '2026-06-30T18:00:00'),
                          ('9902', :d, 500.0, 10.0, 10.0, 'pe', 'ok_own_pe', '瘋狂', 36, '2026-06-30T18:00:00'),
                          ('9903', :d, 80.0, 10.0, 10.0, 'pe', 'ok_own_pe', '特價', 36, '2026-06-30T18:00:00')
                        """
                    ),
                    {"d": as_of_d.isoformat()},
                )
                db.commit()

                desc_rows = list_valuations(db, sort="tier", direction="desc", limit=500)
                asc_rows = list_valuations(db, sort="tier", direction="asc", limit=500)
                self.assertTrue(desc_rows)
                self.assertTrue(asc_rows)

                # In desc order: '瘋狂' (rank 5) MUST come FIRST, '未知' (rank None) MUST come LAST
                self.assertEqual(desc_rows[0]["tier"], "瘋狂")
                self.assertEqual(desc_rows[0]["tier_rank"], 5)
                unknown_desc = [r for r in desc_rows if r["tier"] == "未知"]
                known_desc = [r for r in desc_rows if r["tier"] != "未知"]
                self.assertTrue(unknown_desc)
                self.assertEqual(desc_rows[-len(unknown_desc) :], unknown_desc)
                for row in unknown_desc:
                    self.assertIsNone(row["tier_rank"])
                # Known rows in desc are monotonically non-increasing
                known_ranks_desc = [r["tier_rank"] for r in known_desc]
                self.assertEqual(known_ranks_desc, sorted(known_ranks_desc, reverse=True))

                # In asc order: '特價' (rank 0) FIRST, '未知' LAST
                self.assertEqual(asc_rows[0]["tier"], "特價")
                self.assertEqual(asc_rows[0]["tier_rank"], 0)
                unknown_asc = [r for r in asc_rows if r["tier"] == "未知"]
                self.assertEqual(asc_rows[-len(unknown_asc) :], unknown_asc)

                # Cross-endpoint parity: list_valuations == get_valuation == evaluate_valuation_pit
                list_9901 = next(r for r in desc_rows if r["stock_id"] == "9901")
                detail_9901 = get_valuation(db, "9901")
                self.assertIsNone(list_9901["tier_rank"])
                self.assertIsNone(detail_9901["snapshot"]["tier_rank"])

                # Also verify via FastAPI ASGI endpoint GET /api/valuation?sort=tier&direction=desc
                def _override_db():
                    yield db

                main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
                try:
                    st, body = asgi_request_json(
                        main_mod.app,
                        "GET",
                        "/api/valuation",
                        query_string="sort=tier&direction=desc&limit=500",
                    )
                    self.assertEqual(st, 200)
                    assert_all_finite(self, body, path="/api/valuation?sort=tier&direction=desc")
                    items = body["items"]
                    self.assertEqual(items[0]["tier"], "瘋狂")
                    self.assertEqual(items[-1]["tier"], "未知")
                    self.assertIsNone(items[-1]["tier_rank"])
                finally:
                    main_mod.app.dependency_overrides.clear()

            # Read-only PIT parity on unknown stock ('no_eps')
            with open_readonly_session(db_path) as ro_db:
                pit_map = evaluate_valuation_pit(ro_db, as_of=as_of_d, stock_ids=["9901"])
                self.assertIn("9901", pit_map)
                self.assertEqual(pit_map["9901"]["tier"], "未知")
                self.assertIsNone(pit_map["9901"]["tier_rank"])

    def test_bug_val_04_zero_rounding_drift_between_snapshot_and_base_scenario(self) -> None:
        from backend.services.stock_analysis import stock_analysis_payload
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        with tempfile.TemporaryDirectory(prefix="t5_val_bug04_") as tmp:
            db_path = Path(tmp) / "val_bug04.db"
            initialize_db_file(db_path)
            as_of_d = date(2026, 11, 20)
            now_s = "2026-11-20T18:00:00"

            with open_db_session(db_path) as db:
                db.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry, type)
                        VALUES ('5501', '零漂移測試', '半導體業', 'twse')
                        """
                    )
                )
                # Seed 2021 Q1..2026 Q3 EPS so Q1+Q2+Q3 of 2026 = 2.5 -> ytd_annualized = 2.5 * 4 / 3 = 10/3 = 3.3333333333333335!
                # Keep historical TTM ~ 2.0 (0.5/quarter) so 2026 Q1..Q3 (0.8333... or 0.5+0.5+1.5=2.5) accelerates cleanly
                # and triggers reported_run_rate -> forecast_eps = 10/3!
                eps_rows = []
                for yy, qq in _iter_quarters_back(2025, 4, 20):
                    eps_rows.append(
                        {
                            "date": _quarter_end_iso(yy, qq),
                            "stock_id": "5501",
                            "eps_basic": 0.50,
                            "eps_diluted": 0.50,
                            "source": "mops",
                            "year": yy,
                            "quarter": qq,
                            "updated_at": now_s,
                        }
                    )
                # 2026 Q1..Q3 sum = 2.5 -> ytd_annualized = 10/3, Q3=1.5 > Q2=0.5 > Q1=0.5 (QoQ & YoY acceleration!)
                for qq, eps_v in ((1, 0.50), (2, 0.50), (3, 1.50)):
                    eps_rows.append(
                        {
                            "date": _quarter_end_iso(2026, qq),
                            "stock_id": "5501",
                            "eps_basic": eps_v,
                            "eps_diluted": eps_v,
                            "source": "mops",
                            "year": 2026,
                            "quarter": qq,
                            "updated_at": now_s,
                        }
                    )
                db.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
                        VALUES (:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
                        """
                    ),
                    eps_rows,
                )
                # Smooth 36-month daily K-lines so no >35% split jump fires and monthly_pe anchors stay clean;
                # final bar close == exact boundary candidate!
                k_rows = []
                cur_d = date(2023, 11, 1)
                step = 0
                while cur_d <= as_of_d:
                    if cur_d.weekday() < 5:
                        # Smooth ramp from 240 -> 518 (<< 35% daily move)
                        px = round(240.0 + (278.0 * step / 780.0), 2)
                        if cur_d == as_of_d:
                            px = 518.0
                        k_rows.append(
                            {
                                "date": cur_d.isoformat(),
                                "stock_id": "5501",
                                "open": px,
                                "high": round(px * 1.01, 2),
                                "low": round(px * 0.99, 2),
                                "close": px,
                                "volume": 1000,
                            }
                        )
                        step += 1
                    cur_d += timedelta(days=1)
                db.execute(
                    text(
                        """
                        INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                        VALUES (:date, :stock_id, :open, :high, :low, :close, :volume)
                        """
                    ),
                    k_rows,
                )
                db.commit()

                with patch_taipei_today(as_of_d):
                    build_monthly_pe(db, as_of=as_of_d)
                    rebuild_valuation_snapshot(db, as_of=as_of_d)

                    # Force exact boundary price == price_b4 so any 0.01 rounding drift immediately flips tier!
                    snap_b4 = db.execute(
                        text("SELECT price_b4, annual_eps_est, forecast_method FROM valuation_snapshot WHERE stock_id = '5501'")
                    ).fetchone()
                    self.assertIsNotNone(snap_b4)
                    b4_exact = float(snap_b4[0])
                    ann_eps = float(snap_b4[1])
                    # Confirm we actually exercised a non-terminating repeating decimal forecast_eps!
                    self.assertNotAlmostEqual(ann_eps, round(ann_eps, 4), places=6)

                    db.execute(
                        text("UPDATE kline_technical SET open=:p, high=:p, low=:p, close=:p WHERE stock_id='5501' AND date=:d"),
                        {"p": b4_exact, "d": as_of_d.isoformat()},
                    )
                    db.commit()
                    rebuild_valuation_snapshot(db, as_of=as_of_d)

                    list_row = list_valuations(db, stock_ids="5501")[0]
                    detail = get_valuation(db, "5501")
                    analysis = stock_analysis_payload(db, "5501")

                base_scenario = next(
                    s for s in detail["scenario_valuations"] if s.get("id") == "base"
                )
                snap = detail["snapshot"]
                snap_bounds = [snap[f"price_b{i}"] for i in range(1, 6)]

                # Exact zero-drift parity across ALL 4 surfaces
                self.assertEqual(snap["tier"], "偏高")
                self.assertEqual(list_row["tier"], snap["tier"])
                self.assertEqual(base_scenario["tier"], snap["tier"])
                self.assertEqual(analysis["valuation"]["snapshot"]["tier"], snap["tier"])
                self.assertEqual(base_scenario["price_bounds"], snap_bounds)
                self.assertAlmostEqual(base_scenario["current_pe"], list_row["current_pe"], places=6)

    def test_bug_val_05_mops_html_basic_eps_priority_tdr_exclusion_and_openapi_same_batch_restatement(self) -> None:
        from backend.services.eps_loader import _parse_mops_eps_html, load_latest_eps_openapi

        # Part A: MOPS HTML column priority (prefer 基本每股盈餘 over 稀釋/稅前/停業) & 91xx TDR exclusion
        html_doc = """
        <html><body>
        <table>
          <thead>
            <tr>
              <th>公司代號</th>
              <th>公司名稱</th>
              <th>稅前每股盈餘(元)</th>
              <th>稀釋每股盈餘(元)</th>
              <th>停業單位每股盈餘(元)</th>
              <th>基本每股盈餘(元)</th>
            </tr>
          </thead>
          <tbody>
            <tr><td>2330</td><td>台積電</td><td>12.00</td><td>9.90</td><td>0.00</td><td>10.00</td></tr>
            <tr><td>9103</td><td>美德醫-DR</td><td>0.60</td><td>0.45</td><td>0.00</td><td>0.50</td></tr>
          </tbody>
        </table>
        </body></html>
        """
        parsed = _parse_mops_eps_html(html_doc, 2026, 1)
        by_sid = {r["stock_id"]: r["eps_cumulative"] for r in parsed}
        self.assertEqual(by_sid, {"2330": 10.0})
        self.assertNotIn("9103", by_sid)

        # Fallback to generic "每股盈餘" when "基本每股盈餘" is absent, still skipping 稀釋/稅前/停業
        html_generic = """
        <html><body>
        <table>
          <thead>
            <tr><th>公司代號</th><th>稀釋每股盈餘(元)</th><th>每股盈餘(元)</th></tr>
          </thead>
          <tbody>
            <tr><td>2317</td><td>2.10</td><td>2.25</td></tr>
          </tbody>
        </table>
        </body></html>
        """
        parsed_gen = _parse_mops_eps_html(html_generic, 2026, 1)
        self.assertEqual({r["stock_id"]: r["eps_cumulative"] for r in parsed_gen}, {"2317": 2.25})

        # Part B: Same-batch OpenAPI Q1 restatement + cumulative Q2 subtraction
        with tempfile.TemporaryDirectory(prefix="t5_val_bug05_") as tmp:
            db_path = Path(tmp) / "val_bug05.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                # 2303 has unprotected twse_openapi Q1=1.0; 2330 has protected mops Q1=1.0
                db.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
                        VALUES
                          ('2026-03-31', '2303', 1.0, NULL, 'twse_openapi', 2026, 1, '2026-05-15T10:00:00'),
                          ('2026-03-31', '2330', 1.0, NULL, 'mops', 2026, 1, '2026-05-15T10:00:00')
                        """
                    )
                )
                db.commit()

                # Batch contains restated Q1=1.5 and cumulative Q2=4.0 for BOTH stocks
                batch_payload = [
                    {"公司代號": "2303", "年度": "115", "季別": "1", "基本每股盈餘（元）": "1.50"},
                    {"公司代號": "2303", "年度": "115", "季別": "2", "基本每股盈餘（元）": "4.00"},
                    {"公司代號": "2330", "年度": "115", "季別": "1", "基本每股盈餘（元）": "1.50"},
                    {"公司代號": "2330", "年度": "115", "季別": "2", "基本每股盈餘（元）": "4.00"},
                ]

                def _fake_request(self_sess, method, url, **kwargs):
                    resp = MagicMock()
                    resp.status_code = 200
                    resp.raise_for_status = MagicMock()
                    resp.json.return_value = batch_payload if url.endswith("t187ap06_L_ci") else []
                    return resp

                with patch("requests.sessions.Session.request", new=_fake_request):
                    load_latest_eps_openapi(db)

                rows = db.execute(
                    text("SELECT stock_id, quarter, eps_basic, source FROM quarterly_eps ORDER BY stock_id, quarter")
                ).fetchall()
                got = {(str(r[0]), int(r[1])): (float(r[2]), str(r[3])) for r in rows}

                # 2303 (unprotected twse_openapi): Q1 updated to 1.5, Q2 = 4.0 - 1.5 = 2.5 (sum == 4.0)
                self.assertEqual(got[("2303", 1)], (1.5, "twse_openapi"))
                self.assertEqual(got[("2303", 2)], (2.5, "twse_openapi"))
                self.assertAlmostEqual(got[("2303", 1)][0] + got[("2303", 2)][0], 4.0, places=4)

                # 2330 (protected mops): Q1 stays 1.0 (mops), Q2 = 4.0 - 1.0 = 3.0 (sum == 4.0)
                self.assertEqual(got[("2330", 1)], (1.0, "mops"))
                self.assertEqual(got[("2330", 2)], (3.0, "twse_openapi"))
                self.assertAlmostEqual(got[("2330", 1)][0] + got[("2330", 2)][0], 4.0, places=4)

    def test_bug_val_07_all_five_backend_guards(self) -> None:
        from backend.services import valuation_inputs as vi_mod
        from backend.services.financial_loader import _recalc_monthly_revenue_yoy

        with tempfile.TemporaryDirectory(prefix="t5_val_bug07_") as tmp:
            tmp_path = Path(tmp)

            # Guard 2: valuation_review_queue on minimal DB without forward_eps_estimate table
            min_db = tmp_path / "minimal_no_table.db"
            min_engine = create_engine(f"sqlite:///{min_db}", connect_args={"check_same_thread": False})
            MinSession = sessionmaker(autocommit=False, autoflush=False, bind=min_engine)
            with MinSession() as mdb:
                mdb.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)"))
                mdb.commit()
                rq = vi_mod.valuation_review_queue(mdb)
                self.assertEqual(rq["count"], 0)
                self.assertEqual(rq["items"], [])
            min_engine.dispose()

            # Guards 1, 3, 4, 5 on full schema temp DB
            db_path = tmp_path / "guards.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                # Guard 1: convertible_dilution_map ignores malformed 'N/A' date when as_of=None
                db.execute(
                    text(
                        """
                        INSERT INTO convertible_bond_snapshot(
                          date, bond_code, stock_id, short_name, outstanding_amount, issue_amount,
                          conversion_price, maturity_date, listing_status, updated_at
                        ) VALUES
                          ('2026-06-30', '23301', '2330', '台積一', 5000.0, 5000.0, 1000.0, '2028-06-30', '交易', '2026-06-30T18:00:00'),
                          ('N/A', '23309', '2330', '壞日期', 0.0, 0.0, NULL, NULL, '已下市', '2026-06-30T18:00:00')
                        """
                    )
                )
                db.commit()
                cb_map = vi_mod.convertible_dilution_map(db, as_of=None, stock_id="2330")
                self.assertIn("2330", cb_map)
                self.assertEqual(cb_map["2330"]["active_convertible_bonds"], 1)
                self.assertTrue(cb_map["2330"]["convertible_dilution_possible"])

                # Guard 3: sync_curated_valuation_inputs updates stock_id on ON CONFLICT(estimate_id / scenario_id)
                est_file = tmp_path / "estimates.json"
                cat_file = tmp_path / "catalysts.json"

                def _write_curated(sid: str) -> None:
                    est_file.write_text(
                        json.dumps(
                            {
                                "estimates": [
                                    {
                                        "estimate_id": "t5-est-1",
                                        "stock_id": sid,
                                        "target_year": 2027,
                                        "eps": 55.0,
                                        "institution": "測試證券",
                                        "source_url": "https://example.test/est",
                                        "source_title": "Test",
                                        "published_at": "2026-06-15",
                                        "review_status": "approved",
                                        "notes": "",
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    cat_file.write_text(
                        json.dumps(
                            {
                                "scenarios": [
                                    {
                                        "scenario_id": "t5-cat-1",
                                        "stock_id": sid,
                                        "title": "Test Catalyst",
                                        "target_period": "2027",
                                        "shipment_start_quarter": "2027Q1",
                                        "units_low": 100,
                                        "units_base": 200,
                                        "units_high": 300,
                                        "asp": 10.0,
                                        "fx_rate": 32.0,
                                        "attribution_ratio": 0.5,
                                        "net_margin": 0.2,
                                        "diluted_shares": 1000000.0,
                                        "source_type": "public",
                                        "source_name": "Test",
                                        "source_url": "https://example.test/cat",
                                        "published_at": "2026-06-15",
                                        "review_status": "approved",
                                        "notes": "",
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )

                with patch.object(vi_mod, "ESTIMATES_PATH", est_file), patch.object(
                    vi_mod, "CATALYSTS_PATH", cat_file
                ):
                    _write_curated("2317")
                    vi_mod.sync_curated_valuation_inputs(db)
                    _write_curated("2330")
                    vi_mod.sync_curated_valuation_inputs(db)

                est_sid = db.execute(
                    text("SELECT stock_id FROM forward_eps_estimate WHERE estimate_id = 't5-est-1'")
                ).scalar()
                cat_sid = db.execute(
                    text("SELECT stock_id FROM catalyst_scenario WHERE scenario_id = 't5-cat-1'")
                ).scalar()
                self.assertEqual(est_sid, "2330")
                self.assertEqual(cat_sid, "2330")

                # Guard 4: approved_consensus & approved_consensus_map order by TRIM(institution), published_at DESC
                db.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(
                          estimate_id, stock_id, target_year, eps, institution, source_url,
                          source_title, published_at, discovered_at, review_status, reviewed_at, notes, updated_at
                        ) VALUES
                          ('ws-old', '8358', 2027, 40.0, ' 高盛證券 ', 'https://example.test/1', 'old', '2026-04-01', '2026-04-01', 'approved', '2026-04-01', '', '2026-04-01T10:00:00'),
                          ('ws-new', '8358', 2027, 55.0, '高盛證券', 'https://example.test/2', 'new', '2026-06-15', '2026-06-15', 'approved', '2026-06-15', '', '2026-06-15T10:00:00')
                        """
                    )
                )
                db.commit()
                c_one = vi_mod.approved_consensus(db, "8358", as_of=date(2026, 6, 30))
                c_map = vi_mod.approved_consensus_map(db, as_of=date(2026, 6, 30))
                self.assertIsNotNone(c_one)
                self.assertEqual(c_one["median_eps"], 55.0)
                self.assertEqual(c_map["8358"]["median_eps"], 55.0)

                # Guard 5: _recalc_monthly_revenue_yoy updates timestamped date rows ('2026-05-01 00:00:00')
                db.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                        VALUES
                          ('2025-05-01 00:00:00', '2330', 100.0, 2025, 5, NULL, '2025-06-10T10:00:00'),
                          ('2026-05-01 00:00:00', '2330', 125.0, 2026, 5, NULL, '2026-06-10T10:00:00')
                        """
                    )
                )
                db.commit()
                updated = _recalc_monthly_revenue_yoy(db)
                self.assertGreaterEqual(updated, 1)
                yoy_val = db.execute(
                    text("SELECT yoy_pct FROM monthly_revenue WHERE stock_id = '2330' AND date = '2026-05-01 00:00:00'")
                ).scalar()
                self.assertIsNotNone(yoy_val)
                self.assertAlmostEqual(float(yoy_val), 25.0, places=4)

    def test_split_quarantine_exact_35pct_boundary_multi_split_suspension_gap_and_pit_recovery(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            evaluate_valuation_pit,
        )

        with tempfile.TemporaryDirectory(prefix="t5_val_split_") as tmp:
            db_path = Path(tmp) / "split_bounds.db"
            initialize_db_file(db_path)
            now_s = "2026-06-30T18:00:00"

            with open_db_session(db_path) as db:
                # 5 boundary stocks:
                # 7601: exact -35.0% and +35.0% moves (MUST NOT quarantine)
                # 7602: -35.01% move on 2025-08-15 (MUST quarantine <= 2025-08)
                # 7603: two splits (2024-06-17 then 2025-10-15) -> MAX(date) == 2025-10-15
                # 7604: suspension gap (2025-08-01 close 100 -> 20-day halt -> 2025-08-25 close 50) -> MUST quarantine
                # 7605: future split on 2026-05-15 -> PIT at 2026-03-31 must NOT leak future split, while 2026-06-30 quarantines!
                for sid in ("7601", "7602", "7603", "7604", "7605"):
                    db.execute(
                        text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (:s, :n, '半導體業', 'twse')"),
                        {"s": sid, "n": f"分割邊界{sid}"},
                    )
                    for yy, qq in _iter_quarters_back(2026, 1, 20):
                        db.execute(
                            text(
                                """
                                INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
                                VALUES (:d, :s, 2.0, 2.0, 'mops', :y, :q, :u)
                                """
                            ),
                            {"d": _quarter_end_iso(yy, qq), "s": sid, "y": yy, "q": qq, "u": now_s},
                        )

                # Generate monthly-sampled trading days across 2023-07 .. 2026-06
                all_days: list[date] = []
                cur = date(2023, 7, 3)
                while cur <= date(2026, 6, 30):
                    if cur.weekday() < 5 and cur.day in (1, 2, 3, 14, 15, 16, 17, 25, 26, 27):
                        all_days.append(cur)
                    cur += timedelta(days=1)

                def _insert_series(sid: str, price_fn) -> None:
                    rows = []
                    for d in all_days:
                        px = price_fn(d)
                        if px is None:
                            continue
                        rows.append(
                            {
                                "date": d.isoformat(),
                                "stock_id": sid,
                                "open": px,
                                "high": px,
                                "low": px,
                                "close": px,
                                "volume": 500,
                            }
                        )
                    db.execute(
                        text(
                            """
                            INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                            VALUES (:date, :stock_id, :open, :high, :low, :close, :volume)
                            """
                        ),
                        rows,
                    )

                # 7601: exact -35.0% on 2025-08-15 (100 -> 65.0) and exact +35.0% on 2025-09-15 (65.0 -> 87.75)
                def _px_7601(d: date) -> float:
                    if d < date(2025, 8, 15):
                        return 100.0
                    if d < date(2025, 9, 15):
                        return 65.0
                    return 87.75

                # 7602: -35.01% on 2025-08-15 (100.0 -> 64.99)
                def _px_7602(d: date) -> float:
                    return 100.0 if d < date(2025, 8, 15) else 64.99

                # 7603: two splits — 2024-06-17 (200->100) then 2025-10-15 (100->50)
                def _px_7603(d: date) -> float:
                    if d < date(2024, 6, 17):
                        return 200.0
                    if d < date(2025, 10, 15):
                        return 100.0
                    return 50.0

                # 7604: suspension gap between 2025-08-02 and 2025-08-24, reopening at 50 (-50%)
                def _px_7604(d: date) -> float | None:
                    if date(2025, 8, 2) <= d <= date(2025, 8, 24):
                        return None
                    return 100.0 if d < date(2025, 8, 2) else 50.0

                # 7605: smooth 120 -> 140 until 2026-05-14, then 2:1 split to 70 on 2026-05-15
                def _px_7605(d: date) -> float:
                    if d < date(2026, 5, 15):
                        offset = (d - date(2023, 7, 3)).days / 1000.0
                        return round(120.0 + 20.0 * offset, 2)
                    return 70.0

                _insert_series("7601", _px_7601)
                _insert_series("7602", _px_7602)
                _insert_series("7603", _px_7603)
                _insert_series("7604", _px_7604)
                _insert_series("7605", _px_7605)
                db.commit()

                build_monthly_pe(db, as_of=date(2026, 6, 30))

            # Evaluate all 5 split-quarantine boundary stocks via read-only PIT engine (matching snapshot logic!)
            with open_readonly_session(db_path) as ro_db:
                pit_june = evaluate_valuation_pit(
                    ro_db,
                    as_of=date(2026, 6, 30),
                    stock_ids=["7601", "7602", "7603", "7604", "7605"],
                )

                # 7601: exact -35.0% and +35.0% -> NOT quarantined (retains full >=20 months & ok_own_pe!)
                p7601 = pit_june["7601"]
                self.assertEqual(p7601["status"], "ok_own_pe")
                self.assertGreaterEqual(p7601["months_covered"], 20)
                self.assertNotIn("split_discontinuity_quarantined", p7601.get("quality_flags") or [])

                # 7602: -35.01% on 2025-08-15 -> quarantined <= 2025-08 (9 completed PIT months: 2025-09..2026-05)
                p7602 = pit_june["7602"]
                self.assertIn("split_discontinuity_quarantined", p7602.get("quality_flags") or [])
                self.assertEqual(p7602["months_covered"], 9)

                # 7603: two splits (2024-06-17 then 2025-10-15) -> quarantined <= MAX(date) 2025-10 (7 completed PIT months)
                p7603 = pit_june["7603"]
                self.assertIn("split_discontinuity_quarantined", p7603.get("quality_flags") or [])
                self.assertEqual(p7603["months_covered"], 7)

                # 7604: suspension-gap split (2025-08-01 -> 2025-08-25) -> quarantined <= 2025-08 (9 completed PIT months)
                p7604 = pit_june["7604"]
                self.assertIn("split_discontinuity_quarantined", p7604.get("quality_flags") or [])
                self.assertEqual(p7604["months_covered"], 9)

                # 7605: PIT-before-future-split recovery (2026-03-31) vs post-split quarantine (2026-06-30)
                pit_before = evaluate_valuation_pit(ro_db, as_of=date(2026, 3, 31), stock_ids=["7605"])["7605"]
                pit_after = pit_june["7605"]

                self.assertEqual(pit_before["status"], "ok_own_pe")
                self.assertGreaterEqual(pit_before["months_covered"], 20)
                self.assertNotIn("split_discontinuity_quarantined", pit_before.get("quality_flags") or [])

                self.assertEqual(pit_after["months_covered"], 0)
                self.assertIn("split_discontinuity_quarantined", pit_after.get("quality_flags") or [])

    def test_bug_val_09_mops_eps_html_rejects_preferred_shares_summaries_and_decimals(self) -> None:
        from backend.services.eps_loader import _cumulative_to_single, _parse_mops_eps_html

        html_doc = """
        <html><body>
        <table>
          <thead>
            <tr>
              <th>公司代號</th>
              <th>公司名稱</th>
              <th>基本每股盈餘(元)</th>
            </tr>
          </thead>
          <tbody>
            <tr><td>2881</td><td>富邦金</td><td>3.20</td></tr>
            <tr><td>2881A</td><td>富邦特</td><td>0.50</td></tr>
            <tr><td>2002A</td><td>中鋼特</td><td>0.30</td></tr>
            <tr><td>2025年合計</td><td>小計</td><td>99.99</td></tr>
            <tr><td>233.5</td><td>非整數列</td><td>1.25</td></tr>
            <tr><td>2330.0</td><td>台積電</td><td>10.00</td></tr>
            <tr><td>9103</td><td>美德醫-DR</td><td>0.50</td></tr>
            <tr><td>2498</td><td>宏達電</td><td>-1.25</td></tr>
          </tbody>
        </table>
        </body></html>
        """
        parsed = _parse_mops_eps_html(html_doc, 2026, 1)
        pairs = [(r["stock_id"], r["eps_cumulative"]) for r in parsed]
        self.assertEqual(len(pairs), 3, f"Expected strictly 3 valid common stocks, got {pairs}")
        self.assertEqual(dict(pairs), {"2881": 3.2, "2330": 10.0, "2498": -1.25})

        # Confirm _cumulative_to_single preserves 2881=3.2 (never overwritten by 2881A=0.5)
        singles = _cumulative_to_single(parsed)
        self.assertEqual({r["stock_id"]: r["eps_basic"] for r in singles}, {"2881": 3.2, "2330": 10.0, "2498": -1.25})

    def test_bug_val_10_consensus_non_ascii_whitespace_dedup_minimal_db_and_latest_capital_dirty_date(self) -> None:
        from backend.services import valuation_inputs as vi_mod

        with tempfile.TemporaryDirectory(prefix="t5_val_bug10_") as tmp:
            tmp_path = Path(tmp)

            # Part A: Non-ASCII-space whitespace (\t, \u3000, \n) institution dedup & stripped sources
            db_path = tmp_path / "bug10.db"
            initialize_db_file(db_path)
            with open_db_session(db_path) as db:
                db.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(
                          estimate_id, stock_id, target_year, eps, institution, source_url,
                          source_title, published_at, discovered_at, review_status, reviewed_at, notes, updated_at
                        ) VALUES
                          ('t-old', '2330', 2027, 40.0, :tab_inst, 'https://example.test/1', 'old', '2026-04-01', '2026-04-01', 'approved', '2026-04-01', '', '2026-04-01T10:00:00'),
                          ('t-new', '2330', 2027, 55.0, '高盛證券', 'https://example.test/2', 'new', '2026-06-15', '2026-06-15', 'approved', '2026-06-15', '', '2026-06-15T10:00:00'),
                          ('fw-old', '2317', 2027, 10.0, :fw_inst, 'https://example.test/3', 'old', '2026-04-01', '2026-04-01', 'approved', '2026-04-01', '', '2026-04-01T10:00:00'),
                          ('fw-new', '2317', 2027, 18.0, '花旗證券', 'https://example.test/4', 'new', '2026-06-15', '2026-06-15', 'approved', '2026-06-15', '', '2026-06-15T10:00:00'),
                          ('nl-old', '2454', 2027, 60.0, :nl_inst, 'https://example.test/5', 'old', '2026-04-01', '2026-04-01', 'approved', '2026-04-01', '', '2026-04-01T10:00:00'),
                          ('nl-new', '2454', 2027, 80.0, '大摩', 'https://example.test/6', 'new', '2026-06-15', '2026-06-15', 'approved', '2026-06-15', '', '2026-06-15T10:00:00'),
                          ('rev-old', '2308', 2027, 20.0, '瑞銀', 'https://example.test/7', 'old', '2026-04-01', '2026-04-01', 'approved', '2026-04-01', '', '2026-04-01T10:00:00'),
                          ('rev-new', '2308', 2027, 25.0, :rev_inst, 'https://example.test/8', 'new', '2026-06-15', '2026-06-15', 'approved', '2026-06-15', '', '2026-06-15T10:00:00')
                        """
                    ),
                    {
                        "tab_inst": "\t高盛證券",
                        "fw_inst": "\u3000花旗證券",
                        "nl_inst": "\n大摩",
                        "rev_inst": "\u3000瑞銀\t",
                    },
                )
                # Part C seed: dirty 'N/A' date alongside valid '2026-06-30' capital snapshot
                db.execute(
                    text(
                        """
                        INSERT INTO stock_capital_snapshot(
                          date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at
                        ) VALUES
                          ('2026-06-30', '2330', 25900000000.0, 25900000000.0, 'MOPS', 'https://example.test/cap', '2026-06-30T18:00:00'),
                          ('N/A', '2330', 100.0, 100.0, 'DIRTY', 'https://example.test/bad', '2026-06-30T18:00:00')
                        """
                    )
                )
                db.commit()

                as_of_d = date(2026, 6, 30)
                cmap = vi_mod.approved_consensus_map(db, as_of=as_of_d)
                expected = {
                    "2330": (55.0, "高盛證券"),
                    "2317": (18.0, "花旗證券"),
                    "2454": (80.0, "大摩"),
                    "2308": (25.0, "瑞銀"),
                }
                for sid, (exp_eps, exp_inst) in expected.items():
                    one = vi_mod.approved_consensus(db, sid, as_of=as_of_d)
                    self.assertIsNotNone(one)
                    self.assertIn(sid, cmap)
                    self.assertEqual(one["median_eps"], exp_eps)
                    self.assertEqual(cmap[sid]["median_eps"], exp_eps)
                    self.assertEqual(one["source_count"], 1)
                    self.assertEqual(cmap[sid]["source_count"], 1)
                    self.assertEqual(one["sources"][0]["institution"], exp_inst)
                    self.assertEqual(cmap[sid]["sources"][0]["institution"], exp_inst)

                # Part C assertion: latest_capital(as_of=None) ignores 'N/A' and picks '2026-06-30'
                cap = vi_mod.latest_capital(db, "2330", as_of=None)
                self.assertIsNotNone(cap)
                self.assertEqual(cap["date"], "2026-06-30")
                self.assertEqual(cap["issued_common_shares"], 25900000000.0)
                self.assertEqual(cap["diluted_shares"], 25900000000.0)

            # Part B: Minimal DB without forward_eps_estimate returns None / {} without OperationalError
            min_db = tmp_path / "minimal_no_consensus_table.db"
            min_engine = create_engine(f"sqlite:///{min_db}", connect_args={"check_same_thread": False})
            MinSession = sessionmaker(autocommit=False, autoflush=False, bind=min_engine)
            with MinSession() as mdb:
                mdb.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)"))
                mdb.commit()
                self.assertIsNone(vi_mod.approved_consensus(mdb, "2330", as_of=date(2026, 6, 30)))
                self.assertEqual(vi_mod.approved_consensus_map(mdb, as_of=date(2026, 6, 30)), {})
            min_engine.dispose()


if __name__ == "__main__":
    unittest.main()
