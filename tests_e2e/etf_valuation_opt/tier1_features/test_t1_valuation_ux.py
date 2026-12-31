"""Tier 1 Feature Coverage — Valuation Frontend Models & UX Workbench (V-UX-01..V-UX-07).

Combines Node ESM pure-model contract tests (`valuationModel.js`) with shared headless
Playwright Chromium verification against a zero-mutation Vite static build + synthetic
32-stock `static-api/` fixtures.
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import (
    SpaStaticHttpServer,
    attach_strict_page_guards,
    build_synthetic_static_site,
    clone_static_dist,
    eval_frontend_esm,
    launch_chromium,
)


class TestT1ValuationPureModels(unittest.TestCase):
    """Baseline Node ESM pure-model tests for `valuationModel.js`."""

    def test_baseline_valuation_model_null_ps_and_finite_contracts_node_esm(self) -> None:
        js = r"""
        import * as vm from "./src/models/valuationModel.js";

        const psRow = { status: "ok_peer_ps", band_metric: "ps", current_close: 96, current_pe: 99, annual_eps_est: -0.88 };
        const peRow = { status: "ok_own_pe", band_metric: "pe", current_close: 150, annual_eps_est: 10 };
        const ttmValid = vm.computeTtmBounds(10, [15.9, 18.3, 20.7, 23.1, 25.5]);
        const ttmBad = vm.computeTtmBounds(10, [15.9, null, 20.7, 23.1, 25.5]);
        const psFallback = vm.buildFallbackScenarios({
          snapshot: { ...psRow, price_b1: 64, price_b2: 80, price_b3: 98, price_b4: 118, price_b5: 140, tier: "合理" },
          price_bounds: { b1: 64, b2: 80, b3: 98, b4: 118, b5: 140 },
          primary_valuation: { band_metric: "ps", method: "peer_ps" },
        });
        console.log(JSON.stringify({
          finiteNull: vm.valuationFinite(null),
          finiteBool: vm.valuationFinite(true),
          finiteInf: vm.valuationFinite(Infinity),
          finiteNum: vm.valuationFinite("12.5"),
          isPsTrue: vm.isPsValuation(psRow),
          isPsFalse: vm.isPsValuation(peRow),
          psPe: vm.computeRowPe(psRow),
          peVal: vm.computeRowPe(peRow),
          ttmValidLen: ttmValid.length,
          ttmBadLen: ttmBad.length,
          psFallbackMetric: psFallback[0]?.band_metric ?? null,
          psFallbackPe: psFallback[0]?.current_pe ?? null,
        }));
        """
        data = eval_frontend_esm(self, js)
        self.assertIsNone(data["finiteNull"])
        self.assertIsNone(data["finiteBool"])
        self.assertIsNone(data["finiteInf"])
        self.assertEqual(data["finiteNum"], 12.5)
        self.assertTrue(data["isPsTrue"])
        self.assertFalse(data["isPsFalse"])
        self.assertIsNone(data["psPe"])
        self.assertEqual(data["peVal"], 15.0)
        self.assertEqual(data["ttmValidLen"], 5)
        self.assertEqual(data["ttmBadLen"], 0)
        self.assertEqual(data["psFallbackMetric"], "ps")
        self.assertIsNone(data["psFallbackPe"])


class TestT1ValuationWorkbenchPlaywright(unittest.TestCase):
    """Playwright Chromium feature coverage for V-UX-01 through V-UX-07."""

    _tmp_dir: Path
    _server: SpaStaticHttpServer
    _pw: Any
    _browser: Any
    _fixture_meta: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        from playwright.sync_api import sync_playwright

        cls._tmp_dir = Path(tempfile.mkdtemp(prefix="t1_val_ux_pw_"))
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

    def _assert_clean_page(
        self,
        page: Any,
        console_errs: list[str],
        page_errs: list[str],
        http_errs: list[tuple[str, int]],
    ) -> None:
        self.assertEqual(console_errs, [], f"Unexpected console errors: {console_errs}")
        self.assertEqual(page_errs, [], f"Unexpected page errors: {page_errs}")
        self.assertEqual(http_errs, [], f"Unexpected HTTP >=400 errors: {http_errs}")
        non_empty_errs = [t.strip() for t in page.locator(".error").all_inner_texts() if t.strip()]
        self.assertEqual(non_empty_errs, [], f"Unexpected visible .error elements: {non_empty_errs}")

    # V-UX-01: Historical P/E River Chart + 12M Revenue Sparkline + ChartAnalysis removes stale "近五年 PE 分位數"
    def test_v_ux_01_pe_river_chart_revenue_sparkline_and_chart_label_cleanup(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation?stock_id=8358", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # 1) Historical P/E River chart (<svg>/<canvas> > 150x80px)
        chart_evidence = page.evaluate(
            """() => {
                const graphics = [...document.querySelectorAll('svg, canvas')].map(el => {
                    const r = el.getBoundingClientRect();
                    return { tag: el.tagName, w: r.width, h: r.height };
                });
                const riverCharts = graphics.filter(b => b.w > 150 && b.h > 80);
                const mediumCharts = graphics.filter(b => b.w >= 80 && b.h >= 24);
                const revContainers = [...document.querySelectorAll('section, div, article')].filter(el => {
                    if (el.closest('.headline-metrics') || el.closest('table')) return false;
                    const head = el.querySelector('h3, h4, header, .chart-head, .sparkline-head, strong');
                    const htxt = head ? (head.innerText || '') : '';
                    if (!/(?:12\\s*個?月.*營收|營收.*(?:YoY|年增|趨勢|走勢|動能|圖)|月營收)/i.test(htxt)) return false;
                    const hasGraphic = [...el.querySelectorAll('svg, canvas')].some(g => {
                        const r = g.getBoundingClientRect();
                        return r.width >= 60 && r.height >= 20;
                    });
                    const barCount = el.querySelectorAll('[class*="bar"], [class*="col"], [class*="spark"], rect, path, polyline').length;
                    return hasGraphic || barCount >= 6;
                });
                return {
                    riverCount: riverCharts.length,
                    chartCount: mediumCharts.length,
                    revSectionCount: revContainers.length,
                };
            }"""
        )
        self.assertGreater(
            chart_evidence["riverCount"],
            0,
            f"V-UX-01: /valuation must render an interactive Historical P/E River chart (<svg>/<canvas> > 150x80px); got {chart_evidence}",
        )
        body_text = page.locator("body").inner_text()
        self.assertTrue(
            any(tok in body_text for tok in ("河流圖", "歷史本益比", "PE 河流", "本益比河流")),
            "V-UX-01: /valuation must display Historical P/E River chart section",
        )
        # 2) 12M Revenue YoY sparkline / trend chart alongside P/E River
        self.assertTrue(
            chart_evidence["chartCount"] >= 2 or chart_evidence["revSectionCount"] >= 1,
            f"V-UX-01: /valuation must also render a 12M revenue YoY sparkline/trend chart (got {chart_evidence})",
        )

        # 3) ChartAnalysis.vue must NOT show stale "近五年 PE 分位數"
        page.goto(f"{self._server.base_url}/chart?stock_id=8358&auto=1", wait_until="networkidle")
        page.locator("h2", has_text="（8358）").wait_for(timeout=10000)
        page.locator("canvas").first.wait_for(state="attached", timeout=10000)
        self._assert_clean_page(page, c_err, p_err, h_err)
        chart_text = page.locator("body").inner_text()
        self.assertNotIn("近五年 PE 分位數", chart_text, "V-UX-01: ChartAnalysis must remove stale '近五年 PE 分位數' wording")

    # V-UX-02: Decision-first table columns (sortable 合理價空間 %, numeric P/S 2.4x, P/B, 殖利率, sticky header, zero horizontal overflow)
    def test_v_ux_02_decision_first_table_columns_ps_multiple_and_sticky_layout(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 1, f"V-UX-02: Desktop /valuation horizontal overflow={overflow}px")

        market_table = page.locator(
            ".valuation-board table, table:not(.valuation-matrix):has(thead th:has-text('代碼'))"
        ).first
        self.assertGreater(market_table.count(), 0, "Expected main valuation market table")

        # Support compact-mode default by expanding full columns if P/B or 殖利率 is initially folded
        thead_text = market_table.locator("thead").first.inner_text()
        if not (("P/B" in thead_text or "PB" in thead_text or "淨值比" in thead_text) and "殖利率" in thead_text):
            full_cols_btn = page.locator(
                "button:has-text('完整欄位'), button:has-text('全部欄位'), button:has-text('展開欄位'), "
                "button:has-text('完整'), label:has-text('完整欄位'), label:has-text('全部欄位')"
            )
            if full_cols_btn.count() > 0:
                full_cols_btn.first.click()
                page.wait_for_timeout(200)
                thead_text = market_table.locator("thead").first.inner_text()

        self.assertTrue(
            ("P/B" in thead_text or "PB" in thead_text or "淨值比" in thead_text) and "殖利率" in thead_text,
            f"V-UX-02: Valuation table header must expose P/B (or PB/淨值比) and 殖利率 columns; got thead={thead_text!r}",
        )
        overflow_full = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_full, 1, f"V-UX-02: Full-columns /valuation overflow={overflow_full}px")

        # Sticky <thead> / <th>
        has_sticky_header = page.evaluate(
            """() => {
                const tbl = document.querySelector('.valuation-board table')
                    || [...document.querySelectorAll('table:not(.valuation-matrix)')].find(t => (t.querySelector('thead')?.innerText || '').includes('代碼'));
                if (!tbl) return false;
                const els = [tbl.querySelector('thead'), ...tbl.querySelectorAll('thead th')].filter(Boolean);
                return els.some(el => window.getComputedStyle(el).position === 'sticky');
            }"""
        )
        self.assertTrue(
            has_sticky_header,
            "V-UX-02: Valuation table must use position: sticky on <thead> or <thead> <th>",
        )

        # Sortable 合理價空間 / 折溢價 column + sort direction toggle
        upside_btn = market_table.locator(
            "thead th button:has-text('合理價空間'), thead th button:has-text('合理空間'), "
            "thead th button:has-text('折溢價'), thead th button:has-text('上檔空間'), thead th button:has-text('潛在空間')"
        )
        upside_th = (
            upside_btn.first
            if upside_btn.count() > 0
            else market_table.locator(
                "thead th:has-text('合理價空間'), thead th:has-text('合理空間'), thead th:has-text('折溢價'), "
                "thead th:has-text('上檔空間'), thead th:has-text('潛在空間')"
            ).first
        )
        self.assertGreater(
            upside_th.count(),
            0,
            f"V-UX-02: Valuation table must include a sortable 合理價空間/折溢價 column; got thead={thead_text!r}",
        )
        upside_th.click()
        page.wait_for_timeout(150)
        first_row_1 = market_table.locator("tbody tr").first.inner_text()
        m1 = re.search(r"\b(\d{4})\b", first_row_1)
        upside_th.click()
        page.wait_for_timeout(150)
        first_row_2 = market_table.locator("tbody tr").first.inner_text()
        m2 = re.search(r"\b(\d{4})\b", first_row_2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertNotEqual(
            m1.group(1),
            m2.group(1),
            f"V-UX-02: Clicking upside/discount column header twice must reverse sort direction ({m1.group(1)} vs {m2.group(1)})",
        )

        # Row 3363 (ok_peer_ps with current_ps=2.4) must show numeric P/S (2.4x)
        row_3363 = market_table.locator("tbody tr", has_text="3363").first
        self.assertGreater(row_3363.count(), 0, "Expected stock 3363 in valuation table")
        r3363_text = row_3363.inner_text()
        self.assertIn(
            "2.4",
            r3363_text,
            f"V-UX-02: P/S row 3363 must show numeric P/S multiple (2.4x), got row text={r3363_text!r}",
        )

    # V-UX-03: Clicking row #25 below the fold opens/updates visible non-table inspector inside viewport; static mode uses /analysis
    def test_v_ux_03_inspector_drawer_visible_for_below_fold_row_and_static_analysis_url(self) -> None:
        page, c_err, p_err, h_err, reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)

        market_table = page.locator(
            ".valuation-board table, table:not(.valuation-matrix):has(thead th:has-text('代碼'))"
        ).first
        rows = market_table.locator("tbody tr")
        row_count = rows.count()
        self.assertGreaterEqual(row_count, 25, f"Expected >= 25 rows in valuation table, got {row_count}")

        # Scroll down to row #25 (index 24) and click it
        target_row = rows.nth(24)
        target_row.scroll_into_view_if_needed()
        row_text = target_row.inner_text()
        target_row.click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        m = re.search(r"\b(\d{4})\b", row_text)
        self.assertIsNotNone(m, f"Could not extract 4-digit stock_id from row #25: {row_text!r}")
        clicked_sid = m.group(1)

        # Verify a visible non-table inspector/drawer in viewport shows clicked_sid + detail content
        # (No tag whitelist, no mandatory parentheses around sid, strictly excludes market table & its ancestors)
        in_viewport = page.evaluate(
            """(sid) => {
                const mainTable = document.querySelector('.valuation-board table')
                    || document.querySelector('table tbody tr:nth-child(20)')?.closest('table');
                const sidRe = new RegExp('(?<!\\\\d)' + sid + '(?!\\\\d)');
                const detailRe = /(?:合理|目前價|前瞻\\s*EPS|TTM|河流|估值檔位|估值帶|區間)/;
                for (const el of document.querySelectorAll('section, aside, dialog, [role="dialog"], article, div')) {
                    if (mainTable && (el === mainTable || el.contains(mainTable) || mainTable.contains(el))) continue;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 180 || r.height <= 100 || r.top >= window.innerHeight || r.bottom <= 0) continue;
                    const txt = el.innerText || '';
                    if (sidRe.test(txt) && detailRe.test(txt)) {
                        return { visible: true, tag: el.tagName, top: r.top, bottom: r.bottom, vh: window.innerHeight };
                    }
                }
                return { visible: false, vh: window.innerHeight };
            }""",
            clicked_sid,
        )
        self.assertTrue(
            in_viewport.get("visible"),
            f"V-UX-03: Clicking below-the-fold row #25 ({clicked_sid}) must show visible non-table inspector inside viewport (got {in_viewport})",
        )

        # Static mode MUST fetch /api/stocks/{sid}/analysis (NEVER standalone /api/valuation/{sid}!)
        bad_val_reqs = [u for u in reqs if f"api_valuation_{clicked_sid}.json" in u]
        self.assertEqual(bad_val_reqs, [], f"V-UX-03: Static mode must never fetch /api/valuation/{clicked_sid}")

    # V-UX-04: Freshness banner (as_of, latest EPS quarter, K-line lag notice from _manifest.json), quality_flags & formula breakdown
    def test_v_ux_04_freshness_banner_kline_lag_quality_badges_and_formula_disclosure(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation?stock_id=2330", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        body_text = page.locator("body").inner_text()
        self.assertIn("2026-06-30", body_text, "V-UX-04: Valuation page must display valuation as_of freshness date (2026-06-30)")
        self.assertTrue(
            "2026Q1" in body_text or "2026 Q1" in body_text,
            "V-UX-04: Valuation page must display latest EPS quarter provenance (2026Q1)",
        )
        self.assertIn(
            "2026-07-03",
            body_text,
            "V-UX-04: Static-mode K-line lag banner must surface newer manifest kline date (2026-07-03)",
        )
        self.assertRegex(
            body_text,
            r"(?:forward_consensus|共識|前瞻).{0,10}(?:TTM|歷史|倍數)|倍數(?:口徑|差異|落差)|品質(?:警示|提醒|標記|注意)",
            "V-UX-04: Valuation detail for 2330 must surface quality_flags badge (forward_consensus_vs_ttm_multiple)",
        )

        # Interactive formula breakdown disclosure ("計算明細" / "公式拆解")
        formula_trigger = page.locator(
            "summary:has-text('公式'), summary:has-text('計算明細'), summary:has-text('拆解'), "
            "button:has-text('公式'), button:has-text('計算明細'), button:has-text('拆解')"
        ).first
        self.assertGreater(
            formula_trigger.count(),
            0,
            "V-UX-04: Valuation detail must include interactive '計算明細 / 公式拆解' disclosure",
        )
        disclosure_details = formula_trigger.locator("xpath=ancestor::details[1]")
        has_details = disclosure_details.count() > 0
        is_open = bool(disclosure_details.evaluate("el => Boolean(el.open)")) if has_details else False
        before_len = len(body_text)
        if not is_open:
            formula_trigger.click()
            page.wait_for_timeout(200)
        expanded_text = page.locator("body").inner_text()
        if not is_open:
            self.assertGreater(
                len(expanded_text),
                before_len,
                "V-UX-04: Clicking formula breakdown disclosure must expand calculation details",
            )
        if has_details:
            self.assertTrue(
                disclosure_details.evaluate("el => Boolean(el.open)"),
                "V-UX-04: Formula breakdown <details> disclosure must be open after clicking trigger",
            )
            formula_text = disclosure_details.inner_text()
        else:
            formula_text = expanded_text
        self.assertTrue(
            any(tok in formula_text for tok in ("117.65", "143.79", "48", "20 季", "20季", "股本", "保守", "樂觀", "÷", "×", "乘")),
            "V-UX-04: Formula breakdown disclosure must surface calculation inputs (EPS range / history depth / capital / formula)",
        )

    # V-UX-05: Dynamic price rounding on <NT$10 (7501), standardized "—" nulls (zero bare "-"), mobile inline position pill
    def test_v_ux_05_dynamic_price_rounding_low_price_and_null_consistency(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation?stock_id=7501", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # 7501 bounds are [8.12, 8.85, 9.58, 10.31, 11.04] -> MUST render 2dp/1dp distinct ranges, NEVER collapsed "10–10" or "9 - 10"!
        detail_text = page.locator("body").inner_text()
        self.assertTrue(
            "8.12" in detail_text or "8.85" in detail_text or "9.58" in detail_text,
            "V-UX-05: Sub-NT$10 stock 7501 must render 2-decimal dynamic price bounds (e.g., 8.12 / 8.85 / 9.58)",
        )
        self.assertNotIn("10–10", detail_text)
        self.assertNotIn("10 - 10", detail_text)

        # Zero bare ASCII "-" in valuation cells (all nulls standardized to "—")
        bare_hyphens = page.evaluate(
            """() => {
                const cells = [...document.querySelectorAll('td, .headline-metrics strong, .tier-price')];
                return cells.filter(el => (el.innerText || '').trim() === '-').length;
            }"""
        )
        self.assertEqual(
            bare_hyphens,
            0,
            f"V-UX-05: Found {bare_hyphens} bare ASCII '-' null glyphs; all nulls must use standardized '—'",
        )

    # V-UX-06: Presets (高EPS低估 / 我的自選股), URL query sync surviving reload, +自選 & Watchlist 估值 link
    def test_v_ux_06_presets_url_sync_and_watchlist_integration(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
        page.evaluate("localStorage.setItem('chip_strategy_watchlist_v1', JSON.stringify([{ stock_id: '8358' }]))")
        page.reload(wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        market_table = page.locator(
            ".valuation-board table, table:not(.valuation-matrix):has(thead th:has-text('代碼'))"
        ).first
        rows_before = market_table.locator("tbody tr").count()
        self.assertGreaterEqual(rows_before, 25, f"Expected >= 25 initial valuation rows, got {rows_before}")
        url_before = page.url
        params_before = {k: v for k, v in parse_qs(urlsplit(url_before).query).items() if k != "stock_id"}

        # One-click screening preset buttons (all 3 guaranteed 1..7 matches out of 32 synthetic stocks)
        preset_btn = page.locator("button:has-text('高EPS低估'), button:has-text('我的自選股'), button:has-text('深度折價')")
        self.assertGreater(preset_btn.count(), 0, "V-UX-06: /valuation must provide one-click screening preset buttons")
        preset_btn.first.click()
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        url_after = page.url
        params_after = {k: v for k, v in parse_qs(urlsplit(url_after).query).items() if k != "stock_id"}
        self.assertNotEqual(
            url_after,
            url_before,
            f"V-UX-06: Clicking preset must update URL query params (before={url_before}, after={url_after})",
        )
        self.assertNotEqual(
            params_after,
            params_before,
            f"V-UX-06: URL must sync filter/preset query param beyond stock_id (before={params_before}, after={params_after})",
        )
        rows_after = market_table.locator("tbody tr").count()
        self.assertGreater(rows_after, 0, "V-UX-06: Preset filter should match >= 1 synthetic stock")
        self.assertLess(
            rows_after,
            rows_before,
            f"V-UX-06: Clicking preset must narrow table rows ({rows_after} vs {rows_before})",
        )

        # Reloading the synced URL MUST preserve the filtered state!
        page.reload(wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)
        rows_reloaded = market_table.locator("tbody tr").count()
        self.assertEqual(
            rows_reloaded,
            rows_after,
            f"V-UX-06: Reloading {page.url} must persist preset filter ({rows_reloaded} vs {rows_after})",
        )

        # Watchlist.vue must link to /valuation?stock_id=8358
        page.goto(f"{self._server.base_url}/watchlist", wait_until="networkidle")
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)
        val_link = page.locator("a[href*='/valuation?stock_id=8358']")
        self.assertGreater(
            val_link.count(),
            0,
            "V-UX-06: Watchlist row for 8358 must include a link to /valuation?stock_id=8358",
        )

    # V-UX-07: Valuation Compare Tray (2-5 stocks), UTF-8 BOM CSV export, collapsible review-queue disclosure
    def test_v_ux_07_compare_tray_csv_export_and_review_queue_disclosure(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_clean_page(page, c_err, p_err, h_err)

        # 1) CSV export button exists and triggers a UTF-8 BOM CSV download
        csv_btn = page.locator("button:has-text('CSV'), button:has-text('匯出')")
        self.assertGreater(csv_btn.count(), 0, "V-UX-07: /valuation must provide a CSV export button")
        with page.expect_download(timeout=5000) as dl_info:
            csv_btn.first.click()
        dl = dl_info.value
        dl_path = dl.path()
        self.assertIsNotNone(dl_path)
        raw_bytes = Path(dl_path).read_bytes()
        self.assertTrue(
            raw_bytes.startswith(b"\xef\xbb\xbf"),
            "V-UX-07: Exported valuation CSV must start with UTF-8 BOM (\\ufeff) for Excel zh-TW compatibility",
        )
        csv_text = raw_bytes.decode("utf-8-sig")
        self.assertIn("8358", csv_text)
        self.assertIn("2330", csv_text)

        # 2) Collapsible review-queue disclosure surfaces pending consensus item (示範研究機構 / 8358)
        rq_selectors = (
            "summary:has-text('待審'), summary:has-text('覆核'), summary:has-text('佇列')",
            "button:has-text('待審'), button:has-text('覆核'), button:has-text('佇列')",
            "summary:has-text('共識')",
            "button:has-text('共識'):not(:has-text('覆蓋'))",
        )
        rq_disclosure = None
        for sel in rq_selectors:
            loc = page.locator(sel)
            for idx in range(loc.count()):
                cand = loc.nth(idx)
                if not cand.evaluate("el => Boolean(el.closest('.scenario-switch'))"):
                    rq_disclosure = cand
                    break
            if rq_disclosure is not None:
                break
        self.assertIsNotNone(
            rq_disclosure,
            "V-UX-07: /valuation must provide a collapsible disclosure for /api/valuation/review-queue",
        )
        rq_disclosure.click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        body_text = page.locator("body").inner_text()
        self.assertIn(
            "示範研究機構",
            body_text,
            "V-UX-07: Expanding review-queue disclosure must render pending items from /api/valuation/review-queue",
        )

    def test_v_ux_07_valuation_compare_tray_side_by_side(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page()
        page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(300)
        self._assert_clean_page(page, c_err, p_err, h_err)

        market_table = page.locator(
            ".valuation-board table, table:not(.valuation-matrix):has(thead th:has-text('代碼'))"
        ).first
        board_rows = market_table.locator("tbody tr")
        row_cmp_selector = (
            "button:has-text('比較'), input[type='checkbox'][aria-label*='比較'], "
            "button[aria-label*='比較'], button[title*='比較']"
        )
        selected_sids: list[str] = []
        for idx in range(min(board_rows.count(), 10)):
            row = board_rows.nth(idx)
            ctrl = row.locator(row_cmp_selector).first
            if ctrl.count() == 0:
                continue
            m = re.search(r"\b(\d{4})\b", row.inner_text())
            if not m or m.group(1) in selected_sids:
                continue
            ctrl.click()
            selected_sids.append(m.group(1))
            page.wait_for_timeout(150)
            if len(selected_sids) == 2:
                break

        self.assertEqual(
            len(selected_sids),
            2,
            f"V-UX-07: Valuation table rows must provide compare selection controls for >= 2 distinct stocks (found {selected_sids})",
        )

        # Scope compare tray container STRICTLY outside <table> and never matching row trigger buttons/inputs!
        tray_info = page.evaluate(
            """([sid1, sid2]) => {
                const mainTable = document.querySelector('.valuation-board table')
                    || document.querySelector('table tbody tr:nth-child(5)')?.closest('table');
                const candidates = [
                    ...document.querySelectorAll(
                        'section[aria-label*="比較"], aside[aria-label*="比較"], div[aria-label*="比較"], ' +
                        '[role="region"][aria-label*="比較"], [role="dialog"][aria-label*="比較"], ' +
                        '[class*="compare-tray"], [class*="compare_tray"], [class*="CompareTray"], ' +
                        '[class*="valuation-compare"], section.compare, aside.compare, div.compare-panel'
                    )
                ];
                for (const el of document.querySelectorAll('section, aside, div')) {
                    if (el.closest('table')) continue;
                    const head = el.querySelector('h2, h3, h4, header, strong');
                    const htxt = head ? (head.innerText || '') : '';
                    if (/(?:估值比較|比較清單|已選比較|股票比較|標的比較)/.test(htxt) && !candidates.includes(el)) {
                        candidates.push(el);
                    }
                }
                for (const el of candidates) {
                    if (el.closest('table')) continue;
                    if (mainTable && (el === mainTable || el.contains(mainTable))) continue;
                    const style = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    if (style.display === 'none' || style.visibility === 'hidden' || r.width < 120 || r.height < 40) continue;
                    const txt = el.innerText || '';
                    if (txt.includes(sid1) && txt.includes(sid2)) {
                        return { found: true, tag: el.tagName, text: txt.slice(0, 240) };
                    }
                }
                return { found: false, candidateCount: candidates.length };
            }""",
            selected_sids,
        )
        self.assertTrue(
            tray_info.get("found"),
            f"V-UX-07: Selecting 2 stocks ({selected_sids}) must display a visible Compare Tray outside the table with BOTH stock IDs (got {tray_info})",
        )


if __name__ == "__main__":
    unittest.main()
