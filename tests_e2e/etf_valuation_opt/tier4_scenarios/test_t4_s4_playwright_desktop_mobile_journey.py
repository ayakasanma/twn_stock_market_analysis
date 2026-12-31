"""Tier 4 Scenario 4 — Playwright Headless Chromium Desktop & Mobile End-to-End Journeys.

Tests a zero-mutation `VITE_STATIC_API=true` build served via `SpaStaticHttpServer` across
Desktop (`1440x1000`) and Mobile (`390x844`) viewports on `/`, `/etf-flow` (all 7 tabs),
`/valuation`, `/chart?stock_id=8358&auto=1`, and `/watchlist`, verifying:
- All OCI Playwright smoke anchors (`OPS-C1`)
- Zero console errors, zero page errors, zero HTTP >= 400 errors, zero horizontal overflow
- Cross-page `ChartAnalysis.vue` ETF Card (`ETF-F4/F9/F15`) & Valuation Card (`V-UX-01/04`)
- Cross-page `Watchlist.vue` -> `/valuation` -> `/chart` navigation (`V-UX-06`) & mobile UX (`V-UX-05`)
"""
from __future__ import annotations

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
    launch_chromium,
)


class TestT4S4PlaywrightDesktopMobileJourney(unittest.TestCase):
    """Real-world Desktop (1440x1000) & Mobile (390x844) SPA user journeys."""

    _tmp_dir: Path
    _server: SpaStaticHttpServer
    _pw: Any
    _browser: Any

    @classmethod
    def setUpClass(cls) -> None:
        from playwright.sync_api import sync_playwright

        cls._tmp_dir = Path(tempfile.mkdtemp(prefix="t4_s4_pw_"))
        cls.addClassCleanup(shutil.rmtree, cls._tmp_dir, ignore_errors=True)
        site_dir = cls._tmp_dir / "site"
        clone_static_dist(site_dir)
        build_synthetic_static_site(site_dir / "static-api")
        cls._server = SpaStaticHttpServer(site_dir)
        cls._server.start()
        cls.addClassCleanup(cls._server.stop)
        cls._pw = sync_playwright().start()
        cls.addClassCleanup(cls._pw.stop)
        cls._browser = launch_chromium(cls._pw)
        cls.addClassCleanup(cls._browser.close)

    def _new_page(self, width: int, height: int):
        ctx = self._browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        c_err, p_err, h_err, reqs = attach_strict_page_guards(page, self._server.base_url)
        self.addCleanup(ctx.close)
        return page, c_err, p_err, h_err, reqs

    def _assert_route_clean(
        self,
        page: Any,
        route: str,
        vp_label: str,
        c_err: list[str],
        p_err: list[str],
        h_err: list[tuple[str, int]],
    ) -> None:
        self.assertEqual(c_err, [], f"Console errors on {route} ({vp_label}): {c_err}")
        self.assertEqual(p_err, [], f"Page errors on {route} ({vp_label}): {p_err}")
        self.assertEqual(h_err, [], f"HTTP >=400 errors on {route} ({vp_label}): {h_err}")
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 1, f"Horizontal overflow {overflow}px on {route} ({vp_label})")

    # 1. OPS-C1 Baseline & Post-Optimization Non-Regression: OCI Smoke Anchors + 5-Route Desktop & Mobile Zero-Overflow
    def test_ops_c1_oci_smoke_anchors_and_5_routes_desktop_mobile_zero_overflow(self) -> None:
        for vp_name, w, h in (("desktop", 1440, 1000), ("mobile", 390, 844)):
            page, c_err, p_err, h_err, _reqs = self._new_page(w, h)

            # Route 1: / (Home OCI anchor)
            page.goto(f"{self._server.base_url}/", wait_until="networkidle")
            page.get_by_text("先看資金，再找機會", exact=True).wait_for(timeout=10000)
            self.assertEqual(page.get_by_text("首頁資料載入失敗", exact=False).count(), 0)
            self._assert_route_clean(page, "/", vp_name, c_err, p_err, h_err)

            # Route 2: /chart?stock_id=8358&auto=1 (Chart OCI anchor)
            page.goto(f"{self._server.base_url}/chart?stock_id=8358&auto=1", wait_until="networkidle")
            page.locator("h2", has_text="（8358）").wait_for(timeout=10000)
            page.locator("canvas").first.wait_for(state="attached", timeout=10000)
            self.assertEqual(page.locator(".data-note.error").count(), 0)
            self._assert_route_clean(page, "/chart?stock_id=8358&auto=1", vp_name, c_err, p_err, h_err)

            # Route 3: /etf-flow (ETF OCI anchor + all 7 tabs overflow-checked on BOTH desktop & mobile)
            page.goto(f"{self._server.base_url}/etf-flow", wait_until="networkidle")
            page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)
            etf_body = page.locator("body").inner_text()
            for required_word in ("盤面", "績效", "配息", "退休"):
                self.assertIn(required_word, etf_body, f"OPS-C1 OCI smoke missing '{required_word}' on /etf-flow ({vp_name})")
            non_empty_errs = [t.strip() for t in page.locator(".error").all_inner_texts() if t.strip()]
            self.assertEqual(non_empty_errs, [])
            for tab_label in ("ETF 總覽", "股票反查", "配息日曆", "績效比較", "持股相似度", "退休試算", "精選排序"):
                tab_btn = page.get_by_role("tab", name=tab_label)
                tab_btn.scroll_into_view_if_needed()
                tab_btn.click()
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(150)
                self._assert_route_clean(page, f"/etf-flow [{tab_label}]", vp_name, c_err, p_err, h_err)

            # Route 4: /valuation
            page.goto(f"{self._server.base_url}/valuation", wait_until="networkidle")
            page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
            self._assert_route_clean(page, "/valuation", vp_name, c_err, p_err, h_err)

            # Route 5: /watchlist (with seeded watchlist item)
            page.evaluate("localStorage.setItem('chip_strategy_watchlist_v1', JSON.stringify([{ stock_id: '8358' }]))")
            page.goto(f"{self._server.base_url}/watchlist", wait_until="networkidle")
            page.wait_for_timeout(300)
            self._assert_route_clean(page, "/watchlist", vp_name, c_err, p_err, h_err)

    # 2. ETF-F4 / F9 / F15: ChartAnalysis.vue Per-Stock ETF Card (expand >6 holders, recent_exits, 張 units, deep-links)
    def test_chart_analysis_etf_card_expand_recent_exits_units_and_deep_links(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page(1440, 1000)
        page.goto(f"{self._server.base_url}/chart?stock_id=8358&auto=1", wait_until="networkidle")
        page.locator("h2", has_text="（8358）").wait_for(timeout=10000)
        page.wait_for_timeout(300)
        self._assert_route_clean(page, "/chart?stock_id=8358&auto=1", "desktop", c_err, p_err, h_err)

        etf_card = page.locator(".etf-block, section:has-text('ETF 持倉與進出')").first
        self.assertGreater(etf_card.count(), 0)
        card_text = etf_card.inner_text()

        # 1) Recent exit (00982A) visibly surfaced
        self.assertIn(
            "00982A",
            card_text,
            "ETF-F15: ChartAnalysis ETF card must surface recent_exits ETF (00982A)",
        )
        # 2) Expand toggle beyond 6 holders reveals 7th/8th holders (00929 / 00713)
        expand_btn = etf_card.locator("button:has-text('展開'), button:has-text('全部'), button:has-text('更多')")
        self.assertGreater(expand_btn.count(), 0, "ETF-F15: ChartAnalysis ETF card with 8 holders must provide an expand toggle beyond 6")
        expand_btn.first.click()
        page.wait_for_timeout(200)
        self.assertIn("00713", etf_card.inner_text(), "ETF-F15: Expanding ETF card must reveal all 8 holders including 00713")

        # 3) 張 unit formatting & zero "— 股"
        self.assertIn("張", etf_card.inner_text(), "ETF-F15: ChartAnalysis ETF card must format share changes in 張 units")
        self.assertNotIn("— 股", etf_card.inner_text())

        # 4) Deep-link to /etf-flow with stock query param (not bare /etf-flow)
        deep_links = etf_card.locator("a[href*='/etf-flow?']")
        self.assertGreater(
            deep_links.count(),
            0,
            "ETF-F9/F15: ChartAnalysis ETF card must deep-link to /etf-flow?tab=stock-lookup&stock_id=8358 or /etf-flow?etf=...",
        )

    # 3. Mobile 390x844 Valuation inline position pill (V-UX-05) & Watchlist -> Valuation -> Chart journey (V-UX-06)
    def test_mobile_valuation_position_pill_and_watchlist_roundtrip(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page(390, 844)
        page.goto(f"{self._server.base_url}/valuation?stock_id=7501", wait_until="networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        page.wait_for_timeout(300)
        self._assert_route_clean(page, "/valuation?stock_id=7501", "mobile", c_err, p_err, h_err)

        # On mobile (390px), current price position indicator must remain visible (no uncontracted class names!)
        marker_probe = page.evaluate(
            """() => {
                for (const el of document.querySelectorAll('.price-marker')) {
                    const s = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    if (s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10) {
                        return { visible: true, source: 'price-marker', text: (el.innerText || '').trim() };
                    }
                }
                const posRe = /(?:目前[^\\n]{0,8}9\\.4[0-9]?|目前[^\\n]{0,8}9\\.5|位於[^\\n]{0,12}(?:特價|便宜|合理|偏高|昂貴|瘋狂|段|區間)|距合理[^\\n]{0,14}%|位階[^\\n]{0,14}(?:%|合理|段))/;
                for (const el of document.querySelectorAll('div, span, p, small, em, strong')) {
                    if (el.closest('.quote-box') || el.closest('table') || el.closest('.valuation-toolbar')) continue;
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 10 || r.height <= 10 || r.height > 140) continue;
                    const txt = (el.innerText || '').trim();
                    if (txt.length <= 120 && posRe.test(txt)) {
                        return { visible: true, source: 'semantic-pill', text: txt };
                    }
                }
                return { visible: false };
            }"""
        )
        self.assertTrue(
            marker_probe.get("visible"),
            f"V-UX-05: On mobile (390x844), current price position indicator/pill must be visible (not display:none); got {marker_probe}",
        )

        # Watchlist -> Valuation link navigation
        page.evaluate("localStorage.setItem('chip_strategy_watchlist_v1', JSON.stringify([{ stock_id: '8358' }]))")
        page.goto(f"{self._server.base_url}/watchlist", wait_until="networkidle")
        page.wait_for_timeout(300)
        val_link = page.locator("a[href*='/valuation?stock_id=8358']").first
        self.assertGreater(val_link.count(), 0, "V-UX-06: Watchlist must link 8358 to /valuation?stock_id=8358")
        val_link.click()
        page.wait_for_url("**/valuation**", timeout=10000)
        page.wait_for_load_state("networkidle")
        page.get_by_text("台股價值估值總表", exact=True).wait_for(timeout=10000)
        self.assertIn("/valuation", page.url)
        self.assertIn("stock_id=8358", page.url)
        self._assert_route_clean(page, "/valuation?stock_id=8358", "mobile", c_err, p_err, h_err)

    # 4. ETF-F9 Deep-Link Journey: /etf-flow?tab=stock-lookup&stock_id=8358 -> /chart?stock_id=8358
    def test_etf_deep_link_stock_lookup_to_chart_journey(self) -> None:
        page, c_err, p_err, h_err, _reqs = self._new_page(1440, 1000)
        deep_url = "/etf-flow?tab=stock-lookup&stock_id=8358"
        page.goto(f"{self._server.base_url}{deep_url}", wait_until="networkidle")
        page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=10000)
        page.wait_for_timeout(400)
        self._assert_route_clean(page, deep_url, "desktop", c_err, p_err, h_err)

        lookup_tab = page.get_by_role("tab", name="股票反查")
        self.assertEqual(
            lookup_tab.get_attribute("aria-selected"),
            "true",
            f"ETF-F9: {deep_url} must open 股票反查 tab directly",
        )
        # Scope strictly to the left lookup pane (EXCLUDING aside.etf-stock-ideas which already lists 8358!)
        left_lookup = page.locator(
            "#etf-panel-stock-lookup section:has(form), .etf-stock-lookup-layout > section"
        ).first
        self.assertGreater(left_lookup.count(), 0, "ETF-F9: Expected stock-lookup main panel")
        active_selection = left_lookup.locator(".etf-stock-selected, .etf-stock-summary-grid")
        self.assertGreater(
            active_selection.count(),
            0,
            "ETF-F9: Deep-linked stock_id=8358 must auto-populate active selection/summary in 股票反查",
        )
        left_text = left_lookup.inner_text()
        self.assertIn(
            "8358",
            left_text,
            f"ETF-F9: Deep-linked stock_id=8358 must render inside left lookup pane, got:\n{left_text}",
        )

        # Follow clickable link to /chart?stock_id=8358 and verify end-to-end chart load
        chart_link = left_lookup.locator("a[href*='/chart?stock_id=8358']").first
        self.assertGreater(
            chart_link.count(),
            0,
            "ETF-F9: Stock-lookup panel for 8358 must provide clickable link to /chart?stock_id=8358",
        )
        chart_link.click()
        page.locator("h2", has_text="（8358）").wait_for(timeout=10000)
        page.locator("canvas").first.wait_for(state="attached", timeout=10000)
        self.assertIn("/chart", page.url)
        self.assertIn("stock_id=8358", page.url)
        self._assert_route_clean(page, "/chart?stock_id=8358", "desktop", c_err, p_err, h_err)


if __name__ == "__main__":
    unittest.main()
