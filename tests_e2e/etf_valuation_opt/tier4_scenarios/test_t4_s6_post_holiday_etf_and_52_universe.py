"""Tier 4 Scenario 6 — Post-9-Day-Holiday Taiwan ETF Disclosure & Full 52-ETF Universe Scenario.

End-to-end real-world Taiwan ETF operational scenarios:
1. First trading day after a 9-calendar-day Lunar New Year closure (`2026-02-13` -> `2026-02-23`):
   proves trading-session freshness (`"recent"`, `holding_lag_sessions == 1`), `refresh_etf_stage`
   acceptance, and valid toolkit readiness.
2. Full 52-ETF realistic TWSE workbench universe: post-split `0050`, 5y+ `0056` (~243 sessions/yr),
   multi-year dividend calendar, verified 0-dividend `00982A`, mixed exit+buy `8358` & full exit `2603`,
   exclusion of untracked `00952`/`00953`, and All vs Active `top-holdings`.
3. Null-cash dividend corruption isolation: proves corrupt past dividend on `0056` downgrades ONLY
   `0056`'s total-return basis while healthy sibling ETFs remain intact.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_etf_universe_db,
    build_lny_holiday_etf_db,
    build_null_cash_dividend_etf_db,
    open_db_session,
)
from tests_e2e.helpers.contracts import assert_all_finite


class TestT4S6PostHolidayEtfAnd52Universe(unittest.TestCase):
    """Real-world Taiwan ETF calendar, 52-ETF universe, and data-integrity scenarios."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t4_s6_etf_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Post-9-day Lunar New Year disclosure scenario (2026-02-13 -> 2026-02-23, 10 cal days / 1 session)
    def test_post_9day_lny_holiday_disclosure_recommendations_toolkit_and_refresh_stage(self) -> None:
        import scripts.refresh_etf_stage as stage_mod
        from backend.services.etf_holdings_loader import etf_recommendations
        from backend.services.etf_toolkit import etf_toolkit_payload

        lny_db = self.tmp_dir / "lny_s6.db"
        build_lny_holiday_etf_db(lny_db)

        with open_db_session(lny_db) as db:
            recs = etf_recommendations(db, as_of="2026-02-23")
            tk = etf_toolkit_payload(db, as_of=date(2026, 2, 23))

            with (
                patch.object(stage_mod, "resolve_scheduled_target", return_value=(date(2026, 2, 23), {"target_date": "2026-02-23"})),
                patch.object(stage_mod, "SessionLocal", return_value=db),
                patch.object(stage_mod, "init_database_schema", lambda: None),
                patch.object(stage_mod, "load_etf_list", return_value={"status": "success", "etf_count": 56}),
                patch.object(stage_mod, "load_etf_holdings", return_value={"etf_requested": 52, "etf_loaded": 52, "holdings_upserted": 200, "failed": []}),
                patch.object(stage_mod, "refresh_etf_price_history", return_value={"status": "success", "coverage_ok": True, "target_date": "2026-02-23", "rows_upserted": 52, "target_fetch": {"rows_upserted": 52}}),
                patch.object(stage_mod, "load_etf_dividend_calendar", return_value={"status": "success", "covered_etfs": 52, "tracked_etfs": 52, "rows_loaded": 200}),
                patch.object(db, "close", lambda: None),
            ):
                stage_report = stage_mod.run_refresh(passive_limit=30, max_workers=1, min_loaded_ratio=0.8)

        assert_all_finite(self, recs)
        assert_all_finite(self, tk)
        self.assertEqual(len(recs["items"]), 52)
        item_981 = next(x for x in recs["items"] if x["etf_id"] == "00981A")
        self.assertEqual(item_981["freshness"], "recent")
        self.assertEqual(item_981.get("holding_lag_sessions"), 1)
        self.assertIn("score_breakdown", item_981)
        # 10-calendar-day LNY gap (<= 14d) must NOT falsely trigger a price discontinuity on 0056!
        p0056 = next(x for x in tk["performance"]["items"] if x["etf_id"] == "0056")
        self.assertFalse(p0056["discontinuity_detected"], "10-day LNY holiday gap must not trigger price discontinuity")
        self.assertEqual(stage_report["persistence_class"], "publishable", f"Stage errors: {stage_report.get('errors')}")

    # 2. Full 52-ETF workbench universe (0050 split + 0056 5y+ + 00982A 0-div + 8358/2603 exits + hygiene)
    def test_full_52_etf_universe_end_to_end_workbench_coherence(self) -> None:
        from backend.services.etf_holdings_loader import (
            etf_overview,
            etf_recommendations,
            etf_top_holdings_ranking,
            stock_etf_exposure,
        )
        from backend.services.etf_toolkit import etf_toolkit_payload

        db_path = self.tmp_dir / "full52.db"
        meta = build_etf_universe_db(db_path, include_strategy_snapshot=True)

        with open_db_session(db_path) as db:
            ov = etf_overview(db)
            recs = etf_recommendations(db, as_of=ETF_AS_OF)
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))
            top_active = etf_top_holdings_ranking(db, only_active=True)
            top_all = etf_top_holdings_ranking(db, only_active=False)
            exp_8358 = stock_etf_exposure(db, "8358")
            exp_2603 = stock_etf_exposure(db, "2603")

        assert_all_finite(self, {"ov": ov, "recs": recs, "tk": tk, "e8358": exp_8358, "e2603": exp_2603})
        self.assertEqual(len(ov), 52)
        self.assertEqual(len(recs["items"]), 52)
        self.assertNotIn("00953", {x["etf_id"] for x in recs["items"]})

        p0050 = next(x for x in tk["performance"]["items"] if x["etf_id"] == "0050")
        p0056 = next(x for x in tk["performance"]["items"] if x["etf_id"] == "0056")
        self.assertTrue(p0050["discontinuity_detected"])
        self.assertIsNotNone(p0056["returns"]["5y"]["price_pct"])
        self.assertIsNotNone(p0056["returns"]["5y"]["total_return_pct"])

        ret_982 = next(x for x in tk["retirement_calculator"]["items"] if x["etf_id"] == "00982A")
        self.assertEqual(ret_982["dividend_data_status"], "ready")
        self.assertEqual(ret_982["distribution_events_365d"], 0)
        self.assertTrue(ret_982.get("trailing_cash_distribution_twd") == 0.0 or ret_982.get("has_trailing_distribution") is False)

        # Multi-year dividend history retained (>90d)
        self.assertTrue(any(x["ex_date"].startswith("2021-") for x in tk["dividend_calendar"]["items"] if x["etf_id"] == "0056"))

        # Active vs All top-holdings divergence on 2330
        c_act = next(x for x in top_active["items"] if x["stock_id"] == "2330")["etf_count"]
        c_all = next(x for x in top_all["items"] if x["stock_id"] == "2330")["etf_count"]
        self.assertEqual(c_act, meta["active_2330_count"])
        self.assertEqual(c_all, meta["total_2330_count"])

        # Full exit accounting on 8358 and 2603
        self.assertEqual(exp_8358["net_change_shares"], -190_000)
        self.assertEqual(exp_8358.get("exited_etf_count"), 2)
        self.assertEqual(exp_2603["net_change_shares"], -500_000)
        self.assertEqual(exp_2603.get("exited_etf_count"), 1)

    # 3. Null-cash dividend corruption isolates downgrade to affected ETF only
    def test_null_cash_dividend_corruption_isolates_downgrade_to_0056_only(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        null_db = self.tmp_dir / "null_iso.db"
        build_null_cash_dividend_etf_db(null_db)

        with open_db_session(null_db) as db:
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))

        perf = {x["etf_id"]: x for x in tk["performance"]["items"]}
        # 0056 has corrupt null-cash past row -> downgraded to price-only
        self.assertNotEqual(perf["0056"]["basis"], "cash_distribution_total_return")
        self.assertIsNone(perf["0056"]["returns"]["1y"]["total_return_pct"])
        # Sibling 00878 has intact dividend rows -> stays cash_distribution_total_return!
        self.assertEqual(perf["00878"]["basis"], "cash_distribution_total_return")
        self.assertIsNotNone(perf["00878"]["returns"]["1y"]["total_return_pct"])


if __name__ == "__main__":
    unittest.main()
