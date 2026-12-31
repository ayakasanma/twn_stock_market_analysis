"""Tier 1 Feature Coverage — ETF Data Accuracy & Backend Contracts (ETF-F2..F7, ETF-F16).

Tests genuine backend services and FastAPI ASGI endpoints against isolated synthetic
SQLite universes (56 ETFs -> 52 tracked + 4 excluded; realistic ~243 TWSE sessions/yr).
Never mutates repository `chip_strategy.db` or makes external network calls.
"""
from __future__ import annotations

import math
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_etf_universe_db,
    initialize_db_file,
    open_db_session,
)
from tests_e2e.helpers.contracts import (
    asgi_request_json,
    assert_all_finite,
)


class _FakeHttpResponse:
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


class TestT1EtfAccuracy(unittest.TestCase):
    """Feature coverage for ETF-F2, ETF-F3, ETF-F4, ETF-F5, ETF-F6, ETF-F7, ETF-F16."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t1_etf_acc_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "etf_universe.db"
        self.meta = build_etf_universe_db(self.db_path, include_strategy_snapshot=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Baseline ETF Guardrails (split discontinuity, YTD prior-year close, 3y retirement gate, persistence_contract)
    def test_baseline_etf_invariants_split_ytd_retirement_and_persistence(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload
        from scripts.refresh_etf_stage import persistence_contract

        with open_db_session(self.db_path) as db:
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))

        assert_all_finite(self, tk)
        self.assertEqual(tk["version"], 1)
        avail = tk["availability"]
        for key in ("performance", "similarity", "dividend_calendar", "retirement_calculator"):
            self.assertEqual(avail[key], "ready", f"Expected toolkit availability.{key} == 'ready'")
        self.assertGreaterEqual(avail["performance_current_ratio"], 0.90)
        self.assertEqual(avail["dividend_covered_etf_count"], avail["dividend_tracked_etf_count"])

        perf_by_id = {item["etf_id"]: item for item in tk["performance"]["items"]}
        p0050 = perf_by_id["0050"]
        self.assertTrue(p0050["discontinuity_detected"], "0050 1:4 split (>35%) must trigger discontinuity_detected")
        self.assertEqual(p0050["continuity_start"], self.meta["split_date"])
        self.assertIsNotNone(p0050["returns"]["ytd"]["price_pct"], "0050 YTD after 2025-06-18 split must be computed")
        self.assertIsNone(p0050["returns"]["3y"]["price_pct"], "0050 3y crosses split discontinuity and must stay None")
        self.assertIsNone(p0050["returns"]["5y"]["price_pct"], "0050 5y crosses split discontinuity and must stay None")

        ret_by_id = {item["etf_id"]: item for item in tk["retirement_calculator"]["items"]}
        self.assertTrue(ret_by_id["0056"]["auto_fill_return"], "0056 (>= 3y continuous) must allow auto_fill_return")
        self.assertFalse(ret_by_id["0050"]["auto_fill_return"], "0050 (< 3y continuous post-split) must block auto_fill_return")

        # persistence_contract 3 outcomes
        self.assertEqual(
            persistence_contract(errors=[], holdings_ok=True, dividend_ok=True, price_ok=True, target_rows_committed=52)["persistence_class"],
            "publishable",
        )
        self.assertEqual(
            persistence_contract(errors=["price stale"], holdings_ok=True, dividend_ok=True, price_ok=False, target_rows_committed=10)["persistence_class"],
            "cacheable_partial",
        )
        self.assertEqual(
            persistence_contract(errors=["price stale"], holdings_ok=True, dividend_ok=True, price_ok=False, target_rows_committed=0)["persistence_class"],
            "reject",
        )

    # 2. ETF-F2: Calendar-anchored 5y return on realistic ~243-session/yr TWSE series
    def test_etf_f2_calendar_anchored_5y_returns_on_twse_session_count(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        with open_db_session(self.db_path) as db:
            # Verify 0056 actually has realistic TWSE session count (< 1260 sessions inside trailing 5 years)
            sessions_5y = int(
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM kline_technical "
                        "WHERE stock_id='0056' AND date >= '2021-06-30' AND date <= '2026-06-30'"
                    )
                ).scalar()
                or 0
            )
            self.assertGreater(sessions_5y, 1150)
            self.assertLess(sessions_5y, 1260, "Synthetic TWSE 5y calendar must have < 1260 sessions")
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF), max_years=5)

        assert_all_finite(self, tk)
        p0056 = next(x for x in tk["performance"]["items"] if x["etf_id"] == "0056")
        for horizon in ("1m", "3m", "6m", "1y", "3y", "5y", "ytd"):
            entry = p0056["returns"].get(horizon)
            self.assertIsNotNone(entry, f"0056 missing returns.{horizon}")
            self.assertIsNotNone(
                entry["price_pct"],
                f"ETF-F2: 0056 returns.{horizon}.price_pct must be computed via calendar-anchored lookback (not None)",
            )
            self.assertIsNotNone(
                entry["total_return_pct"],
                f"ETF-F2: 0056 returns.{horizon}.total_return_pct must be computed when dividends covered",
            )
            self.assertGreaterEqual(
                entry["total_return_pct"],
                entry["price_pct"],
                f"0056 total_return_pct must exceed price_pct for positive dividend horizon {horizon}",
            )
        # 5y total return must substantially exceed 3y total return on smooth upward price + quarterly dividends
        self.assertGreater(p0056["returns"]["5y"]["price_pct"], p0056["returns"]["3y"]["price_pct"])
        self.assertGreater(p0056["returns"]["5y"]["total_return_pct"], p0056["returns"]["5y"]["price_pct"] + 15.0)

    # 3. ETF-F3: Exact 5-component score_breakdown, default uncapped limit (52 ETFs), trading-session lag, null zero-coverage
    def test_etf_f3_recommendations_score_breakdown_uncapped_and_null_coverage(self) -> None:
        from backend.services.etf_holdings_loader import etf_recommendations

        strategy_decisions = {
            "2330": {"market_view": {"stance": "bullish", "score": 40.0}},
            "8358": {"market_view": {"stance": "bullish", "score": 30.0}},
            "2317": {"market_view": {"stance": "bullish", "score": 20.0}},
            "2454": {"market_view": {"stance": "bullish", "score": 10.0}},
            "2382": {"market_view": {"stance": "bullish", "score": 15.0}},
            "2881": {"market_view": {"stance": "bearish", "score": -10.0}},
            # Deliberately omit 1999 (held exclusively by 00997A) so 00997A has 0% coverage!
        }

        with open_db_session(self.db_path) as db:
            res = etf_recommendations(
                db,
                strategy_decisions=strategy_decisions,
                strategy_as_of=ETF_AS_OF,
                as_of=ETF_AS_OF,
            )

        assert_all_finite(self, res)
        # Default limit must return all 52 tracked ETFs (not truncated at 50!)
        self.assertEqual(
            len(res["items"]),
            52,
            f"ETF-F3: default etf_recommendations() must return all 52 tracked ETFs, got {len(res['items'])}",
        )

        by_id = {x["etf_id"]: x for x in res["items"]}
        item_981 = by_id["00981A"]
        self.assertIn("score_breakdown", item_981, "ETF-F3: recommendation item must include score_breakdown")
        bd = item_981["score_breakdown"]
        self.assertIsInstance(bd, dict)
        expected_weights = {
            "view": 0.35,
            "momentum": 0.25,
            "breadth": 0.15,
            "diversification": 0.15,
            "freshness": 0.10,
        }
        for comp, exp_w in expected_weights.items():
            self.assertIn(comp, bd, f"score_breakdown missing component '{comp}'")
            self.assertIn("score", bd[comp])
            self.assertIn("weight", bd[comp])
            self.assertAlmostEqual(
                float(bd[comp]["weight"]),
                exp_w,
                places=4,
                msg=f"ETF-F3: score_breakdown[{comp!r}].weight must be {exp_w}, got {bd[comp]['weight']}",
            )
            self.assertIsInstance(
                bd[comp].get("available"),
                bool,
                f"ETF-F3: score_breakdown[{comp!r}].available must be bool, got {bd[comp].get('available')!r}",
            )
            self.assertTrue(bd[comp]["available"], f"ETF-F3: 00981A {comp}.available must be True")
        self.assertIn("bearish_penalty", bd)
        self.assertIn("total", bd)
        # Verify closed-form weighted sum matches reported total and item.score
        weighted_sum = sum(
            float(bd[c]["score"]) * float(bd[c]["weight"])
            for c in ("view", "momentum", "breadth", "diversification", "freshness")
        ) - float(bd["bearish_penalty"])
        self.assertAlmostEqual(float(bd["total"]), weighted_sum, delta=0.25)
        self.assertAlmostEqual(float(item_981["score"]), float(bd["total"]), delta=0.25)

        # Trading-session freshness lag metadata
        self.assertIn("holding_lag_sessions", item_981, "ETF-F3: holding_lag_sessions must be emitted")
        self.assertEqual(item_981["holding_lag_sessions"], 0)
        self.assertEqual(item_981["freshness"], "current")
        # Staggered passive ETF (06-29 vs 06-30) -> lag_sessions == 1, freshness == "recent"
        item_878 = by_id["00878"]
        self.assertEqual(item_878.get("holding_lag_sessions"), 1)
        self.assertEqual(item_878["freshness"], "recent")

        # Zero-coverage ETF 00997A (holds only 1999: 0% strategy, 0% momentum) -> None, NOT 0.0!
        item_997 = by_id["00997A"]
        self.assertEqual(item_997["strategy_coverage_pct"], 0.0)
        self.assertEqual(item_997["momentum_coverage_pct"], 0.0)
        self.assertIsNone(
            item_997["bullish_weight_pct"],
            "ETF-F3: bullish_weight_pct must be None (not 0.0) when strategy_coverage_pct == 0",
        )
        self.assertIsNone(
            item_997["weighted_return_20d_pct"],
            "ETF-F3: weighted_return_20d_pct must be None (not 0.0) when momentum_coverage_pct == 0",
        )
        bd_997 = item_997["score_breakdown"]
        self.assertFalse(
            bd_997["view"]["available"],
            "ETF-F3: 00997A view.available must be False on 0% strategy coverage",
        )
        self.assertFalse(
            bd_997["momentum"]["available"],
            "ETF-F3: 00997A momentum.available must be False on 0% momentum coverage",
        )
        self.assertFalse(
            bd_997["breadth"]["available"],
            "ETF-F3: 00997A breadth.available must be False on 0% strategy coverage",
        )

    # 4. ETF-F4: Per-stock exposure recent_exits, full liquidation accounting & None on insufficient_history
    def test_etf_f4_stock_etf_exposure_recent_exits_and_insufficient_history(self) -> None:
        from backend.services.etf_holdings_loader import stock_etf_exposure

        with open_db_session(self.db_path) as db:
            exp_8358 = stock_etf_exposure(db, "8358")
            exp_2603 = stock_etf_exposure(db, "2603")
            exp_2882 = stock_etf_exposure(db, "2882")

        assert_all_finite(self, {"8358": exp_8358, "2603": exp_2603, "2882": exp_2882})

        # 8358: 00981A bought +10,000; 00982A exited -120,000; 00983A exited -80,000 -> net -190,000!
        self.assertIn("recent_exits", exp_8358, "ETF-F4: stock_etf_exposure must emit recent_exits")
        self.assertIn("exited_etf_count", exp_8358, "ETF-F4: stock_etf_exposure must emit exited_etf_count")
        self.assertEqual(exp_8358["exited_etf_count"], 2)
        exit_ids_8358 = {r["etf_id"] for r in exp_8358["recent_exits"]}
        self.assertEqual(exit_ids_8358, {"00982A", "00983A"})
        self.assertEqual(exp_8358["buying_etf_count"], 1)
        self.assertEqual(exp_8358["selling_etf_count"], 2)
        self.assertEqual(exp_8358["net_change_shares"], -190_000)
        self.assertEqual(exp_8358["signal"], "net_outflow")

        # 2603: completely exited by 00981A (-500,000 shares), 0 current holders
        self.assertEqual(exp_2603["holder_count"], 0)
        self.assertEqual(exp_2603.get("exited_etf_count"), 1)
        self.assertEqual(len(exp_2603.get("recent_exits", [])), 1)
        self.assertEqual(exp_2603["recent_exits"][0]["etf_id"], "00981A")
        self.assertEqual(exp_2603["recent_exits"][0]["change_shares"], -500_000)
        self.assertEqual(exp_2603["selling_etf_count"], 1)
        self.assertEqual(exp_2603["net_change_shares"], -500_000)
        self.assertEqual(exp_2603["signal"], "net_outflow")

        # 2882: held exclusively by single-snapshot ETF 00998A -> insufficient_history & net_change_shares is None!
        self.assertEqual(exp_2882["holder_count"], 1)
        self.assertEqual(exp_2882["signal"], "insufficient_history")
        self.assertIsNone(
            exp_2882["net_change_shares"],
            "ETF-F4: net_change_shares must be None (not 0) on insufficient_history",
        )

    # 5. ETF-F5: Full multi-year dividend calendar history (>90d retained) & verified 0-dividend distinction
    def test_etf_f5_multi_year_dividend_history_and_verified_zero_dividend(self) -> None:
        from backend.services.etf_toolkit import etf_toolkit_payload

        with open_db_session(self.db_path) as db:
            tk = etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))

        assert_all_finite(self, tk)
        cal_items = tk["dividend_calendar"]["items"]
        ex_dates_0056 = sorted(x["ex_date"] for x in cal_items if x["etf_id"] == "0056")
        # Must NOT truncate at as_of - 90d (2026-04-01); 2021..2025 history must be preserved!
        self.assertTrue(
            any(d.startswith("2021-") for d in ex_dates_0056),
            f"ETF-F5: dividend_calendar.items must retain full multi-year history (>90d), got earliest={ex_dates_0056[:3]}",
        )
        self.assertIn("2026-07-20", ex_dates_0056, "Upcoming dividend after as_of must be included")

        # Verified 0-dividend ETF 00982A must be explicitly distinguishable from missing coverage!
        ret_982 = next(x for x in tk["retirement_calculator"]["items"] if x["etf_id"] == "00982A")
        self.assertEqual(ret_982["dividend_data_status"], "ready")
        self.assertEqual(ret_982["distribution_events_365d"], 0)
        self.assertTrue(
            ret_982.get("trailing_cash_distribution_twd") == 0.0
            or ret_982.get("has_trailing_distribution") is False,
            f"ETF-F5: verified 0-dividend 00982A must expose trailing_cash_distribution_twd == 0.0 or has_trailing_distribution == False; got {ret_982}",
        )

    # 6. ETF-F6: Tracked universe hygiene (excludes 00952/00953) & data_status per-ETF max date
    def test_etf_f6_tracked_universe_hygiene_and_per_etf_max_date_coverage(self) -> None:
        from backend.services.data_status import stock_data_coverage
        from backend.services.etf_holdings_loader import (
            daily_etf_changes,
            etf_overview,
            etf_recommendations,
            etf_top_holdings_ranking,
        )

        with open_db_session(self.db_path) as db:
            ov = etf_overview(db)
            recs = etf_recommendations(db, as_of=ETF_AS_OF)
            dc = daily_etf_changes(db, only_active=False)
            top_active = etf_top_holdings_ranking(db, only_active=True)
            top_all = etf_top_holdings_ranking(db, only_active=False)
            cov = stock_data_coverage(db, q="2330", limit=20)

        ov_ids = {x["etf_id"] for x in ov}
        rec_ids = {x["etf_id"] for x in recs["items"]}
        dc_ids = {x["etf_id"] for x in dc["items"]}
        for excluded in ("00952", "00953", "00631L", "00757"):
            self.assertNotIn(excluded, ov_ids, f"ETF-F6: untracked {excluded} leaked into etf_overview")
            self.assertNotIn(excluded, rec_ids, f"ETF-F6: untracked {excluded} leaked into etf_recommendations")
            self.assertNotIn(excluded, dc_ids, f"ETF-F6: untracked {excluded} leaked into daily_etf_changes")

        # Active vs All top-holdings counts for 2330 must differ (staggered passive ETFs included in only_active=False)
        row_2330_act = next(x for x in top_active["items"] if x["stock_id"] == "2330")
        row_2330_all = next(x for x in top_all["items"] if x["stock_id"] == "2330")
        self.assertEqual(row_2330_act["etf_count"], self.meta["active_2330_count"])
        self.assertGreater(row_2330_all["etf_count"], row_2330_act["etf_count"])
        self.assertEqual(row_2330_all["etf_count"], self.meta["total_2330_count"])

        # data_status.stock_data_coverage must count per-ETF max date (all 35 ETFs holding 2330, not just 06-30's 12!)
        cov_2330 = next(x for x in cov["items"] if x["stock_id"] == "2330")
        self.assertGreaterEqual(
            int(cov_2330["etf_holder_count"]),
            self.meta["total_2330_count"],
            f"ETF-F6: stock_data_coverage must use per-ETF max date (expected >= {self.meta['total_2330_count']}, got {cov_2330['etf_holder_count']})",
        )

    # 7. ETF-F7 (Part A): 3-char issuer parsing in load_etf_list & expanded _ETF_THEME_RULES
    def test_etf_f7_three_char_issuers_and_expanded_theme_rules(self) -> None:
        from backend.services.etf_holdings_loader import etf_recommendations, load_etf_list

        # Build 105-row mock TWSE t187ap47_L payload including 3-char issuers
        payload = [
            {"基金代號": "00982A", "基金簡稱": "主動保德信科技成長", "基金中文名稱": "保德信基金", "基金類型": "國內成分證券指數股票型基金（主動式）", "是否包含國外成分股": "否", "上市日期": "1140102", "發行單位數/轉換數": "500,000,000"},
            {"基金代號": "00983A", "基金簡稱": "主動貝萊德台灣精選", "基金中文名稱": "貝萊德基金", "基金類型": "國內成分證券指數股票型基金（主動式）", "是否包含國外成分股": "否", "上市日期": "1140102", "發行單位數/轉換數": "500,000,000"},
            {"基金代號": "00984A", "基金簡稱": "主動路博邁AI趨勢", "基金中文名稱": "路博邁基金", "基金類型": "國內成分證券指數股票型基金（主動式）", "是否包含國外成分股": "否", "上市日期": "1140102", "發行單位數/轉換數": "500,000,000"},
            {"基金代號": "00985A", "基金簡稱": "主動施羅德台灣樂活", "基金中文名稱": "施羅德基金", "基金類型": "國內成分證券指數股票型基金（主動式）", "是否包含國外成分股": "否", "上市日期": "1140102", "發行單位數/轉換數": "500,000,000"},
        ]
        for idx in range(105):
            payload.append(
                {
                    "基金代號": f"00{700 + idx:03d}",
                    "基金簡稱": f"元大測試{idx:03d}",
                    "基金中文名稱": f"元大測試基金{idx:03d}",
                    "基金類型": "國內成分證券指數股票型基金",
                    "是否包含國外成分股": "否",
                    "上市日期": "1100104",
                    "發行單位數/轉換數": "100,000,000",
                }
            )

        def fake_request(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeHttpResponse:
            return _FakeHttpResponse(status_code=200, json_data=payload)

        fresh_db = self.tmp_dir / "issuers.db"
        initialize_db_file(fresh_db)
        with patch("requests.sessions.Session.request", fake_request):
            with open_db_session(fresh_db) as db:
                load_etf_list(db)
                rows = dict(
                    db.execute(
                        text("SELECT etf_id, issuer FROM etf_basic WHERE etf_id IN ('00982A','00983A','00984A','00985A')")
                    ).fetchall()
                )
        self.assertEqual(rows["00982A"], "保德信", f"ETF-F7: expected 3-char issuer 保德信, got {rows['00982A']!r}")
        self.assertEqual(rows["00983A"], "貝萊德", f"ETF-F7: expected 3-char issuer 貝萊德, got {rows['00983A']!r}")
        self.assertEqual(rows["00984A"], "路博邁", f"ETF-F7: expected 3-char issuer 路博邁, got {rows['00984A']!r}")
        self.assertEqual(rows["00985A"], "施羅德", f"ETF-F7: expected 3-char issuer 施羅德, got {rows['00985A']!r}")

        # Expanded _ETF_THEME_RULES on main DB: 006208 (台50), 00929 (優息), 00918 (填息), 0051 (中型100)
        with open_db_session(self.db_path) as db:
            recs = etf_recommendations(db, as_of=ETF_AS_OF)
        by_id = {x["etf_id"]: x for x in recs["items"]}
        self.assertEqual(by_id["006208"]["theme"], "台灣大型權值", f"ETF-F7: 富邦台50 misclassified as {by_id['006208']['theme']!r}")
        self.assertEqual(by_id["00918"]["theme"], "高股息", f"ETF-F7: 大華優利高填息30 misclassified as {by_id['00918']['theme']!r}")
        self.assertNotEqual(by_id["0051"]["theme"], "台股綜合", "ETF-F7: 元大中型100 must match expanded theme rules, not fallback 台股綜合")

    # 8. ETF-F7 (Part B): holdings_diff weight tie-break, daily_etf_changes max(as_of), suspended stock recency floor, load_etf_holdings retry & stale cleanup
    def test_etf_f7_diff_tiebreak_daily_as_of_suspended_floor_and_stale_cleanup(self) -> None:
        from backend.services.etf_holdings_loader import (
            daily_etf_changes,
            etf_holdings_diff,
            etf_recommendations,
            load_etf_holdings,
        )

        with open_db_session(self.db_path) as db:
            # 00986A unchanged holdings have change_value == 0: weights are 2454 (25%) > 2317 (15%) > 2382 (10%)
            diff_986 = etf_holdings_diff(db, "00986A")
            unchanged_ids = [x["stock_id"] for x in diff_986["items"] if x["status"] == "unchanged"]
            self.assertEqual(
                unchanged_ids,
                ["2454", "2317", "2382"],
                f"ETF-F7: etf_holdings_diff must tie-break equal change_value by -cur_weight_pct (got {unchanged_ids})",
            )

            # daily_etf_changes across mixed 06-29 passive & 06-30 active must report as_of == max == 2026-06-30
            dc = daily_etf_changes(db, only_active=False)
            self.assertEqual(
                dc["as_of"],
                ETF_AS_OF,
                f"ETF-F7: daily_etf_changes must report max(as_of)={ETF_AS_OF}, not first alphabetical ETF ({dc['as_of']})",
            )

            # Suspended stock 1997 (last K-line 90d before as_of) must NOT contribute momentum to 00987A (60% 1997 + 30% 2330)
            recs = etf_recommendations(db, as_of=ETF_AS_OF)
            item_987 = next(x for x in recs["items"] if x["etf_id"] == "00987A")
            # Total disclosed weight is 90% (60% 1997 + 30% 2330); excluding 1997 leaves <= 35% momentum coverage!
            self.assertLess(
                float(item_987["momentum_coverage_pct"]),
                50.0,
                f"ETF-F7: suspended stock 1997 (90d stale) must be excluded from returns_20d (got momentum_coverage_pct={item_987['momentum_coverage_pct']})",
            )

        # load_etf_holdings: bounded retry on transient error + same-date stale holding cleanup
        calls = {"n": 0}
        revised_html = (
            "<html><body>資料日期：2026/06/30<table>"
            "<tr><td><a href='#'>台積電(2330.TW)</a></td><td>50.0</td><td>1,000,000</td></tr>"
            "</table></body></html>"
        )

        import requests

        def fake_moneydj(self_sess: Any, method: str, url: str, **kwargs: Any) -> _FakeHttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.exceptions.ConnectionError("transient timeout")
            return _FakeHttpResponse(status_code=200, text_data=revised_html)

        with patch("requests.sessions.Session.request", fake_moneydj), patch("time.sleep", lambda *_a, **_k: None):
            with open_db_session(self.db_path) as db:
                # 00981A already has 5 holdings on 2026-06-30; revised snapshot has ONLY 2330!
                res = load_etf_holdings(db, etf_ids=["00981A"], max_workers=1)
                remaining = [
                    r[0]
                    for r in db.execute(
                        text("SELECT stock_id FROM etf_holdings WHERE etf_id='00981A' AND date='2026-06-30' ORDER BY stock_id")
                    ).fetchall()
                ]
        self.assertGreaterEqual(calls["n"], 2, "ETF-F7: load_etf_holdings must retry transient HTTP failure")
        self.assertEqual(res["etf_loaded"], 1, f"ETF-F7: load_etf_holdings retry should succeed, got {res}")
        self.assertEqual(
            remaining,
            ["2330"],
            f"ETF-F7: same-date reload must prune removed stocks from revised snapshot, found {remaining}",
        )

    # 9. ETF-F3 API contract: GET /api/etf/recommendations?limit=200 succeeds (not HTTP 422 le=100!)
    def test_etf_f3_api_recommendations_accepts_limit_200(self) -> None:
        import backend.main as main_mod

        with open_db_session(self.db_path) as db:
            def _override_db():
                yield db

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                status, payload = asgi_request_json(
                    main_mod.app, "GET", "/api/etf/recommendations", query_string="limit=200"
                )
            finally:
                main_mod.app.dependency_overrides.clear()

        self.assertEqual(status, 200, f"ETF-F3: GET /api/etf/recommendations?limit=200 must return 200, got {status}: {payload}")
        self.assertEqual(len(payload["items"]), 52)
        self.assertIn("score_breakdown", payload["items"][0])

    # 10. ETF-F16: Local backend ETF refresh job invokes price + dividend refresh alongside holdings
    def test_etf_f16_local_etf_refresh_includes_price_and_dividend_sync(self) -> None:
        from contextlib import ExitStack
        import time
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        import backend.database as db_mod
        import backend.main as main_mod
        import backend.services.etf_holdings_loader as loader_mod
        import backend.services.etf_toolkit as toolkit_mod

        invoked = {"price": 0, "dividend": 0}
        probe_log: list[dict[str, Any]] = []

        def fake_price(*args: Any, **kwargs: Any) -> dict[str, Any]:
            invoked["price"] += 1
            return {"status": "success", "coverage_ok": True, "rows_upserted": 10}

        def fake_div(*args: Any, **kwargs: Any) -> dict[str, Any]:
            invoked["dividend"] += 1
            return {"status": "success", "rows_loaded": 20, "covered_etfs": 52, "tracked_etfs": 52}

        def block_live_http(self_sess: Any, method: str, url: str, **kwargs: Any) -> Any:
            raise AssertionError(f"ETF-F16 test blocked unexpected live HTTP request: {method} {url}")

        iso_engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        IsoSessionLocal = sessionmaker(bind=iso_engine, autoflush=False, autocommit=False)

        def _override_db():
            sess = IsoSessionLocal()
            try:
                yield sess
            finally:
                sess.close()

        def _poll_job_to_terminal(job_id: str, timeout_sec: float = 10.0) -> dict[str, Any]:
            deadline = time.monotonic() + timeout_sec
            last_job: dict[str, Any] = {}
            while time.monotonic() < deadline:
                jst, jbody = asgi_request_json(main_mod.app, "GET", f"/api/jobs/{job_id}")
                if jst == 200 and isinstance(jbody, dict):
                    last_job = jbody
                    if str(jbody.get("status") or "").lower() in {"completed", "done", "failed"}:
                        return last_job
                time.sleep(0.05)
            self.fail(
                f"ETF-F16: Background job {job_id} did not reach terminal state within {timeout_sec}s: {last_job}"
            )

        with ExitStack() as stack:
            # LIFO order: iso_engine.dispose runs LAST (after jobs finish & mocks unwrap).
            stack.callback(iso_engine.dispose)
            stack.enter_context(patch.object(db_mod, "SessionLocal", IsoSessionLocal))
            if hasattr(main_mod, "SessionLocal"):
                stack.enter_context(patch.object(main_mod, "SessionLocal", IsoSessionLocal))
            stack.enter_context(patch("requests.sessions.Session.request", block_live_http))

            for mod in (toolkit_mod, main_mod):
                if hasattr(mod, "refresh_etf_price_history"):
                    stack.enter_context(patch.object(mod, "refresh_etf_price_history", side_effect=fake_price))
                if hasattr(mod, "load_etf_dividend_calendar"):
                    stack.enter_context(patch.object(mod, "load_etf_dividend_calendar", side_effect=fake_div))
            for mod in (loader_mod, main_mod):
                if hasattr(mod, "load_etf_list"):
                    stack.enter_context(
                        patch.object(mod, "load_etf_list", return_value={"status": "success", "etf_count": 56})
                    )
                if hasattr(mod, "load_etf_holdings"):
                    stack.enter_context(
                        patch.object(
                            mod,
                            "load_etf_holdings",
                            return_value={"etf_requested": 52, "etf_loaded": 52, "holdings_upserted": 200, "failed": []},
                        )
                    )
                if hasattr(mod, "import_github_active_etf_history"):
                    stack.enter_context(
                        patch.object(
                            mod,
                            "import_github_active_etf_history",
                            return_value={"status": "success", "files_imported": 0, "rows_upserted": 0},
                        )
                    )

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            stack.callback(main_mod.app.dependency_overrides.clear)

            # 1) Direct ensure_etf_history_ready(db)
            direct_sess = IsoSessionLocal()
            try:
                direct_res = loader_mod.ensure_etf_history_ready(direct_sess)
            finally:
                direct_sess.close()

            # 2) Probe both spec-allowed M3 routes (PROJECT.md:76):
            #    POST /api/etf/refresh-toolkit-job AND POST /api/etf/ensure-history-job.
            #    Always poll background jobs to terminal state INSIDE ExitStack!
            for route in ("/api/etf/refresh-toolkit-job", "/api/etf/ensure-history-job"):
                if invoked["price"] > 0 and invoked["dividend"] > 0:
                    break
                st, body = asgi_request_json(main_mod.app, "POST", route)
                entry: dict[str, Any] = {"route": route, "status": st}
                if st in (200, 202) and isinstance(body, dict) and body.get("job_id"):
                    job = _poll_job_to_terminal(str(body["job_id"]))
                    entry["job_status"] = job.get("status")
                    entry["job_error"] = job.get("error")
                    self.assertNotEqual(
                        str(job.get("status") or "").lower(),
                        "failed",
                        f"ETF-F16: Background job on {route} failed: {job.get('error')}",
                    )
                probe_log.append(entry)

        self.assertGreater(
            invoked["price"],
            0,
            f"ETF-F16: Local ETF refresh must invoke refresh_etf_price_history() "
            f"(direct_res keys={list(direct_res.keys())}, probes={probe_log})",
        )
        self.assertGreater(
            invoked["dividend"],
            0,
            f"ETF-F16: Local ETF refresh must invoke load_etf_dividend_calendar() "
            f"(direct_res keys={list(direct_res.keys())}, probes={probe_log})",
        )


if __name__ == "__main__":
    unittest.main()
