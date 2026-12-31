"""Tier 1 Feature Coverage — ETF Frontend Models & UX Workbench (ETF-F1, ETF-F3/F5/F6/F8..F14).

Combines fast Node ESM pure-model contract checks (`etfToolModel.js`, `etfWorkbenchModel.js`)
with shared headless Playwright Chromium verification against a zero-mutation Vite static build
and strictly finite synthetic `static-api/` fixtures.
"""
from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import (
    SpaStaticHttpServer,
    attach_strict_page_guards,
    build_synthetic_static_site,
    clone_static_dist,
    eval_frontend_esm,
    launch_chromium,
)


class TestT1EtfPureModels(unittest.TestCase):
    """Node ESM pure-model contracts for ETF frontend models."""

    def test_baseline_etf_tool_and_workbench_models_node_esm(self) -> None:
        js = r"""
        import * as et from "./src/components/etf/etfToolModel.js";
        import * as wb from "./src/components/etf/etfWorkbenchModel.js";

        const simStrict = et.calculateHoldingSimilarity(
          { etf_id: "0050", as_of: "2026-06-30", items: [{ stock_id: "2330", weight_pct: 55 }] },
          { etf_id: "00981A", as_of: "2026-06-29", items: [{ stock_id: "2330", weight_pct: 45 }] }
        );
        const simLowCov = et.calculateHoldingSimilarity(
          { etf_id: "0050", as_of: "2026-06-30", items: [{ stock_id: "2330", weight_pct: 50 }] },
          { etf_id: "00981A", as_of: "2026-06-30", items: [{ stock_id: "2330", weight_pct: 80 }] }
        );
        const proj = et.calculateRetirementProjection({
          initialCapital: 100000,
          monthlyContribution: 10000,
          years: 10,
          annualReturnPct: 6,
          annualFeePct: 0.3,
          inflationPct: 2,
          withdrawalRatePct: 4,
        });
        const merged = wb.normalizeEtfWorkbenchItems(
          [{ etf_id: "00981A", name: "主動統一", score: 78.4, top10_weight_pct: 65 }],
          [{ etf_id: "00981A", name: "主動統一", holdings_count: 25, net_buy_value: 1000000 }]
        );
        console.log(JSON.stringify({
          simStrictAvailable: simStrict.available,
          simLowCovAvailable: simLowCov.available,
          samePairReversed: et.isSameEtfPair({ left_etf_id: "0050", right_etf_id: "00981A" }, "00981A", "0050"),
          samePairSelf: et.isSameEtfPair({ left_etf_id: "0050", right_etf_id: "0050" }, "0050", "0050"),
          autoFill3y: et.canAutoFillRetirementReturn({ history_years: 3.1 }),
          autoFill2y: et.canAutoFillRetirementReturn({ history_years: 2.5 }),
          projPositive: proj.projectedValue > proj.totalContribution && proj.realValue > 0,
          mergedCount: merged.length,
        }));
        """
        data = eval_frontend_esm(self, js)
        self.assertFalse(data["simStrictAvailable"], "Default calculateHoldingSimilarity must reject date mismatch")
        self.assertFalse(data["simLowCovAvailable"], "Default calculateHoldingSimilarity must reject <60% coverage")
        self.assertTrue(data["samePairReversed"])
        self.assertFalse(data["samePairSelf"])
        self.assertTrue(data["autoFill3y"])
        self.assertFalse(data["autoFill2y"])
        self.assertTrue(data["projPositive"])
        self.assertEqual(data["mergedCount"], 1)

    def test_etf_f1_align_similarity_pair_orientation_node_esm(self) -> None:
        js = r"""
        import * as et from "./src/components/etf/etfToolModel.js";
        if (typeof et.alignSimilarityPair !== "function") {
          console.log(JSON.stringify({ missing_export: "alignSimilarityPair", available: Object.keys(et).sort() }));
          process.exit(0);
        }
        const rawPair = {
          left_etf_id: "0050",
          right_etf_id: "00981A",
          left_holding_date: "2026-06-30",
          right_holding_date: "2026-06-29",
          left_weight_coverage_pct: 91.0,
          right_weight_coverage_pct: 77.0,
          weighted_overlap_pct: 42.5,
          top_common_holdings: [
            {
              stock_id: "2330",
              stock_name: "台積電",
              left_weight_pct: 55.0,
              right_weight_pct: 12.0,
              left_normalized_weight_pct: 55.0,
              right_normalized_weight_pct: 12.0,
              overlap_weight_pct: 12.0,
              shared_weight_pct: 12.0,
            }
          ],
        };
        const reversed = et.alignSimilarityPair(rawPair, "00981A", "0050");
        const forward = et.alignSimilarityPair(rawPair, "0050", "00981A");
        console.log(JSON.stringify({ reversed, forward }));
        """
        data = eval_frontend_esm(self, js)
        if "missing_export" in data:
            self.fail(
                f"ETF-F1: Expected export 'alignSimilarityPair' missing from etfToolModel.js "
                f"(available: {data['available']})"
            )

        def pick(obj: dict[str, Any], *keys: str) -> Any:
            for k in keys:
                if k in obj and obj[k] is not None:
                    return obj[k]
            return None

        # 1) Reversed orientation: (00981A, 0050) MUST swap all left/right fields
        rev = data["reversed"]
        self.assertIsInstance(rev, dict)
        self.assertEqual(pick(rev, "leftEtfId", "left_etf_id"), "00981A")
        self.assertEqual(pick(rev, "rightEtfId", "right_etf_id"), "0050")
        self.assertEqual(pick(rev, "leftCoverage", "leftWeightCoveragePct", "left_weight_coverage_pct"), 77.0)
        self.assertEqual(pick(rev, "rightCoverage", "rightWeightCoveragePct", "right_weight_coverage_pct"), 91.0)
        self.assertEqual(pick(rev, "leftDate", "leftHoldingDate", "left_holding_date"), "2026-06-29")
        self.assertEqual(pick(rev, "rightDate", "rightHoldingDate", "right_holding_date"), "2026-06-30")
        rev_holdings = pick(rev, "topCommonHoldings", "top_common_holdings")
        self.assertIsInstance(rev_holdings, list)
        self.assertGreaterEqual(len(rev_holdings), 1)
        rev_2330 = rev_holdings[0]
        self.assertEqual(pick(rev_2330, "leftWeightPct", "leftNormalizedWeightPct", "left_weight_pct"), 12.0)
        self.assertEqual(pick(rev_2330, "rightWeightPct", "rightNormalizedWeightPct", "right_weight_pct"), 55.0)
        if (
            "left_normalized_weight_pct" in rev_2330
            and "leftWeightPct" not in rev_2330
            and "leftNormalizedWeightPct" not in rev_2330
        ):
            self.assertEqual(rev_2330["left_normalized_weight_pct"], 12.0)
            self.assertEqual(rev_2330["right_normalized_weight_pct"], 55.0)

        # 2) Canonical orientation: (0050, 00981A) MUST preserve non-swapped order
        fwd = data["forward"]
        self.assertIsInstance(fwd, dict)
        self.assertEqual(pick(fwd, "leftEtfId", "left_etf_id"), "0050")
        self.assertEqual(pick(fwd, "rightEtfId", "right_etf_id"), "00981A")
        self.assertEqual(pick(fwd, "leftCoverage", "leftWeightCoveragePct", "left_weight_coverage_pct"), 91.0)
        self.assertEqual(pick(fwd, "rightCoverage", "rightWeightCoveragePct", "right_weight_coverage_pct"), 77.0)
        fwd_holdings = pick(fwd, "topCommonHoldings", "top_common_holdings")
        self.assertIsInstance(fwd_holdings, list)
        fwd_2330 = fwd_holdings[0]
        self.assertEqual(pick(fwd_2330, "leftWeightPct", "leftNormalizedWeightPct", "left_weight_pct"), 55.0)
        self.assertEqual(pick(fwd_2330, "rightWeightPct", "rightNormalizedWeightPct", "right_weight_pct"), 12.0)
        if (
            "left_normalized_weight_pct" in fwd_2330
            and "leftWeightPct" not in fwd_2330
            and "leftNormalizedWeightPct" not in fwd_2330
        ):
            self.assertEqual(fwd_2330["left_normalized_weight_pct"], 55.0)
            self.assertEqual(fwd_2330["right_normalized_weight_pct"], 12.0)


