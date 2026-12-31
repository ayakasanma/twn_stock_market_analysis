"""Tier 4 Scenario 5 — Cyclical Peak Value-Trap, Split Quarantine, Full Pipeline & Weekend Alignment.

End-to-end real-world valuation workflow scenarios:
1. Cyclical peak value-trap (7101), post-split (7405/7407), 8Q constant-15x (7006), and P/S + catalyst (3363)
   proving zero false `特價` ratings + immutable PIT parity + `data_quality.audit_valuation_data`.
2. Full `ensure_valuation_inputs(db)` (mocked TWSE/TPEx official feeds) -> `rebuild_valuation_snapshot`
   -> ASGI `/api/valuation` & `/api/data/status` -> `audit_valuation_data`.
3. Weekend / Taipei midnight run alignment (`taipei_today() == Sat 2026-07-18`, `latest_kline_date == 2026-07-15`).
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    DAILY_MARKET_VALUATION_COLS,
    VALUATION_AS_OF,
    build_valuation_universe_db,
    collect_database_status_keys,
    finalize_sqlite_file,
    has_table_columns,
    open_db_session,
    open_readonly_session,
    patch_taipei_today,
)
from tests_e2e.helpers.contracts import (
    asgi_request_json,
    assert_all_finite,
    assert_sqlite_unchanged,
    require_contract_attr,
    snapshot_sqlite_hashes,
)


class _FakeHttpResp:
    def __init__(self, json_data: Any = None, text_data: str = "") -> None:
        self.status_code = 200
        self._json = json_data
        self._text = text_data
        self.content = text_data.encode("utf-8")

    @property
    def text(self) -> str:
        return self._text

    def json(self) -> Any:
        return self._json if self._json is not None else json.loads(self._text)

    def raise_for_status(self) -> None:
        return None


class TestT4S5CyclicalValueTrapAndSplitValuation(unittest.TestCase):
    """Real-world valuation accuracy scenarios covering value traps, splits, and weekend runs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t4_s5_val_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "val_s5.db"
        build_valuation_universe_db(self.db_path, as_of=VALUATION_AS_OF)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Value-trap (7101) + post-split (7405/7407) + 8Q trap (7006) + P/S catalyst (3363) end-to-end
    def test_value_traps_splits_and_ps_catalyst_end_to_end_with_pit_and_audit(self) -> None:
        import backend.services.data_quality as dq_mod
        from backend.services.valuation_engine import (
            build_monthly_pe,
            evaluate_valuation_pit,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        audit_fn = require_contract_attr(self, dq_mod, "audit_valuation_data")

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)

            v_7101 = get_valuation(db, "7101", as_of=VALUATION_AS_OF)
            v_7006 = get_valuation(db, "7006", as_of=VALUATION_AS_OF)
            v_7405 = get_valuation(db, "7405", as_of=VALUATION_AS_OF)
            v_7407 = get_valuation(db, "7407", as_of=VALUATION_AS_OF)
            v_3363 = get_valuation(db, "3363", as_of=VALUATION_AS_OF)
            audit_report = audit_fn(db)

        finalize_sqlite_file(self.db_path)
        hashes_before = snapshot_sqlite_hashes(self.db_path)
        with open_readonly_session(self.db_path) as ro_db:
            pit = evaluate_valuation_pit(ro_db, as_of=VALUATION_AS_OF, stock_ids=["7101", "7006", "7405", "7407", "3363"])
        assert_sqlite_unchanged(self, hashes_before, self.db_path, context="T4S5 PIT")

        # 7101 cyclical peak: downgraded below TTM 12.50, flagged with earnings_deceleration, NOT falsely 特價!
        self.assertLess(float(v_7101["snapshot"]["forecast_eps"]), 12.50)
        self.assertIn("earnings_deceleration", v_7101["snapshot"].get("quality_flags") or [])
        self.assertNotEqual(v_7101["snapshot"]["tier"], "特價")
        self.assertEqual(pit["7101"]["tier"], v_7101["snapshot"]["tier"])

        # 7006 8Q constant-15x trap: NOT ok_own_pe, NOT 特價!
        self.assertNotEqual(v_7006["snapshot"]["status"], "ok_own_pe")
        self.assertNotEqual(v_7006["snapshot"]["tier"], "特價")

        # 7405 & 7407 post-split: 7405 anchored ~10x (not 20x), 7407 falls back to normalized peers with split flag
        self.assertLess(float(v_7405["snapshot"]["pe_q5"]), 15.0)
        self.assertEqual(v_7407["snapshot"]["status"], "ok_peer_pe")
        self.assertIn("split_discontinuity_quarantined", v_7407["snapshot"].get("quality_flags") or [])

        # 3363 negative EPS P/S + isolated catalyst
        self.assertEqual(v_3363["snapshot"]["status"], "ok_peer_ps")
        self.assertIsNone(v_3363["snapshot"].get("current_pe"))
        self.assertAlmostEqual(float(v_3363["snapshot"].get("current_ps") or 0.0), 5.0, places=2)
        self.assertEqual(len(v_3363["catalyst_scenarios"]), 1)
        self.assertIn("研究情境", v_3363["catalyst_scenarios"][0]["warning"])
        self.assertEqual(pit["3363"]["status"], "ok_peer_ps")
        self.assertIsNone(pit["3363"]["current_pe"])

        self.assertIsInstance(audit_report, dict)
        assert_all_finite(self, audit_report)

    # 2. Full Pipeline Refresh (ensure_valuation_inputs -> rebuild_valuation_snapshot -> ASGI endpoints -> status)
    def test_full_valuation_refresh_pipeline_to_api_and_status(self) -> None:
        import backend.main as main_mod
        from backend.services.refresh_pipeline import ensure_valuation_inputs, latest_kline_date
        from backend.services.valuation_engine import rebuild_valuation_snapshot

        def fake_feeds(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeHttpResp:
            if "BWIBBU_ALL" in url:
                return _FakeHttpResp(
                    json_data=[
                        {"Code": "2330", "Name": "台積電", "PEratio": "32.17", "DividendYield": "1.85", "PBratio": "6.80", "DividendYear": "114", "FiscalYearQuarter": "115Q1"},
                        {"Code": "2881", "Name": "富邦金", "PEratio": "11.40", "DividendYield": "5.10", "PBratio": "1.25", "DividendYear": "114", "FiscalYearQuarter": "115Q1"},
                    ]
                )
            if "tpex_mainboard_peratio_analysis" in url:
                return _FakeHttpResp(
                    json_data=[
                        {"SecuritiesCompanyCode": "8358", "CompanyName": "金居", "PriceEarningRatio": "15.00", "YieldRatio": "4.20", "PriceBookRatio": "3.10"},
                    ]
                )
            if "t187ap03" in url or "t187ap05" in url or "t187ap06" in url:
                return _FakeHttpResp(json_data=[])
            return _FakeHttpResp(text_data="<html><body></body></html>")

        with (
            patch("requests.sessions.Session.request", fake_feeds),
            patch("time.sleep", lambda *_a, **_k: None),
            patch_taipei_today(VALUATION_AS_OF),
        ):
            with open_db_session(self.db_path) as db:
                ok_tbl, cols = has_table_columns(db, "daily_market_valuation", DAILY_MARKET_VALUATION_COLS)
                self.assertTrue(ok_tbl, f"V-ACC-05: daily_market_valuation missing {sorted(DAILY_MARKET_VALUATION_COLS - cols)}")

                ensure_valuation_inputs(db)
                as_of_k = latest_kline_date(db)
                self.assertEqual(as_of_k, VALUATION_AS_OF)
                rebuild_valuation_snapshot(db, as_of=as_of_k)

                def _override_db():
                    yield db

                main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
                try:
                    st_v, p_v = asgi_request_json(main_mod.app, "GET", "/api/valuation", query_string="stock_ids=2330,8358,2881")
                    st_s, p_s = asgi_request_json(main_mod.app, "GET", "/api/data/status")
                finally:
                    main_mod.app.dependency_overrides.clear()

        self.assertEqual(st_v, 200)
        self.assertEqual(st_s, 200)
        assert_all_finite(self, p_v)
        assert_all_finite(self, p_s)
        by_id = {x["stock_id"]: x for x in p_v["items"]}
        self.assertIsNotNone(by_id["2881"].get("pb_ratio"), "V-ACC-05: 2881 pb_ratio must be populated after refresh")
        self.assertIsNotNone(by_id["8358"].get("dividend_yield"), "V-ACC-05: 8358 dividend_yield must be populated after refresh")
        self.assertAlmostEqual(float(by_id["2881"]["pb_ratio"]), 1.25, places=2)
        self.assertAlmostEqual(float(by_id["8358"]["dividend_yield"]), 4.20, places=2)
        status_keys = collect_database_status_keys(p_s)
        self.assertTrue(
            any(
                k == "eps" or "quarterly_eps" in k or k.startswith("eps_") or k.endswith("_eps")
                for k in status_keys
            ),
            f"V-ACC-07: /api/data/status must expose EPS coverage metrics (keys={sorted(status_keys)})",
        )
        self.assertTrue(
            any(
                "monthly_pe" in k or k in {"pe", "pe_history", "valuation_pe", "pe_coverage"}
                for k in status_keys
            ),
            f"V-ACC-07: /api/data/status must expose monthly_pe coverage metrics (keys={sorted(status_keys)})",
        )

    # 3. Weekend / Taipei Run Alignment (Saturday Taipei date aligns default snapshot as_of to latest_kline_date)
    def test_weekend_taipei_run_aligns_snapshot_as_of_to_latest_kline_date(self) -> None:
        from backend.services.refresh_pipeline import latest_kline_date
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        # Simulate Saturday 2026-07-18 in Taipei while latest K-line is 2026-07-15
        with patch_taipei_today(date(2026, 7, 18)):
            with open_db_session(self.db_path) as db:
                build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
                kline_as_of = latest_kline_date(db)
                self.assertEqual(kline_as_of, VALUATION_AS_OF)
                # Call rebuild_valuation_snapshot with DEFAULT as_of=None so the SUT itself
                # must align to latest_kline_date (2026-07-15), NOT Saturday 2026-07-18!
                res = rebuild_valuation_snapshot(db)
                det = get_valuation(db, "8358")

        self.assertEqual(res["as_of"], VALUATION_AS_OF.isoformat())
        self.assertEqual(
            det["as_of"],
            VALUATION_AS_OF.isoformat(),
            f"V-ACC-06: Weekend get_valuation(db, '8358') must align with snapshot as_of ({VALUATION_AS_OF.isoformat()}), not weekend date ({det['as_of']})",
        )


if __name__ == "__main__":
    unittest.main()
