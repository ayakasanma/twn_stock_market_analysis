"""Tier 2 Boundary & Corner Cases — ETF Domain (ETF-F1..F7, incremental patch, staging guards).

Tests holiday gaps (9-day Lunar New Year), null-cash dividend corruption, 52+ ETF pagination
past legacy limit=50, similarity edge cases, full exit/insufficient-history/zero-holder
exposure states, unpriced holdings, fallback/symlink/identity patch guards, empty DBs,
and upstream staging rejection guards.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import eval_frontend_esm
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_etf_universe_db,
    build_lny_holiday_etf_db,
    build_null_cash_dividend_etf_db,
    build_unpriced_only_etf_db,
    initialize_db_file,
    open_db_session,
)
from tests_e2e.helpers.contracts import asgi_request_json, assert_all_finite


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, json_data: Any = None, text_data: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self._text = text_data
        self.content = text_data.encode("utf-8")
        self.encoding = "utf-8"

    @property
    def text(self) -> str:
        return self._text

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestT2EtfBoundaries(unittest.TestCase):
    """Boundary and negative test cases for ETF backend, refresh stage, and patcher."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2_etf_bnd_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. 9-day Lunar New Year holiday gap (10 cal days / 1 session) -> freshness == "recent" (NOT "stale"!)
    def test_lny_9day_holiday_gap_etf_recommendations_freshness_is_recent(self) -> None:
        from backend.services.etf_holdings_loader import etf_recommendations

        lny_db = self.tmp_dir / "lny.db"
        build_lny_holiday_etf_db(lny_db)
        with open_db_session(lny_db) as db:
            # Market is Mon 2026-02-23; holdings are Fri 2026-02-13 (10 calendar days, 1 trading session!)
            recs = etf_recommendations(db, as_of="2026-02-23")

        assert_all_finite(self, recs)
        item_981 = next(x for x in recs["items"] if x["etf_id"] == "00981A")
        self.assertEqual(item_981["as_of"], "2026-02-13")
        self.assertEqual(
            item_981["freshness"],
            "recent",
            f"ETF-F3 LNY boundary: 1 trading session lag across 9-day LNY holiday must be 'recent', not {item_981['freshness']!r}",
        )
        self.assertEqual(item_981.get("holding_lag_sessions"), 1)

    # 2. 9-day Lunar New Year holiday gap in refresh_etf_stage.py recent-disclosure gate
    def test_lny_9day_holiday_gap_refresh_etf_stage_recent_disclosure_gate(self) -> None:
        import scripts.refresh_etf_stage as stage_mod

        lny_db = self.tmp_dir / "lny_stage.db"
        build_lny_holiday_etf_db(lny_db)

        with open_db_session(lny_db) as db:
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
                report = stage_mod.run_refresh(passive_limit=30, max_workers=1, min_loaded_ratio=0.8)

        errors = report.get("errors") or []
        self.assertEqual(
            errors,
            [],
            f"ETF-F3 LNY boundary: refresh_etf_stage must pass with 1 trading session lag after 9-day LNY, got errors={errors}",
        )

    # 3. Null cash_distribution on past ex_date inside continuous range downgrades coverage_ready -> False
    def test_null_cash_past_dividend_downgrades_coverage_ready(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        null_db = self.tmp_dir / "null_cash.db"
        build_null_cash_dividend_etf_db(null_db)
        with open_db_session(null_db) as db:
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))

        p0056 = next(x for x in tk["performance"]["items"] if x["etf_id"] == "0056")
        self.assertNotEqual(
            p0056["basis"],
            "cash_distribution_total_return",
            f"ETF-F2 null-cash guard: past ex_date with cash_distribution=NULL must downgrade basis from total return, got {p0056['basis']!r}",
        )
        self.assertIsNone(
            p0056["returns"]["1y"]["total_return_pct"],
            "ETF-F2 null-cash guard: total_return_pct must be None when a past dividend in the range has cash_distribution=NULL",
        )

    # 4. 52+ tracked ETFs past legacy limit=50 cap (direct + ASGI limit=200)
    def test_52_tracked_etfs_not_truncated_at_legacy_limit_50(self) -> None:
        import backend.main as main_mod
        from backend.services.etf_holdings_loader import etf_recommendations

        db_path = self.tmp_dir / "etf_52.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=True)
        with open_db_session(db_path) as db:
            direct = etf_recommendations(db, as_of=ETF_AS_OF)

            def _override_db():
                yield db

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                status_default, body_default = asgi_request_json(main_mod.app, "GET", "/api/etf/recommendations")
                status_200, body_200 = asgi_request_json(main_mod.app, "GET", "/api/etf/recommendations", query_string="limit=200")
            finally:
                main_mod.app.dependency_overrides.clear()

        self.assertEqual(len(direct["items"]), 52)
        self.assertEqual(status_default, 200)
        self.assertEqual(len(body_default["items"]), 52, "Default API /api/etf/recommendations must return all 52 ETFs")
        self.assertEqual(status_200, 200, f"limit=200 must succeed (got {status_200}: {body_200})")
        self.assertEqual(len(body_200["items"]), 52)

    # 5. Similarity boundaries: A==B rejection, reversed symmetry, <60% low_weight_coverage, strict date-mismatch default
    def test_similarity_boundaries_self_pair_low_coverage_and_date_mismatch(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        db_path = self.tmp_dir / "etf_sim.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=False)
        with open_db_session(db_path) as db:
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))

        pairs = tk["similarity"]["pairs"]
        # No self-pairs A == B
        self.assertFalse(any(p["left_etf_id"] == p["right_etf_id"] for p in pairs))
        # 00999A has total weight 45% < 60% -> every pair involving 00999A must be "low_weight_coverage"!
        pairs_999 = [p for p in pairs if "00999A" in (p["left_etf_id"], p["right_etf_id"])]
        self.assertGreater(len(pairs_999), 0)
        for p in pairs_999:
            self.assertEqual(p["quality"], "low_weight_coverage")

        # Strict date-mismatch default in JS calculateHoldingSimilarity
        js = r"""
        import * as et from "./src/components/etf/etfToolModel.js";
        const r = et.calculateHoldingSimilarity(
          { etf_id: "0050", as_of: "2026-06-30", items: [{ stock_id: "2330", weight_pct: 70 }] },
          { etf_id: "0056", as_of: "2026-06-29", items: [{ stock_id: "2330", weight_pct: 70 }] }
        );
        console.log(JSON.stringify({ available: r.available, sameSelf: et.isSameEtfPair({ left_etf_id: "0050", right_etf_id: "0050" }, "0050", "0050") }));
        """
        js_res = eval_frontend_esm(self, js)
        self.assertFalse(js_res["available"], "calculateHoldingSimilarity must remain strict on date mismatch by default")
        self.assertFalse(js_res["sameSelf"])

    # 6. Exposure edge states: exited (2603), mixed (8358), single-snapshot insufficient_history (2882), zero-holder "none" (9991)
    def test_exposure_edge_states_exited_mixed_insufficient_and_none(self) -> None:
        from backend.services.etf_holdings_loader import stock_etf_exposure

        db_path = self.tmp_dir / "etf_exp.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=False)
        with open_db_session(db_path) as db:
            e_exited = stock_etf_exposure(db, "2603")
            e_mixed = stock_etf_exposure(db, "8358")
            e_single = stock_etf_exposure(db, "2882")
            e_none = stock_etf_exposure(db, "9991")

        self.assertEqual(e_exited["holder_count"], 0)
        self.assertEqual(e_exited.get("exited_etf_count"), 1)
        self.assertEqual(e_exited["net_change_shares"], -500_000)

        self.assertEqual(e_mixed["buying_etf_count"], 1)
        self.assertEqual(e_mixed["selling_etf_count"], 2)
        self.assertEqual(e_mixed["net_change_shares"], -190_000)

        self.assertEqual(e_single["signal"], "insufficient_history")
        self.assertIsNone(e_single["net_change_shares"])

        self.assertEqual(e_none["holder_count"], 0)
        self.assertEqual(e_none.get("exited_etf_count"), 0)
        self.assertEqual(e_none.get("recent_exits"), [])
        self.assertEqual(e_none["signal"], "none")
        self.assertEqual(e_none["net_change_shares"], 0)

    # 7. Unpriced changed holding (1998): diff net_buy_value is None & stock_flow_ranking retains 1998!
    def test_unpriced_changed_holding_diff_none_and_flow_ranking_retains_share_change(self) -> None:
        from backend.services.etf_holdings_loader import etf_holdings_diff, stock_flow_ranking

        db_path = self.tmp_dir / "unpriced.db"
        build_unpriced_only_etf_db(db_path)
        with open_db_session(db_path) as db:
            diff = etf_holdings_diff(db, "00988A")
            flow = stock_flow_ranking(db, days=1, only_active=True)

        self.assertEqual(diff["changed_count"], 1)
        self.assertIsNone(
            diff["net_buy_value"],
            f"ETF-F7: etf_holdings_diff net_buy_value must be None (not 0) when changed_count > 0 but zero changed rows have prices; got {diff['net_buy_value']!r}",
        )
        buy_ids = {x["stock_id"] for x in flow["buys"]}
        self.assertIn(
            "1998",
            buy_ids,
            f"ETF-F7: stock_flow_ranking must retain unpriced stock 1998 with total_change_shares=+50000; buys={flow['buys']}",
        )

    # 8. Incremental ETF patch guards: fallback untouched, canonical filename / symlink / identity mismatch rejected
    def test_patch_stock_etf_exposure_fallback_preserved_and_tamper_rejected(self) -> None:
        from scripts.export_incremental_static import patch_stock_etf_exposure

        db_path = self.tmp_dir / "patch_bnd.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=False)
        static_dir = self.tmp_dir / "static-api"
        static_dir.mkdir(parents=True)

        fallback_file = static_dir / "api_stocks_8358_analysis.json"
        original_fallback = {"stock_id": "8358", "as_of": "2026-06-28", "etf": {"sentinel": "keep_me"}}
        fallback_file.write_text(json.dumps(original_fallback), encoding="utf-8")
        computed_file = static_dir / "api_stocks_2603_analysis.json"
        computed_file.write_text(
            json.dumps({"stock_id": "2603", "as_of": "2026-06-30", "valuation": {"keep": 1}, "etf": {"stale": True}}),
            encoding="utf-8",
        )
        manifest = {
            "urls": [
                {"url": "/api/stocks/8358/analysis", "file": "api_stocks_8358_analysis.json", "source": "fallback"},
                {"url": "/api/stocks/2603/analysis", "file": "api_stocks_2603_analysis.json", "source": "computed"},
            ]
        }

        with open_db_session(db_path) as db:
            patch_stock_etf_exposure(db, static_dir, manifest)

            # Fallback file MUST remain untouched and source must remain 'fallback'
            self.assertEqual(json.loads(fallback_file.read_text(encoding="utf-8")), original_fallback)
            self.assertEqual(manifest["urls"][0]["source"], "fallback")
            # Computed 2603 preserves non-ETF fields and gets refreshed exited exposure
            patched_2603 = json.loads(computed_file.read_text(encoding="utf-8"))
            self.assertEqual(patched_2603["valuation"], {"keep": 1})
            self.assertEqual(patched_2603["as_of"], "2026-06-30")

            # Negative 1: Non-canonical filename rejected
            bad_manifest_name = {
                "urls": [{"url": "/api/stocks/2603/analysis", "file": "weird.json", "source": "computed"}]
            }
            with self.assertRaises(RuntimeError):
                patch_stock_etf_exposure(db, static_dir, bad_manifest_name)

            # Negative 2: Identity mismatch inside JSON rejected
            bad_id_file = static_dir / "api_stocks_2330_analysis.json"
            bad_id_file.write_text(json.dumps({"stock_id": "9999", "as_of": "2026-06-30"}), encoding="utf-8")
            bad_manifest_id = {
                "urls": [{"url": "/api/stocks/2330/analysis", "file": "api_stocks_2330_analysis.json", "source": "computed"}]
            }
            with self.assertRaises(RuntimeError):
                patch_stock_etf_exposure(db, static_dir, bad_manifest_id)

            # Negative 3: Symlinked analysis JSON rejected
            outside = self.tmp_dir / "outside.json"
            outside.write_text(json.dumps({"stock_id": "2317", "as_of": "2026-06-30"}), encoding="utf-8")
            sym_file = static_dir / "api_stocks_2317_analysis.json"
            os.symlink(outside, sym_file)
            bad_manifest_sym = {
                "urls": [{"url": "/api/stocks/2317/analysis", "file": "api_stocks_2317_analysis.json", "source": "computed"}]
            }
            with self.assertRaises(RuntimeError):
                patch_stock_etf_exposure(db, static_dir, bad_manifest_sym)

    # 9. Empty DB graceful unavailability & invalid date in etf_holdings_diff
    def test_empty_db_toolkit_unavailable_and_invalid_diff_date(self) -> None:
        from backend.services.etf_holdings_loader import etf_holdings_diff
        from backend.services.etf_toolkit import etf_toolkit_payload

        empty_db = self.tmp_dir / "empty.db"
        initialize_db_file(empty_db)
        with open_db_session(empty_db) as db:
            tk = etf_toolkit_payload(db)
            diff_empty = etf_holdings_diff(db, "0050", as_of="not-a-date")

        self.assertEqual(tk["availability"]["performance"], "unavailable")
        self.assertEqual(tk["availability"]["dividend_calendar"], "unavailable")
        self.assertEqual(tk["availability"]["retirement_calculator"], "unavailable")
        self.assertEqual(diff_empty["items"], [])

    # 10. Upstream staging rejection guards: load_etf_list <100 rows & load_etf_dividend_calendar <500 rows/unknown ID/conflict
    def test_upstream_staging_rejection_guards_preserve_existing_cache(self) -> None:
        from backend.services.etf_holdings_loader import load_etf_list
        from backend.services.etf_toolkit import load_etf_dividend_calendar

        db_path = self.tmp_dir / "staging.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=False)

        with open_db_session(db_path) as db:
            before_etf_cnt = int(db.execute(text("SELECT COUNT(*) FROM etf_basic")).scalar() or 0)
            before_div_cnt = int(db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar() or 0)

            # Truncated <100 rows ETF master must raise ValueError and preserve all 56 existing rows
            short_payload = [{"基金代號": "0050", "基金簡稱": "元大台灣50", "基金類型": "國內成分證券指數股票型基金"}] * 5
            with patch("requests.sessions.Session.request", lambda *_a, **_k: _FakeResponse(json_data=short_payload)):
                with self.assertRaises(ValueError):
                    load_etf_list(db)
            self.assertEqual(int(db.execute(text("SELECT COUNT(*) FROM etf_basic")).scalar() or 0), before_etf_cnt)

            # Truncated <500 rows dividend HTML must raise and preserve existing dividend calendar
            tiny_div_html = (
                "<html><body><table id='myTable'><tbody>"
                "<tr><td>0050</td><td>元大台灣50</td><td>115年07月22日</td><td>115年07月27日</td><td>115年08月15日</td><td>0.50</td></tr>"
                "</tbody></table></body></html>"
            )
            with (
                patch("requests.sessions.Session.request", lambda *_a, **_k: _FakeResponse(text_data=tiny_div_html)),
                patch("time.sleep", lambda *_a, **_k: None),
            ):
                with self.assertRaises((ValueError, RuntimeError)):
                    load_etf_dividend_calendar(db, max_fetch_attempts=1, retry_backoff_seconds=0.0)
            self.assertEqual(int(db.execute(text("SELECT COUNT(*) FROM etf_dividend_calendar")).scalar() or 0), before_div_cnt)

    # 11. Zero-coverage ETF (00997A): bullish_weight_pct=None, weighted_return_20d_pct=None, no bogus "0%" reason string
    def test_zero_coverage_etf_returns_none_and_no_zero_percent_reason(self) -> None:
        from backend.services.etf_holdings_loader import etf_recommendations

        db_path = self.tmp_dir / "zero_cov.db"
        build_etf_universe_db(db_path, include_strategy_snapshot=False)
        with open_db_session(db_path) as db:
            recs = etf_recommendations(
                db,
                strategy_decisions={"2330": {"market_view": {"stance": "bullish", "score": 25.0}}},
                as_of=ETF_AS_OF,
            )

        item_997 = next(x for x in recs["items"] if x["etf_id"] == "00997A")
        self.assertIsNone(item_997["bullish_weight_pct"])
        self.assertIsNone(item_997["weighted_return_20d_pct"])
        joined_reasons = " ".join(str(r) for r in item_997.get("reasons") or [])
        self.assertNotRegex(
            joined_reasons,
            r"(?:偏多權重|加權報酬|動能)\s*[+-]?0(?:\.0+)?%",
            f"ETF-F3: Zero-coverage ETF must not claim bogus 0%/0.0% breadth or momentum in reasons: {item_997.get('reasons')}",
        )


if __name__ == "__main__":
    unittest.main()
