"""Tier 5 White-Box Adversarial Tests — ETF Frontend & Live-API Playwright Hardening.

Covers empirically discovered bugs & coverage gaps:
- ETF-BUG-1 / ETF-BUG-2 / ETF-BUG-3 (ETF-GAP-2):
  - Switching from `/etf-flow?tab=dividends&etf=0056` -> Tab 1 immediately fetches `/api/etf/0056/diff` and renders real `每日持股明細` rows.
  - Switching from `/etf-flow?tab=performance&etf=009999` -> Tab 1 cleanly recovers to a valid ETF detail panel (never blank).
  - Clicking a newly-listed 0-holding toolkit ETF (`00999A`) in Tab 5 switches to Tab 1 with zero HTTP 404s and zero red alert banners.
- ETF-BUG-4 UI (ETF-GAP-3):
  - Tab 6 (`持股相似度`) quick-select chips & auto-partner exclude `low_weight_coverage` pairs and land directly on a ready same-date partner.
- ETF-GAP-6:
  - `EtfPerformanceChart.vue` excludes 1-point series cleanly, renders `"改看價格報酬曲線"` on missing `total_index` -> 1-click switch draws SVG lines, crosshair hover readout updates, and 0px desktop/mobile overflow.
- ETF-GAP-1 (ETF-BUG-5 + ETF-BUG-6):
  - Live-API (`VITE_STATIC_API=false`) dynamic build proxied to real `uvicorn` backend covering all 7 tabs with 0 errors & 0px desktop/mobile overflow, Tab 3 lookup of held no-KLine stock `6805` falling back to `GET /api/etf/stock/6805`, `"回補持股歷史"` on Tab 2 invoking `POST /api/etf/ensure-history-job` + polling `/api/jobs/{id}` + scoped error rendering without Tab 1 leakage, and Tab 6 diff load failure scoped inside Tab 6 without leaking to Tab 1!
- ETF-R2-BUG-1 / ETF-R2-GAP-1 & ETF-R2-BUG-2 UI:
  - Tab 2 `flow-ranking?days=20` HTTP 500 renders inline `.etf-inline-alert` + `"重試"` inside Tab 2's ranking card with zero `.error` class and zero leakage onto Tab 1, and recovers cleanly on retry.
  - Tab 1 `0056` diff HTTP 500 renders `.etf-workbench__alert`, and switching to healthy cached `0050` immediately clears `.etf-workbench__alert`.
  - `"同步最新 ETF 持股"` (`POST /api/etf/load-holdings`) job failure renders inside `.etf-manual-actions .error` without leaking to Tab 1.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import sync_playwright
from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import (
    LiveFastApiServer,
    SpaLiveApiProxyServer,
    SpaStaticHttpServer,
    attach_strict_page_guards,
    build_synthetic_static_site,
    clone_static_dist,
    get_cached_dynamic_frontend_dist,
    launch_chromium,
)
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    build_combined_export_db,
    finalize_sqlite_file,
    open_db_session,
)


class TestT5EtfFrontendAndLiveApiAdversarial(unittest.TestCase):
    """Playwright adversarial regressions across static-mode and live-API (`VITE_STATIC_API=false`) ETF flows."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="t5_etf_pw_")
        cls.addClassCleanup(cls._tmp.cleanup)
        tmp_root = Path(cls._tmp.name)

        # 1) Static SPA + adversarial synthetic site (00999A 0-holding, 00997A low-cov, 00995A 1pt, 00996A price-only)
        cls.static_site_dir = tmp_root / "static_site"
        clone_static_dist(cls.static_site_dir)
        build_synthetic_static_site(cls.static_site_dir / "static-api")
        cls._augment_adversarial_static_toolkit(cls.static_site_dir / "static-api")
        cls.static_server = SpaStaticHttpServer(cls.static_site_dir)
        cls.static_base = cls.static_server.start()
        cls.addClassCleanup(cls.static_server.stop)

        # 2) Live-API (`VITE_STATIC_API=false`) SPA + real uvicorn backed by isolated combined DB with no-KLine held 6805
        cls.live_db_path = tmp_root / "live_etf.db"
        build_combined_export_db(cls.live_db_path)
        with open_db_session(cls.live_db_path) as db:
            db.execute(
                text(
                    """
                    INSERT OR REPLACE INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('6805', '富世達', '電子零組件業', 'twse')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT OR REPLACE INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                    VALUES
                      ('2026-06-29', '00981A', '6805', '富世達', 5.0, 20000, '2026-06-29T18:00:00'),
                      ('2026-06-30', '00981A', '6805', '富世達', 6.5, 30000, '2026-06-30T18:00:00')
                    """
                )
            )
            db.commit()
        finalize_sqlite_file(cls.live_db_path)

        cls.dyn_dist = get_cached_dynamic_frontend_dist()
        cls.api_server = LiveFastApiServer(cls.live_db_path)
        cls.api_server.start()
        cls.addClassCleanup(cls.api_server.stop)

        cls.live_server = SpaLiveApiProxyServer(cls.dyn_dist, cls.api_server.port)
        cls.live_base = cls.live_server.start()
        cls.addClassCleanup(cls.live_server.stop)

        # 3) Shared headless Chromium
        cls._pw_cm = sync_playwright()
        cls._pw = cls._pw_cm.start()
        cls.addClassCleanup(cls._pw_cm.__exit__, None, None, None)
        cls.browser = launch_chromium(cls._pw)
        cls.addClassCleanup(cls.browser.close)

    @staticmethod
    def _augment_adversarial_static_toolkit(static_api_dir: Path) -> None:
        tk_path = static_api_dir / "api_etf_toolkit.json"
        ov_path = static_api_dir / "api_etf_overview.json"
        tk = json.loads(tk_path.read_text(encoding="utf-8"))
        ov = json.loads(ov_path.read_text(encoding="utf-8"))

        # Add 00999A (newly-listed 0-holding ETF: present in toolkit, absent from overview/diff!)
        tk["performance"]["items"].append(
            {
                "etf_id": "00999A",
                "name": "主動新掛牌零持股",
                "is_active": True,
                "status": "ready",
                "freshness": "current",
                "latest_close": 15.2,
                "last_date": "2026-06-30",
                "first_date": "2026-05-04",
                "trading_days": 40,
                "estimated_units_market_value_twd": 2.5e9,
                "dividend_data_status": "ready",
                "has_trailing_distribution": False,
                "distribution_events_365d": 0,
                "trailing_cash_distribution_twd": 0.0,
                "trailing_cash_distribution_yield_pct": 0.0,
                "distribution_frequency": None,
                "return_basis": "cash_distribution_total_return",
                "returns": {"1m": {"price_pct": 3.5, "total_return_pct": 3.5}},
                "weekly_series": [
                    ["2026-05-08", 14.5, 14.5],
                    ["2026-06-05", 14.9, 14.9],
                    ["2026-06-30", 15.2, 15.2],
                ],
                "best_similarity_matches": [],
            }
        )
        # Add 00995A (1-point weekly_series) & 00996A (missing total_index -> price-only fallback test)
        tk["performance"]["items"].append(
            {
                "etf_id": "00995A",
                "name": "單點測試ETF",
                "is_active": True,
                "status": "limited",
                "freshness": "current",
                "latest_close": 10.0,
                "last_date": "2026-06-30",
                "first_date": "2026-06-30",
                "trading_days": 1,
                "returns": {},
                "weekly_series": [["2026-06-30", 10.0, 10.0]],
                "best_similarity_matches": [],
            }
        )
        tk["performance"]["items"].append(
            {
                "etf_id": "00996A",
                "name": "無含息曲線ETF",
                "is_active": True,
                "status": "ready",
                "freshness": "current",
                "latest_close": 22.0,
                "last_date": "2026-06-30",
                "first_date": "2026-01-05",
                "trading_days": 120,
                "return_basis": "unadjusted_price_return",
                "returns": {"1m": {"price_pct": 5.0, "total_return_pct": None}},
                "weekly_series": [
                    ["2026-01-09", 20.0, None],
                    ["2026-03-06", 20.8, None],
                    ["2026-05-08", 21.4, None],
                    ["2026-06-30", 22.0, None],
                ],
                "best_similarity_matches": [],
            }
        )
        # Add poisoned low-coverage 00997A in overview & similarity.pairs AND stuff it first in 0050.best_similarity_matches
        # to verify frontend EtfToolSuite.vue defense-in-depth (ETF-BUG-4 UI)
        ov["items"].append(
            {
                "etf_id": "00997A",
                "name": "低覆蓋測試ETF",
                "is_active": True,
                "as_of": "2026-06-30",
                "holding_count": 1,
                "is_baseline": True,
                "net_buy_value": None,
                "changed_count": 0,
            }
        )
        tk["performance"]["items"].append(
            {
                "etf_id": "00997A",
                "name": "低覆蓋測試ETF",
                "is_active": True,
                "status": "ready",
                "freshness": "current",
                "latest_close": 12.0,
                "last_date": "2026-06-30",
                "returns": {},
                "weekly_series": [["2026-06-19", 11.8, 11.8], ["2026-06-30", 12.0, 12.0]],
                "best_similarity_matches": [],
            }
        )
        tk["similarity"]["pairs"].insert(
            0,
            {
                "left_etf_id": "0050",
                "right_etf_id": "00997A",
                "left_holding_date": "2026-06-30",
                "right_holding_date": "2026-06-30",
                "quality": "low_weight_coverage",
                "left_weight_coverage_pct": 98.0,
                "right_weight_coverage_pct": 15.0,
                "weighted_overlap_pct": 100.0,
                "cosine_similarity_pct": 100.0,
                "holding_jaccard_pct": 50.0,
                "common_holding_count": 1,
                "union_holding_count": 2,
                "top_common_holdings": [],
            },
        )
        for item in tk["performance"]["items"]:
            if item.get("etf_id") == "0050":
                existing = list(item.get("best_similarity_matches") or [])
                item["best_similarity_matches"] = [
                    {"etf_id": "00997A", "weighted_overlap_pct": 100.0},
                    *existing,
                ]
        tk_path.write_text(json.dumps(tk, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        ov_path.write_text(json.dumps(ov, ensure_ascii=False, allow_nan=False), encoding="utf-8")

    def _assert_zero_overflow(self, page, label: str) -> None:
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 0, f"Horizontal overflow {overflow}px on {label}")

    def test_etf_bug1_bug2_bug3_cross_tab_diff_hydration_unknown_recovery_and_zero_holding_guard(self) -> None:
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, requested = attach_strict_page_guards(page, self.static_base)

            # (a) ETF-BUG-1: /etf-flow?tab=dividends&etf=0056 -> switch to Tab 1 MUST fetch 0056 diff & render rows
            page.goto(f"{self.static_base}/etf-flow?tab=dividends&etf=0056", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-dividends", timeout=10000)
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertTrue(
                any("api_etf_0056_diff.json" in url for url in requested),
                f"ETF-BUG-1: expected 0056 diff fetch after switching from dividends tab; requested={requested}",
            )
            detail_head = page.locator(".etf-detail-head").inner_text()
            self.assertIn("0056", detail_head)
            diff_summary = page.locator(".etf-detail-panel details summary").filter(has_text="每日持股明細").first
            diff_summary.click()
            diff_details = diff_summary.locator("xpath=ancestor::details[1]")
            diff_rows_count = diff_details.locator("tbody tr").count()
            self.assertGreater(diff_rows_count, 0, "ETF-BUG-1: 每日持股明細 must render real holding rows")
            self.assertNotIn("持股異動資料會顯示在這裡", diff_details.inner_text())

            # (b) ETF-BUG-2: /etf-flow?tab=performance&etf=009999 -> switch to Tab 1 MUST recover (never blank!)
            page.goto(f"{self.static_base}/etf-flow?tab=performance&etf=009999", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-performance", timeout=10000)
            page.click("#etf-tab-decision")
            page.wait_for_selector(".etf-detail-head", timeout=10000)
            page.wait_for_load_state("networkidle")
            panel_text = page.locator(".etf-detail-panel").inner_text()
            self.assertNotIn("選一檔 ETF 開始判讀", panel_text)

            # (c) ETF-BUG-3: Clicking newly-listed 0-holding ETF 00999A in Tab 5 MUST emit zero 404s and zero red alerts
            page.click("#etf-tab-performance")
            page.wait_for_selector("#etf-panel-performance", timeout=10000)
            slot1 = page.locator(".etf-perf-slots select").first
            slot1.select_option("00999A")
            page.locator("button.etf-link-button", has_text="00999A").first.click()
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertFalse(
                any("00999A" in url for url in requested),
                f"ETF-BUG-3: must not request diff for 0-holding ETF 00999A; requested={requested}",
            )
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)
            self.assertEqual(http_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()

    def test_etf_bug4_ui_similarity_quick_jump_and_chips_exclude_low_coverage(self) -> None:
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.static_base)

            page.goto(f"{self.static_base}/etf-flow?tab=similarity&etf=0050", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-similarity", timeout=10000)
            page.wait_for_selector(".etf-similarity-scores", timeout=10000)

            panel_text = page.locator("#etf-panel-similarity").inner_text()
            self.assertNotIn("持股權重覆蓋不足 60%", panel_text)
            chips_text = page.locator(".etf-best-matches").inner_text()
            self.assertNotIn("00997A", chips_text, f"Low-coverage ETF leaked into chips: {chips_text}")
            right_select_val = page.locator(".etf-pair-selectors select").nth(1).input_value()
            self.assertNotEqual(right_select_val, "00997A")
            self.assertIn(right_select_val, {"00981A", "0056"})

            self.assertEqual(http_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()

    def test_etf_gap6_perf_chart_one_point_missing_total_return_switch_and_crosshair(self) -> None:
        for vp_name, vp in (("desktop", {"width": 1440, "height": 1000}), ("mobile", {"width": 390, "height": 844})):
            ctx = self.browser.new_context(viewport=vp)
            try:
                page = ctx.new_page()
                console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.static_base)

                page.goto(f"{self.static_base}/etf-flow?tab=performance", wait_until="networkidle")
                page.wait_for_selector("#etf-panel-performance", timeout=10000)

                # Select ONLY 00995A (1pt) and 00996A (missing total_index); clear slots 3..5
                selects = page.locator(".etf-perf-slots select")
                selects.nth(0).select_option("00996A")
                selects.nth(1).select_option("00995A")
                for idx in range(2, 5):
                    selects.nth(idx).select_option("")

                # Total-return mode shows excluded chips AND 1-click "改看價格報酬曲線" button
                switch_btn = page.locator("button.etf-perf-curve__switch", has_text="改看價格報酬曲線")
                switch_btn.wait_for(state="visible", timeout=5000)
                excluded_text = page.locator(".etf-perf-curve__excluded").inner_text()
                self.assertIn("00995A", excluded_text)
                self.assertIn("00996A", excluded_text)

                # Click 1-click switch -> SVG curve renders for 00996A while 00995A remains excluded as 1-point
                switch_btn.click()
                svg = page.locator("svg.etf-perf-curve__svg")
                svg.wait_for(state="visible", timeout=5000)
                self.assertGreaterEqual(page.locator("svg.etf-perf-curve__svg path.etf-perf-curve__line").count(), 1)
                self.assertIn("00995A", page.locator(".etf-perf-curve__excluded").inner_text())

                # Hover crosshair on SVG and verify finite readout
                box = svg.bounding_box()
                self.assertIsNotNone(box)
                page.mouse.move(box["x"] + box["width"] * 0.45, box["y"] + box["height"] * 0.5)
                readout_text = page.locator(".etf-perf-curve__readout").inner_text()
                self.assertIn("00996A", readout_text)
                self.assertIn("%", readout_text)
                self.assertNotIn("NaN", readout_text)
                self._assert_zero_overflow(page, f"perf-chart-{vp_name}")

                self.assertEqual(http_errors, [])
                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                ctx.close()

    def test_etf_gap1_live_api_all_7_tabs_no_kline_stock_fallback_and_ensure_history_job_scoping(self) -> None:
        # (a) Walk ALL 7 tabs in dynamic VITE_STATIC_API=false mode against real uvicorn on Desktop & Mobile
        for vp_name, vp in (("desktop", {"width": 1440, "height": 1000}), ("mobile", {"width": 390, "height": 844})):
            ctx = self.browser.new_context(viewport=vp)
            try:
                page = ctx.new_page()
                console_errors, page_errors, http_errors, requested = attach_strict_page_guards(page, self.live_base)
                page.goto(f"{self.live_base}/etf-flow", wait_until="networkidle")
                page.wait_for_selector("#etf-panel-decision", timeout=10000)

                body_text = page.locator("body").inner_text()
                for anchor in ("ETF 探索工作台", "盤面", "績效", "配息", "退休"):
                    self.assertIn(anchor, body_text)
                self.assertTrue(any("/api/etf/recommendations" in u for u in requested))
                self.assertFalse(any("/static-api/" in u for u in requested), "Dynamic build must not hit /static-api/")

                for tab_id in ("decision", "overview", "stock-lookup", "dividends", "performance", "similarity", "retirement"):
                    page.click(f"#etf-tab-{tab_id}")
                    page.wait_for_selector(f"#etf-panel-{tab_id}", timeout=10000)
                    page.wait_for_load_state("networkidle")
                    if tab_id == "similarity":
                        page.wait_for_selector("#etf-panel-similarity .etf-similarity-scores", timeout=10000)
                        self.assertNotIn("揭露日不一致", page.locator("#etf-panel-similarity").inner_text())
                    self._assert_zero_overflow(page, f"live-etf-{tab_id}-{vp_name}")
                    non_empty_errors = [
                        t.strip() for t in page.locator(".error").all_inner_texts() if t.strip()
                    ]
                    self.assertEqual(non_empty_errors, [], f"Unexpected .error on {tab_id}: {non_empty_errors}")

                self.assertEqual(http_errors, [])
                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                ctx.close()

        # (b) ETF-BUG-6: Live Tab 3 lookup of held no-KLine stock 6805 -> /analysis 404 -> fallback GET /api/etf/stock/6805
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors: list[str] = []
            page_errors: list[str] = []
            requested: list[str] = []
            unexpected_http_errors: list[tuple[str, int]] = []
            expect_diff_500 = False

            def _on_response(resp) -> None:
                if resp.status < 400:
                    return
                if resp.status == 404 and "/api/stocks/6805/analysis" in resp.url:
                    return
                if expect_diff_500 and resp.status == 500 and "/api/etf/" in resp.url and "/diff" in resp.url:
                    return
                unexpected_http_errors.append((resp.url, resp.status))

            def _guard_external(route) -> None:
                url = route.request.url
                if url.startswith(self.live_base) or url.startswith("data:") or url.startswith("blob:"):
                    route.continue_()
                else:
                    route.abort("blockedbyclient")

            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("request", lambda req: requested.append(req.url))
            page.on("response", _on_response)
            page.route("**/*", _guard_external)

            page.goto(f"{self.live_base}/etf-flow?tab=stock-lookup&stock_id=6805", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-stock-lookup", timeout=10000)
            page.wait_for_function(
                "() => (document.querySelector('#etf-panel-stock-lookup')?.innerText || '').includes('00981A')",
                timeout=10000,
            )
            self.assertTrue(any("/api/stocks/6805/analysis" in u for u in requested))
            self.assertTrue(any("/api/etf/stock/6805" in u for u in requested))
            lookup_text = page.locator("#etf-panel-stock-lookup").inner_text()
            self.assertIn("6805", lookup_text)
            self.assertIn("00981A", lookup_text)
            self.assertNotIn("股票反查失敗", lookup_text)
            self.assertEqual(page_errors, [])

            # (c) ETF-BUG-5a: "回補持股歷史" on Tab 2 calls POST /api/etf/ensure-history-job + polls /api/jobs/{id}
            #     and renders job failure in .etf-manual-actions .error without leaking onto Tab 1!
            job_posts: list[str] = []
            job_polls: list[str] = []

            def _mock_ensure_job(route):
                job_posts.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"job_id": "t5-etf-job-fail", "status": "pending"}),
                )

            def _mock_poll_job(route):
                job_polls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "job_id": "t5-etf-job-fail",
                            "status": "failed",
                            "message": "failed",
                            "error": "simulated backfill failure",
                        }
                    ),
                )

            page.route("**/api/etf/ensure-history-job*", _mock_ensure_job)
            page.route("**/api/jobs/t5-etf-job-fail*", _mock_poll_job)

            page.click("#etf-tab-overview")
            page.wait_for_selector("#etf-panel-overview", timeout=10000)
            page.locator("details.etf-operations summary").click()
            page.locator(".etf-manual-actions button", has_text="回補持股歷史").click()
            page.locator(".etf-manual-actions .error", has_text="simulated backfill failure").wait_for(
                state="visible", timeout=10000
            )
            self.assertTrue(job_posts, "Expected POST /api/etf/ensure-history-job")
            self.assertTrue(job_polls, "Expected GET /api/jobs/t5-etf-job-fail polling")
            self.assertFalse(
                any(u.endswith("/api/etf/ensure-history") for u in requested),
                "Must NOT call legacy synchronous /api/etf/ensure-history",
            )

            # Switch to Tab 1 -> await networkidle so Tab 1's 00999A diff caches with HTTP 200 before arming Step (d)'s 500 mock
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # (d) ETF-BUG-5b: Tab 6 diff load failure renders inline inside Tab 6,
            #     NEVER leaks to Tab 1, and recovers cleanly via inline "重試"!
            page.unroute("**/api/etf/ensure-history-job*")
            page.unroute("**/api/jobs/t5-etf-job-fail*")
            diff_500_reqs: list[str] = []
            expect_diff_500 = True

            def _mock_diff_500(route):
                diff_500_reqs.append(route.request.url)
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"detail": "simulated similarity diff 500"}),
                )

            page.route("**/api/etf/*/diff*", _mock_diff_500)
            page.click("#etf-tab-similarity")
            page.wait_for_selector("#etf-panel-similarity", timeout=10000)
            page.wait_for_selector("#etf-panel-similarity .etf-similarity-scores", timeout=10000)
            self.assertNotIn("揭露日不一致", page.locator("#etf-panel-similarity").inner_text())

            expand_btn = page.locator("#etf-panel-similarity button", has_text="載入完整共同持股與兩檔獨有持股")
            expand_btn.wait_for(state="visible", timeout=10000)
            expand_btn.click()

            inline_alert = page.locator("#etf-panel-similarity .etf-inline-alert", has_text="完整持股明細載入失敗")
            inline_alert.wait_for(state="visible", timeout=10000)
            self.assertTrue(diff_500_reqs, "Expected at least one intercepted /api/etf/*/diff HTTP 500 request")
            self.assertTrue(
                any("/api/etf/0050/diff" in u for u in diff_500_reqs)
                and any("/api/etf/00981A/diff" in u for u in diff_500_reqs),
                f"Expected uncached (0050, 00981A) diff 500 requests; got {diff_500_reqs}",
            )

            # Switch to Tab 1 -> Tab 6 diff failure MUST NOT leak to .etf-workbench__alert
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # Unroute 500, return to Tab 6, click inline "重試" -> alert clears & unique holdings render
            page.unroute("**/api/etf/*/diff*", _mock_diff_500)
            expect_diff_500 = False
            page.click("#etf-tab-similarity")
            page.wait_for_selector("#etf-panel-similarity", timeout=10000)
            inline_alert.wait_for(state="visible", timeout=10000)
            inline_alert.locator("button", has_text="重試").click()
            inline_alert.wait_for(state="hidden", timeout=10000)
            expand_btn.wait_for(state="hidden", timeout=10000)
            page.wait_for_selector("#etf-panel-similarity .etf-unique-holdings-grid", timeout=10000)
            self.assertEqual(page.locator("#etf-panel-similarity .etf-inline-alert").count(), 0)
            self.assertEqual(unexpected_http_errors, [])
            self.assertEqual([e for e in console_errors if "404" not in e and "500" not in e], [])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()

    def test_etf_bug4_live_cold_load_and_quick_jump_upgrade_cross_date_partner(self) -> None:
        """ETF-BUG-4 live regression: cold-load toolkit arrival & warm Tab 1 quick-jump auto-upgrade
        cross-date pairs to same-date ready partners while preserving manual cross-date selections across refresh.
        """
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.live_base)

            # 1) Cold-load on Tab 3 (stock-lookup does NOT fetch /api/etf/toolkit), so EtfToolSuite mounts with
            #    overview only and deterministically seeds cross-date (0050@06-30, 0051@06-29) before toolkit loads.
            page.goto(f"{self.live_base}/etf-flow?tab=stock-lookup", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-stock-lookup", timeout=10000)

            page.click("#etf-tab-similarity")
            page.wait_for_selector("#etf-panel-similarity", timeout=10000)
            page.wait_for_selector("#etf-panel-similarity .etf-similarity-scores", timeout=10000)
            page.wait_for_load_state("networkidle")

            panel_text = page.locator("#etf-panel-similarity").inner_text()
            self.assertNotIn("揭露日不一致", panel_text)
            selects = page.locator("#etf-panel-similarity .etf-pair-selectors select")
            self.assertEqual(selects.nth(0).input_value(), "0050")
            self.assertEqual(selects.nth(1).input_value(), "00981A")
            expand_btn = page.locator("#etf-panel-similarity button", has_text="載入完整共同持股與兩檔獨有持股")
            expand_btn.wait_for(state="visible", timeout=10000)

            # 2) Manual cross-date dropdown pick (0050, 0051) -> cross-date warning & preview button render,
            #    and clicking header "重新整理" (refreshAll) MUST NOT hijack the user's manual selection!
            selects.nth(1).select_option("0051")
            preview_btn = page.locator("#etf-panel-similarity button", has_text="開啟跨日預覽（附日期落差警示）")
            preview_btn.wait_for(state="visible", timeout=10000)
            self.assertIn("兩檔持股揭露日不一致", page.locator("#etf-panel-similarity").inner_text())

            preview_btn.click()
            page.wait_for_selector("#etf-panel-similarity .etf-cross-date-banner", timeout=10000)
            page.wait_for_selector("#etf-panel-similarity .etf-similarity-scores", timeout=10000)

            page.locator("header.etf-page-head button.etf-refresh-btn").click()
            page.wait_for_load_state("networkidle")
            page.wait_for_function(
                "() => !document.querySelector('header.etf-page-head button.etf-refresh-btn')?.disabled",
                timeout=10000,
            )
            self.assertEqual(selects.nth(0).input_value(), "0050")
            self.assertEqual(selects.nth(1).input_value(), "0051")
            page.locator("#etf-panel-similarity .etf-cross-date-banner").wait_for(state="visible", timeout=10000)

            # 3) Warm Tab 1 quick-jump on 0051 (2026-06-29): EtfToolSuite remounts with toolkit already loaded,
            #    initializes (0050, 00981A), then focusRequest switches left to 0051 -> MUST upgrade right away
            #    from cross-date 00981A/0050 to same-date 2026-06-29 ready partner 00939!
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.locator("#etf-panel-decision .etf-search input[type='search']").fill("0051")
            page.locator("#etf-panel-decision .etf-result__select", has_text="0051").first.click()
            page.wait_for_function(
                "() => (document.querySelector('.etf-detail-head')?.innerText || '').includes('0051')",
                timeout=10000,
            )
            page.locator("#etf-panel-decision .etf-detail-jumps button", has_text="持股相似度").click()
            page.wait_for_selector("#etf-panel-similarity", timeout=10000)
            page.wait_for_selector("#etf-panel-similarity .etf-similarity-scores", timeout=10000)
            page.wait_for_load_state("networkidle")

            jump_panel_text = page.locator("#etf-panel-similarity").inner_text()
            self.assertNotIn("揭露日不一致", jump_panel_text)
            self.assertEqual(selects.nth(0).input_value(), "0051")
            self.assertEqual(selects.nth(1).input_value(), "00939")

            self.assertEqual(http_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()

    def test_etf_r2_bug1_and_bug2_tab2_ranking_error_scoping_tab1_diff_lifecycle_and_load_holdings_ui(self) -> None:
        """ETF-R2-BUG-1 & ETF-R2-BUG-2 live UI regression:
        1) Tab 2 flow-ranking 500 renders inline alert + retry inside Tab 2, never leaks to Tab 1, and clears on retry.
        2) Tab 1 0056 diff 500 shows alert on 0056 and immediately clears when switching to healthy cached 0050.
        3) Live '同步最新 ETF 持股' failed job renders in .etf-manual-actions .error without leaking to Tab 1.
        """
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors: list[str] = []
            page_errors: list[str] = []
            unexpected_http_errors: list[tuple[str, int]] = []
            expect_ranking_500 = False
            expect_0056_diff_500 = False

            def _on_response(resp) -> None:
                if resp.status < 400:
                    return
                if expect_ranking_500 and resp.status == 500 and "/api/etf/flow-ranking" in resp.url and "days=20" in resp.url:
                    return
                if expect_0056_diff_500 and resp.status == 500 and "/api/etf/0056/diff" in resp.url:
                    return
                unexpected_http_errors.append((resp.url, resp.status))

            def _guard_external(route) -> None:
                url = route.request.url
                if url.startswith(self.live_base) or url.startswith("data:") or url.startswith("blob:"):
                    route.continue_()
                else:
                    route.abort("blockedbyclient")

            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("response", _on_response)
            page.route("**/*", _guard_external)

            # (a) Tab 2 flow-ranking 20d HTTP 500 -> inline alert + retry inside Tab 2 ranking card, ZERO Tab 1 leak
            ranking_500_hits: list[str] = []

            def _mock_ranking_500(route):
                ranking_500_hits.append(route.request.url)
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"detail": "simulated ranking 20d 500"}),
                )

            page.goto(f"{self.live_base}/etf-flow?tab=overview", wait_until="networkidle")
            page.wait_for_selector("#etf-panel-overview", timeout=10000)

            expect_ranking_500 = True
            page.route("**/api/etf/flow-ranking*days=20*", _mock_ranking_500)
            ranking_card = page.locator("#etf-panel-overview section.etf-tool-card").filter(
                has_text="跨 ETF 經理人持股調整"
            ).first
            ranking_card.locator(".etf-ranking-controls select").select_option("20")

            ranking_alert = ranking_card.locator(".etf-inline-alert")
            ranking_alert.wait_for(state="visible", timeout=10000)
            self.assertTrue(ranking_500_hits, "Expected intercepted HTTP 500 on /api/etf/flow-ranking?days=20")
            self.assertIn("持股調整排行載入失敗", ranking_alert.inner_text())
            self.assertEqual(ranking_alert.locator("button", has_text="重試").count(), 1)
            self.assertEqual(ranking_card.locator(".error").count(), 0)

            # Switch to Tab 1 -> ZERO leaked .etf-workbench__alert
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # Return to Tab 2, unroute 500, click inline "重試" -> inline alert hides & ranking columns return
            page.click("#etf-tab-overview")
            page.wait_for_selector("#etf-panel-overview", timeout=10000)
            ranking_alert.wait_for(state="visible", timeout=10000)
            page.unroute("**/api/etf/flow-ranking*days=20*", _mock_ranking_500)
            expect_ranking_500 = False
            ranking_alert.locator("button", has_text="重試").click()
            ranking_alert.wait_for(state="hidden", timeout=10000)
            ranking_card.locator(".etf-ranking-columns").wait_for(state="visible", timeout=10000)
            self.assertEqual(ranking_card.locator(".etf-inline-alert").count(), 0)

            # (b) Tab 1 diff HTTP 500 on 0056 -> alert appears, then switching to healthy cached 0050 immediately clears it!
            page.click("#etf-tab-decision")
            page.wait_for_selector("#etf-panel-decision", timeout=10000)
            search_box = page.locator("#etf-panel-decision .etf-search input[type='search']")

            # Prime 0050 into diffCache first (tests the hardest cached-ETF recovery path)
            search_box.fill("0050")
            page.locator("#etf-panel-decision .etf-result__select", has_text="0050").first.click()
            page.wait_for_function(
                "() => (document.querySelector('.etf-detail-head')?.innerText || '').includes('0050')",
                timeout=10000,
            )
            page.wait_for_load_state("networkidle")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # Arm HTTP 500 on /api/etf/0056/diff and select 0056
            diff_500_hits: list[str] = []

            def _mock_0056_diff_500(route):
                diff_500_hits.append(route.request.url)
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"detail": "0056 diff exploded"}),
                )

            expect_0056_diff_500 = True
            page.route("**/api/etf/0056/diff*", _mock_0056_diff_500)
            search_box.fill("0056")
            page.locator("#etf-panel-decision .etf-result__select", has_text="0056").first.click()
            tab1_alert = page.locator(".etf-workbench__alert")
            tab1_alert.wait_for(state="visible", timeout=10000)
            self.assertTrue(diff_500_hits, "Expected intercepted HTTP 500 on /api/etf/0056/diff")
            self.assertIn("0056 diff exploded", tab1_alert.inner_text())

            # Switch to healthy cached 0050 -> .etf-workbench__alert MUST immediately clear!
            search_box.fill("0050")
            page.locator("#etf-panel-decision .etf-result__select", has_text="0050").first.click()
            page.wait_for_function(
                "() => (document.querySelector('.etf-detail-head')?.innerText || '').includes('0050')",
                timeout=10000,
            )
            tab1_alert.wait_for(state="hidden", timeout=10000)
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # Unroute 500 and re-select 0056 -> recovers cleanly with 0 alerts
            page.unroute("**/api/etf/0056/diff*", _mock_0056_diff_500)
            expect_0056_diff_500 = False
            search_box.fill("0056")
            page.locator("#etf-panel-decision .etf-result__select", has_text="0056").first.click()
            page.wait_for_function(
                "() => (document.querySelector('.etf-detail-head')?.innerText || '').includes('0056')",
                timeout=10000,
            )
            page.wait_for_load_state("networkidle")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            # (c) Live '同步最新 ETF 持股' failed job surfaces in .etf-manual-actions .error without Tab 1 leakage
            load_posts: list[str] = []
            load_polls: list[str] = []

            def _mock_load_post(route):
                load_posts.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"job_id": "t5-load-fail", "status": "pending"}),
                )

            def _mock_load_poll(route):
                load_polls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "job_id": "t5-load-fail",
                            "status": "failed",
                            "message": "failed",
                            "error": "ETF holdings load failed for all 2 requested ETFs (00981A: MoneyDJ 503)",
                        }
                    ),
                )

            page.route("**/api/etf/load-holdings*", _mock_load_post)
            page.route("**/api/jobs/t5-load-fail*", _mock_load_poll)
            page.locator("details.etf-operations summary").click()
            page.locator(".etf-manual-actions button", has_text="同步最新 ETF 持股").click()
            page.locator(".etf-manual-actions .error", has_text="all 2 requested ETFs").wait_for(
                state="visible", timeout=10000
            )
            self.assertTrue(load_posts, "Expected POST /api/etf/load-holdings")
            self.assertTrue(load_polls, "Expected GET /api/jobs/t5-load-fail")
            self.assertEqual(page.locator(".etf-workbench__alert").count(), 0)

            self.assertEqual(unexpected_http_errors, [])
            self.assertEqual([e for e in console_errors if "500" not in e], [])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