class TestT1EtfWorkbenchPlaywright(unittest.TestCase):
    """Playwright Chromium feature tests for ETF UX optimization (ETF-F1, F3, F5, F6, F8..F14)."""

    _tmp_dir: Path
    _server: SpaStaticHttpServer
    _pw: Any
    _browser: Any
    _fixture_meta: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        from playwright.sync_api import sync_playwright

        cls._tmp_dir = Path(tempfile.mkdtemp(prefix="t1_etf_ux_pw_"))
        cls.addClassCleanup(shutil.rmtree, cls._tmp_dir, ignore_errors=True)
        site_dir = cls._tmp_dir / "site"
        clone_static_dist(site_dir)
        cls._fixture_meta = build_synthetic_static_site(site_dir / "static-api")
        cls._server = SpaStaticHttpServer(site_dir)
        cls._server.start()
        cls.addClassCleanup(cls._server.stop)
        cls._pw = sync_playwright().start()
        cls.addClassCleanup(cls._pw.stop)
        cls._browser = launch_chromium(cls._pw)
        cls.addClassCleanup(cls._browser.close)

    def _new_page(self, viewport: dict[str, int] | None = None):
        ctx = self._browser.new_context(viewport=viewport or {"width": 1440, "height": 1000})
        page = ctx.new_page()
        console_errs, page_errs, http_errs, reqs = attach_strict_page_guards(page, self._server.base_url)
        self.addCleanup(ctx.close)
        return page, console_errs, page_errs, http_errs, reqs

    def _assert_clean_page(self, page: Any, console_errs: list[str], page_errs: list[str], http_errs: list[tuple[str, int]]) -> None:
        self.assertEqual(console_errs, [], f"Unexpected console errors: {console_errs}")
        self.assertEqual(page_errs, [], f"Unexpected page errors: {page_errs}")
        self.assertEqual(http_errs, [], f"Unexpected HTTP >=400 errors: {http_errs}")
        non_empty_errs = [t.strip() for t in page.locator(".error").all_inner_texts() if t.strip()]
        self.assertEqual(non_empty_errs, [], f"Unexpected visible .error elements: {non_empty_errs}")

    def test_etf_f1_similarity_reversed_ab_columns_and_no_redundant_diff_fetch(self) -> None:
        page, c_err, p_err, h_err, reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)

        # Record request count BEFORE switching to 持股相似度 so eager tab-open /diff fetches are caught too
        reqs_before = len(reqs)
        page.get_by_role("tab", name="持股相似度").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(200)

        # Select REVERSED order: ETF A = 00981A, ETF B = 0050 (canonical toolkit pair is left=0050, right=00981A!)
        sel_a = page.get_by_label("ETF A")
        sel_b = page.get_by_label("ETF B")
        if sel_b.input_value() == "00981A":
            pivot = "0056" if sel_a.input_value() != "0056" else "0050"
            sel_b.select_option(pivot)
            page.wait_for_timeout(100)
        if sel_a.input_value() != "00981A":
            sel_a.select_option("00981A")
            page.wait_for_timeout(100)
        if sel_b.input_value() != "0050":
            sel_b.select_option("0050")
            page.wait_for_timeout(300)

        self._assert_clean_page(page, c_err, p_err, h_err)

        sim_panel = page.locator("#etf-panel-similarity, .etf-similarity-layout").first
        sim_text = sim_panel.inner_text()
        # 1) Coverage line must place 77% under A/00981A and 91% under B/0050 (multi-line & precision resilient)
        self.assertRegex(
            sim_text,
            re.compile(
                r"(?:ETF\s*A|A|00981A)[^%]{0,45}77(?:\.00?)?%.*?(?:ETF\s*B|B|0050)[^%]{0,45}91(?:\.00?)?%",
                re.DOTALL,
            ),
            f"ETF-F1: Reversed pair (00981A, 0050) must align coverage A=77% and B=91% (not swapped); got:\n{sim_text}",
        )
        # 2) Common holding 2330 row must place 12% (ETF A) before 55% (ETF B), regardless of column splitting
        row_2330 = sim_panel.locator("tbody tr", has_text="2330").first
        self.assertGreater(row_2330.count(), 0, "ETF-F1: Expected common holding row for 2330")
        row_2330_text = row_2330.inner_text()
        self.assertRegex(
            row_2330_text,
            re.compile(r"12(?:\.00?)?%.*?55(?:\.00?)?%", re.DOTALL),
            f"ETF-F1: ETF A (00981A, 12%) must precede ETF B (0050, 55%) in 2330 row, got {row_2330_text!r}",
        )
        # 3) No automatic /diff fetch when all selected/pivoted toolkit pairs are ready
        new_reqs = reqs[reqs_before:]
        diff_reqs = [u for u in new_reqs if "_diff.json" in u or "/diff" in u]
        self.assertEqual(
            diff_reqs,
            [],
            f"ETF-F1: Ready toolkit pairs must not trigger redundant /diff fetches, saw {diff_reqs}",
        )

    def test_etf_f3_ui_renders_exact_backend_score_breakdown(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # 00981A (rank 1, auto-selected) has top10=65.0, backend diversification=85.0, view=66.0
        # (Old drifted client formula computed 100 - max(0, 65-45)*1.5 = 70!)
        factor_card = page.locator(
            "section:has-text('盤面適配因子'):not(:has(section)), .etf-factor-card"
        ).first
        self.assertGreater(
            factor_card.count(),
            0,
            "ETF-F3 UI: Expected factor-breakdown panel ('盤面適配因子') inside ETF detail pane",
        )
        factor_text = factor_card.inner_text()
        self.assertRegex(
            factor_text,
            r"(?<![\d.])85(?:\.0)?(?![\d.])",
            f"ETF-F3 UI: Factor breakdown panel must render backend diversification score (85), got:\n{factor_text}",
        )
        self.assertRegex(
            factor_text,
            r"(?<![\d.])66(?:\.0)?(?![\d.])",
            f"ETF-F3 UI: Factor breakdown panel must render backend view score (66), got:\n{factor_text}",
        )
        self.assertNotRegex(
            factor_text,
            r"(?<![\d.])70(?:\.0)?(?![\d.])",
            f"ETF-F3 UI: Factor breakdown panel must NOT render drifted client diversification score (70), got:\n{factor_text}",
        )

    def test_etf_f5_and_f12_live_taipei_dividend_countdown_and_zero_div_status(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.clock.set_fixed_time(f"{self._fixture_meta['taipei_today']}T12:00:00+08:00")
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)

        page.get_by_role("tab", name="配息日曆").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        div_panel = page.locator("#etf-panel-dividends, .etf-tool-suite").first
        div_text = div_panel.inner_text()
        # Fixture has 0056 ex_date == taipei_today with STALE days_until_ex_date == 25,
        # and 0050 ex_date == taipei_today+14d with STALE days_until_ex_date == 99.
        self.assertIn(
            "今日除息",
            div_text,
            "ETF-F5 UI: Dividend with ex_date == taipei_today must render live '今日除息' (not stale days_until_ex_date)",
        )
        self.assertNotIn(
            "25 天後",
            div_text,
            "ETF-F5 UI: Stale cached days_until_ex_date=25 must not be rendered when ex_date == taipei_today",
        )
        self.assertNotIn(
            "99 天後",
            div_text,
            "ETF-F5 UI: Stale cached days_until_ex_date=99 must not be rendered when ex_date == taipei_today+14d",
        )

        # ETF-F12: KPI summary strip / frequency filter & per-ETF TTM summary (季配 / 半年配 / 8.37% / 3.50)
        f12_controls = div_panel.locator(".etf-kpi-grid, [aria-label*='頻率'], [aria-label*='類型'], select")
        self.assertGreater(
            f12_controls.count(),
            0,
            "ETF-F12 UI: Dividend calendar must render KPI summary strip and/or active-passive/frequency filters",
        )
        self.assertTrue(
            any(tok in div_text for tok in ("季配", "半年配", "8.37", "8.4%", "3.50")),
            f"ETF-F12 UI: Dividend calendar must surface per-ETF TTM / frequency summary (季配/半年配/8.37%/3.50), got:\n{div_text[:500]}",
        )

        # ETF-F5/F12: Switching date range to "全部" surfaces multi-year (2025 / 2024) dividend history
        scoped_all_btn = div_panel.locator("[aria-label='配息日期範圍'] button:has-text('全部')")
        all_range_btn = (
            scoped_all_btn.first
            if scoped_all_btn.count() > 0
            else div_panel.get_by_role("button", name="全部", exact=True).first
        )
        self.assertGreater(all_range_btn.count(), 0, "Expected '全部' range button on 配息日曆")
        all_range_btn.click()
        page.wait_for_timeout(250)
        all_div_text = div_panel.inner_text()
        self.assertIn("2025-10-20", all_div_text, "ETF-F5/F12: '全部' dividend view must display 2025 history")
        self.assertIn("2024-07-18", all_div_text, "ETF-F5/F12: '全部' dividend view must display 2024 history")

        # ETF-F5: Verified 0-dividend status on Retirement tab for 00982A (immune to ETF-F14 frequency <select>!)
        page.get_by_role("tab", name="退休試算").click()
        page.wait_for_load_state("networkidle")
        ref_etf_select = page.locator("select:has(option[value='00982A'])").first
        self.assertGreater(
            ref_etf_select.count(),
            0,
            "ETF-F5 UI: Retirement tab must provide reference ETF <select> containing option '00982A'",
        )
        ref_etf_select.select_option("00982A")
        page.wait_for_timeout(200)
        ret_text = page.locator("#etf-panel-retirement, .etf-retirement-layout, body").first.inner_text()
        self.assertIn(
            "近 12 月無現金配息",
            ret_text,
            "ETF-F5 UI: Verified 0-dividend ETF (00982A) must display '近 12 月無現金配息', not missing-data label",
        )

    def test_etf_f6_and_f11_top_holdings_scope_toggle_and_stock_lookup_units(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)

        page.get_by_role("tab", name="ETF 總覽").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # ETF-F6: Scope strictly to the innermost ETF 重倉持有排行 card (avoid outer .etf-tool-suite & ETF 狀態一覽 filters!)
        top_card = page.locator(
            "section.etf-tool-card:has-text('重倉持有排行'), section:has-text('重倉持有排行'):not(:has(section))"
        ).first
        self.assertGreater(top_card.count(), 0, "Expected ETF 重倉持有排行 card on Overview tab")
        row_2330 = top_card.locator("tbody tr", has_text="2330").first
        self.assertGreater(row_2330.count(), 0, "Expected 2330 row inside ETF 重倉持有排行")
        initial_row_text = row_2330.inner_text()
        started_active = bool(re.search(r"(?<![\d.])10(?![\d.])", initial_row_text))
        started_all = bool(re.search(r"(?<![\d.])35(?![\d.])", initial_row_text))
        self.assertTrue(
            started_active or started_all,
            f"ETF-F6 UI: Expected 2330 initial ETF count 10 (active) or 35 (all) in top-holdings card, got {initial_row_text!r}",
        )

        # Locate All/Active scope control strictly inside top_card (checkbox, select, segmented/toggle button)
        chk = top_card.locator("input[type='checkbox']").first
        sel = top_card.locator("select").first
        scope_btns = top_card.locator(
            "button:has-text('全部'), button:has-text('主動'), label:has-text('全部'), label:has-text('主動')"
        )
        self.assertTrue(
            chk.count() > 0 or sel.count() > 0 or scope_btns.count() > 0,
            "ETF-F6 UI: ETF 重倉持有排行 card must provide an All vs Active scope toggle (button/checkbox/select)",
        )
        if chk.count() > 0:
            chk.click()
        elif sel.count() > 0:
            cur_val = sel.input_value()
            other_val = sel.evaluate(
                "(el, cur) => ([...el.options].find(o => o.value !== cur) || {}).value || ''",
                cur_val,
            )
            self.assertTrue(other_val, "ETF-F6 UI: Scope <select> must have >= 2 options")
            sel.select_option(other_val)
        else:
            target_btn = (
                top_card.locator("button:has-text('全部'), label:has-text('全部')").first
                if started_active
                else top_card.locator("button:has-text('主動'), label:has-text('主動')").first
            )
            (target_btn if target_btn.count() > 0 else scope_btns.first).click()

        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)
        after_row_text = top_card.locator("tbody tr", has_text="2330").first.inner_text()
        expected_count = "35" if started_active else "10"
        self.assertRegex(
            after_row_text,
            rf"(?<![\d.]){expected_count}(?![\d.])",
            f"ETF-F6 UI: Toggling scope in ETF 重倉持有排行 must switch 2330 ETF count to {expected_count} (got {after_row_text!r})",
        )

        # ETF-F11 & ETF-F4: Stock-Lookup strictly scoped to left lookup <section> (EXCLUDING aside.etf-stock-ideas!)
        page.get_by_role("tab", name="股票反查").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(200)
        left_pane = page.locator(
            "#etf-panel-stock-lookup section:has(form), .etf-stock-lookup-layout > section"
        ).first
        self.assertGreater(left_pane.count(), 0, "Expected main stock-lookup section")
        inp = left_pane.locator("input[placeholder*='股票']").first
        inp.fill("2330")
        left_pane.get_by_role("button", name="加入").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        left_2330_text = left_pane.inner_text()
        self.assertIn(
            "台積電",
            left_2330_text,
            f"ETF-F11: Left stock-lookup pane must preserve stock name '台積電' (excluding 熱門重倉股 sidebar), got:\n{left_2330_text}",
        )
        self.assertIn("張", left_2330_text, "ETF-F11: Stock-Lookup must unify share holdings/changes to 張 units")
        self.assertNotIn("— 股", left_2330_text, "ETF-F4/F11: Stock-Lookup must never render '— 股'")
        self.assertNotIn("— 張", left_2330_text, "ETF-F4/F11: Stock-Lookup must never render '— 張'")

        # Also look up 2882 (insufficient_history, net_change_shares: None) to verify zero '— 股' / false '0 股'
        left_pane.locator(".etf-stock-chip:has-text('2330'), button[aria-label*='2330']").first.click()
        page.wait_for_timeout(150)
        inp.fill("2882")
        left_pane.get_by_role("button", name="加入").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        left_2882_text = left_pane.inner_text()
        self.assertIn("國泰金", left_2882_text, "ETF-F11: Stock-Lookup must preserve stock name '國泰金' for 2882")
        self.assertNotIn("— 股", left_2882_text, "ETF-F4: insufficient_history stock 2882 must never render '— 股'")
        self.assertNotIn("— 張", left_2882_text, "ETF-F4: insufficient_history stock 2882 must never render '— 張'")
        summary_2882 = left_pane.locator(".etf-stock-summary-grid").first.inner_text()
        self.assertNotRegex(
            summary_2882,
            r"本次淨增減[^\n]{0,16}(?<![\d.])0(?:\.0)?\s*[股張]",
            f"ETF-F4: insufficient_history (net_change_shares=None) must not render false 0 股/張, got:\n{summary_2882}",
        )

    def test_etf_f8_performance_curve_ytd_and_split_notice(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)

        page.get_by_role("tab", name="績效比較").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        body_text = page.locator("body").inner_text()
        # 1) YTD horizon / column present
        self.assertTrue(
            "YTD" in body_text or "今年以來" in body_text,
            "ETF-F8: Performance tab must surface YTD / 今年以來 horizon or column",
        )
        # 2) Cumulative growth curve (<svg> or <canvas> with non-zero bounding box > 100x60)
        chart_boxes = page.evaluate(
            """() => {
                const els = [...document.querySelectorAll('svg, canvas')];
                return els.map(el => {
                    const r = el.getBoundingClientRect();
                    return { tag: el.tagName, w: r.width, h: r.height };
                }).filter(b => b.w > 100 && b.h > 60);
            }"""
        )
        self.assertGreater(
            len(chart_boxes),
            0,
            "ETF-F8: Performance tab must render a cumulative return growth curve (<svg>/<canvas> > 100x60px)",
        )
        # 3) 0050 discontinuity / split notice
        self.assertTrue(
            "2025-06-18" in body_text or "分割" in body_text or "斷層" in body_text,
            "ETF-F8: Performance tab must surface 0050 discontinuity_detected / continuity_start notice",
        )

    def test_etf_f9_url_deep_linking_and_clickable_stock_links(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow?tab=dividends", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)
        self._assert_clean_page(page, c_err, p_err, h_err)

        div_tab = page.get_by_role("tab", name="配息日曆")
        self.assertEqual(
            div_tab.get_attribute("aria-selected"),
            "true",
            "ETF-F9: Navigating to /etf-flow?tab=dividends must activate the 配息日曆 tab",
        )

        # Switch back to decision tab and verify stock links to /chart?stock_id=...
        page.get_by_role("tab", name="精選排序").click()
        page.wait_for_timeout(300)
        chart_links = page.locator("a[href*='/chart?stock_id=']")
        self.assertGreater(
            chart_links.count(),
            0,
            "ETF-F9: ETF holdings rows must provide clickable links to /chart?stock_id=...",
        )

    def test_etf_f10_persistent_compare_tray_across_tabs_and_rich_diff(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # 1) Page header exposes a Refresh button
        refresh_btn = page.locator(
            "header button[aria-label*='重新整理'], header button:has-text('重新整理'), header button[title*='重新整理']"
        )
        self.assertGreater(
            refresh_btn.count(),
            0,
            "ETF-F10: /etf-flow page header must expose a Refresh button",
        )

        # 2) Rich 每日持股明細 (prev_date / change_value / net_buy_value + search or status filter)
        diff_details = page.locator("details", has_text="每日持股明細").first
        self.assertGreater(diff_details.count(), 0, "Expected 每日持股明細 disclosure in Tab 1 detail pane")
        diff_details.locator("summary").first.click()
        page.wait_for_timeout(200)
        diff_text = diff_details.inner_text()
        self.assertTrue(
            "2026-06-29" in diff_text or "億" in diff_text or "萬" in diff_text,
            f"ETF-F10: 每日持股明細 must display prev_date (2026-06-29) and/or change_value/net_buy_value, got:\n{diff_text}",
        )
        diff_controls = diff_details.locator(
            "input[type='search'], input[type='text'], input[placeholder], select, "
            "button:has-text('異動'), button:has-text('加碼'), button:has-text('清倉')"
        )
        self.assertGreater(
            diff_controls.count(),
            0,
            "ETF-F10: 每日持股明細 must provide holdings search or status filter controls",
        )

        # 3) Add 2 distinct ETFs (00981A auto-selected, then 0050) without double-toggling 00981A off
        detail_add_btn = page.locator(
            "aside.etf-detail-panel button:has-text('加入比較'), .etf-detail-head button:has-text('加入比較')"
        ).first
        self.assertGreater(detail_add_btn.count(), 0, "ETF-F10: Expected '加入比較' button in detail header")
        detail_add_btn.click()
        page.wait_for_timeout(150)

        page.locator(".etf-list-panel").get_by_text("0050").first.click()
        page.wait_for_timeout(250)
        detail_add_btn_2 = page.locator(
            "aside.etf-detail-panel button:has-text('加入比較'), .etf-detail-head button:has-text('加入比較')"
        ).first
        self.assertGreater(detail_add_btn_2.count(), 0, "ETF-F10: Expected '加入比較' button for second ETF (0050)")
        detail_add_btn_2.click()
        page.wait_for_timeout(150)

        tray_selector = (
            "section[aria-label*='比較'], aside[aria-label*='比較'], "
            "[role='region'][aria-label*='比較'], .etf-compare, [class*='compare-tray']"
        )
        tray_t1 = page.locator(tray_selector).first
        self.assertGreater(tray_t1.count(), 0, "ETF-F10: Compare tray must mount on Tab 1 after adding 2 ETFs")
        t1_text = tray_t1.inner_text()
        self.assertIn("00981A", t1_text)
        self.assertIn("0050", t1_text)

        # 4) Switch to Tab 2 (ETF 總覽) and verify Compare Tray container stays mounted & visible with BOTH ETF IDs
        page.get_by_role("tab", name="ETF 總覽").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)
        tray_t2 = page.locator(tray_selector).first
        self.assertGreater(
            tray_t2.count(),
            0,
            "ETF-F10: EtfCompareTray must remain mounted across tabs when switching from 精選排序 to ETF 總覽",
        )
        self.assertTrue(tray_t2.is_visible(), "ETF-F10: Persisted EtfCompareTray must be visible on Tab 2")
        t2_text = tray_t2.inner_text()
        self.assertIn("00981A", t2_text, f"ETF-F10: Persisted tray on Tab 2 missing 00981A (got {t2_text!r})")
        self.assertIn("0050", t2_text, f"ETF-F10: Persisted tray on Tab 2 missing 0050 (got {t2_text!r})")

    def test_etf_f13_and_f14_similarity_quick_chips_and_retirement_real_withdrawal_frequency(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)

        # ETF-F13: Clickable quick-select chips for ETF A (0050 -> best_similarity_matches: 00981A 42.5%, 0056 31.0%)
        page.get_by_role("tab", name="持股相似度").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        sel_a = page.get_by_label("ETF A")
        sel_b = page.get_by_label("ETF B")
        if sel_b.input_value() == "0050":
            pivot = "0056" if sel_a.input_value() != "0056" else "00981A"
            sel_b.select_option(pivot)
            page.wait_for_timeout(100)
        if sel_a.input_value() != "0050":
            sel_a.select_option("0050")
            page.wait_for_timeout(200)

        sim_panel = page.locator("#etf-panel-similarity, .etf-similarity-layout").first
        chip_btns = sim_panel.locator(
            "button:has-text('00981A'), button:has-text('0056'), button:has-text('42.5'), button:has-text('31.0')"
        )
        self.assertGreater(
            chip_btns.count(),
            0,
            "ETF-F13: Similarity tab must render clickable best_similarity_matches quick-select chip buttons (00981A/0056)",
        )
        target_match = "00981A" if sel_b.input_value() != "00981A" else "0056"
        target_chip = sim_panel.locator(f"button:has-text('{target_match}')").first
        self.assertGreater(
            target_chip.count(),
            0,
            f"ETF-F13: Expected clickable quick-select chip button for best match {target_match}",
        )
        target_chip.click()
        page.wait_for_timeout(250)
        self.assertEqual(
            sel_b.input_value(),
            target_match,
            f"ETF-F13: Clicking quick-select chip {target_match} must update ETF B selection",
        )

        # ETF-F14: Retirement inflation-adjusted real monthly withdrawal + frequency selector changing projection output
        page.get_by_role("tab", name="退休試算").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        ret_panel = page.locator("#etf-panel-retirement, .etf-retirement-layout").first
        ret_cards = [
            t.strip()
            for t in ret_panel.locator(".etf-retirement-result article, .etf-kpi-grid--result article").all_inner_texts()
        ]
        has_real_withdrawal_card = any(
            re.search(r"實質|通膨後|購買力", ct) and re.search(r"月提領|月領", ct)
            for ct in ret_cards
        )
        ret_text = ret_panel.inner_text()
        has_real_withdrawal_inline = bool(
            re.search(
                r"(?:實質|通膨後|購買力)[^\n]{0,12}(?:月提領|月領)|(?:月提領|月領)[^\n]{0,18}(?:實質|通膨後|購買力)",
                ret_text,
            )
        )
        self.assertTrue(
            has_real_withdrawal_card or has_real_withdrawal_inline,
            f"ETF-F14: Retirement calculator must display inflation-adjusted real monthly withdrawal (實質/通膨後/購買力 + 月提領/月領); cards={ret_cards}",
        )

        result_box = ret_panel.locator(".etf-retirement-result").first
        result_before = result_box.inner_text()
        freq_select = ret_panel.locator("select:has(option[value='quarterly']), select:has(option:has-text('每季'))").first
        freq_btn = ret_panel.locator("button:has-text('每季'), button:has-text('季投'), label:has-text('每季')").first
        self.assertTrue(
            freq_select.count() > 0 or freq_btn.count() > 0,
            "ETF-F14: Retirement calculator must provide a monthly/quarterly/annual contribution frequency selector",
        )
        if freq_select.count() > 0:
            q_val = freq_select.evaluate(
                "el => ([...el.options].find(o => o.value === 'quarterly' || o.text.includes('每季')) || {}).value || ''"
            )
            self.assertTrue(q_val, "ETF-F14: Frequency <select> must include a quarterly ('每季') option")
            freq_select.select_option(q_val)
        else:
            freq_btn.click()
        page.wait_for_timeout(200)
        result_after = result_box.inner_text()
        self.assertNotEqual(
            result_after,
            result_before,
            "ETF-F14: Switching contribution frequency to quarterly must update the retirement projection output",
        )


if __name__ == "__main__":
    unittest.main()
