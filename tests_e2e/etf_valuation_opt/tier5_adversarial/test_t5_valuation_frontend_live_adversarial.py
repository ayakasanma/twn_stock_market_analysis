"""Tier 5 White-Box Adversarial Tests — Valuation Frontend & Live-API Playwright Hardening.

Covers empirically discovered bugs & live-API coverage gaps:
- BUG-VAL-02: Live Chromium render of `ValuationInspector.vue` with malformed `null` entries in
  `consensus.alternate_horizons`, `consensus.sources`, `catalyst_scenarios`, and `estimates.recent_quarters`
  produces zero `pageerror` crashes, and rejects control-char URLs (`http://evil.com\r\n`) from `:href`.
- BUG-VAL-06: Live DOM formula disclosure (`計算明細／公式拆解`) renders dynamic precision
  `"0.01x / 0.02x / 0.03x / 0.04x / 0.049x / 0.051x"` on ultra-low `<0.05x` P/S anchors instead of `"0.0x"` collapse.
- BUG-VAL-08: Malformed `[None, ...]` `scenario_valuations` renders cleanly with 0 console/page errors on
  `/chart?stock_id=8358&auto=1`, on off-table `/valuation?stock_id=9998` with 0 `.error` banners, and on searching `8358`
  with `[None, ttm, alt]` syncing `stock_id=8358` in URL and marking the `ttm` scenario button `.active`.
- BUG-VAL-12: Live watchlist test resets cleanly via `POST /api/watchlist/clear` (HTTP 200) instead of nonexistent `DELETE /api/watchlist`.
- Live-API (`VITE_STATIC_API=false`) Playwright E2E against real `uvicorn`:
  - Lightweight `GET /api/valuation/{sid}` with ZERO `/api/stocks/{sid}/analysis` calls on `/valuation`.
  - Live `POST /api/watchlist/add` -> `/watchlist` SQLite persistence -> `GET /api/watchlist/build-candidates`
    -> `估值` link -> `POST /api/watchlist/remove` full roundtrip.
  - Live `GET /api/valuation/review-queue` disclosure & unknown stock `/valuation?stock_id=9999`.
  - Live `/chart?stock_id=8358&auto=1` valuation card/overlay & OCI smoke anchors.
  - Desktop (`1440x1000`) & Mobile (`390x844`) `0px` horizontal overflow across `/valuation`, `/watchlist`, `/chart`.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import sync_playwright

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import (
    LiveFastApiServer,
    SpaLiveApiProxyServer,
    attach_strict_page_guards,
    get_cached_dynamic_frontend_dist,
    launch_chromium,
)
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import build_combined_export_db


class TestT5ValuationFrontendLiveAdversarial(unittest.TestCase):
    """Playwright adversarial regressions against live `uvicorn` + `VITE_STATIC_API=false` SPA."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="t5_val_pw_")
        cls.addClassCleanup(cls._tmp.cleanup)
        tmp_root = Path(cls._tmp.name)

        cls.db_path = tmp_root / "live_valuation.db"
        build_combined_export_db(cls.db_path)

        cls.dyn_dist = get_cached_dynamic_frontend_dist()
        cls.api_server = LiveFastApiServer(cls.db_path)
        cls.api_server.start()
        cls.addClassCleanup(cls.api_server.stop)

        cls.live_server = SpaLiveApiProxyServer(cls.dyn_dist, cls.api_server.port)
        cls.live_base = cls.live_server.start()
        cls.addClassCleanup(cls.live_server.stop)

        cls._pw_cm = sync_playwright()
        cls._pw = cls._pw_cm.start()
        cls.addClassCleanup(cls._pw_cm.__exit__, None, None, None)
        cls.browser = launch_chromium(cls._pw)
        cls.addClassCleanup(cls.browser.close)

    def _assert_zero_overflow(self, page, label: str) -> None:
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 0, f"Horizontal overflow {overflow}px on {label}")

    def test_bug_val_02_null_entries_and_control_char_urls_never_crash_inspector(self) -> None:
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.live_base)

            poison_hits: list[str] = []

            def _poison_8358(route):
                poison_hits.append(route.request.url)
                resp = route.fetch()
                payload = resp.json()
                payload["consensus"] = {
                    "target_year": 2026,
                    "target_period": "2026",
                    "horizon_label": "2026 當年共識",
                    "median_eps": 11.2,
                    "low_eps": 10.5,
                    "high_eps": 12.0,
                    "source_count": 3,
                    "alternate_horizons": [
                        None,
                        {"target_year": 2027, "horizon_label": "2027 次年共識", "median_eps": 13.4, "source_count": 3},
                    ],
                    "sources": [
                        None,
                        {
                            "estimate_id": "bad-url-1",
                            "institution": "控制字元券商",
                            "eps": 11.2,
                            "url": "http://evil.example/path\r\n",
                            "published_at": "2026-06-20",
                        },
                        {
                            "estimate_id": "good-url-1",
                            "institution": "正常券商",
                            "eps": 11.5,
                            "url": "  https://example.test/report  ",
                            "published_at": "2026-06-21",
                        },
                    ],
                }
                payload["catalyst_scenarios"] = [
                    None,
                    {
                        "scenario_id": "cat-ok-1",
                        "title": "銅箔新規格題材",
                        "target_period": "2027",
                        "shipment_start_quarter": "2027Q1",
                        "cases": {
                            "low": {"incremental_eps": 0.5, "incremental_revenue": 1e9},
                            "base": {"incremental_eps": 1.0, "incremental_revenue": 2e9},
                            "high": {"incremental_eps": 1.5, "incremental_revenue": 3e9},
                        },
                        "warning": "研究情境，非公司財測。",
                        "notes": "",
                        "source_name": "公開法說",
                        "source_url": "https://example.test/catalyst",
                        "published_at": "2026-06-20",
                    },
                ]
                self.assertIsInstance(payload.get("estimates"), dict)
                existing_q = list(payload["estimates"].get("recent_quarters") or [])
                payload["estimates"]["recent_quarters"] = [None, *existing_q]

                existing_scenarios = list(payload.get("scenario_valuations") or [])
                self.assertTrue(existing_scenarios, "Expected non-empty scenario_valuations on live 8358 payload")
                self.assertIsInstance(existing_scenarios[0], dict)
                first_scenario = dict(existing_scenarios[0])
                existing_fq = list(first_scenario.get("future_quarters") or [])
                first_scenario["future_quarters"] = [None, *existing_fq]
                payload["scenario_valuations"] = [None, first_scenario, *existing_scenarios[1:]]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False, allow_nan=False),
                )

            page.route("**/api/valuation/8358", _poison_8358)
            page.goto(f"{self.live_base}/valuation?stock_id=8358", wait_until="networkidle")
            page.wait_for_selector(".valuation-inspector", timeout=10000)
            self.assertTrue(poison_hits, "Expected _poison_8358 route handler to intercept /api/valuation/8358")

            insp_text = page.locator(".valuation-inspector").inner_text()
            self.assertIn("2027 次年共識", insp_text)
            self.assertIn("控制字元券商", insp_text)
            self.assertIn("正常券商", insp_text)
            self.assertIn("銅箔新規格題材", insp_text)

            # Control-char URL MUST NOT render as clickable <a href>; valid URL MUST be trimmed cleanly
            hrefs = page.locator(".valuation-inspector a[href]").evaluate_all(
                "els => els.map(el => el.getAttribute('href'))"
            )
            self.assertFalse(any("evil.example" in (h or "") for h in hrefs), f"Unsafe URL leaked into href: {hrefs}")
            self.assertIn("https://example.test/report", hrefs)
            self.assertIn("https://example.test/catalyst", hrefs)

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(http_errors, [])
        finally:
            ctx.close()

    def test_bug_val_06_live_dom_formula_disclosure_renders_dynamic_ultra_low_ps_anchors(self) -> None:
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.live_base)

            def _inject_ultra_low_ps(route):
                resp = route.fetch()
                payload = resp.json()
                tiny_anchors = [0.01, 0.02, 0.03, 0.04, 0.049, 0.051]
                tiny_prices = [10.0, 20.0, 30.0, 40.0, 49.0, 51.0]
                snap = dict(payload.get("snapshot") or {})
                snap.update(
                    {
                        "status": "ok_peer_ps",
                        "valuation_method": "peer_ps",
                        "band_metric": "ps",
                        "current_pe": None,
                        "current_ps": 0.035,
                        "pe_q1": None,
                        "pe_q2": None,
                        "pe_q3": None,
                        "pe_q4": None,
                        "pe_q5": None,
                        "price_b1": 20.0,
                        "price_b2": 30.0,
                        "price_b3": 40.0,
                        "price_b4": 49.0,
                        "price_b5": 51.0,
                        "anchor_values_json": json.dumps(tiny_anchors),
                        "price_anchors_json": json.dumps(tiny_prices),
                        "tier": "合理",
                    }
                )
                payload["snapshot"] = snap
                payload["primary_valuation"] = {
                    **(payload.get("primary_valuation") or {}),
                    "status": "ok_peer_ps",
                    "method": "peer_ps",
                    "band_metric": "ps",
                    "metric_anchors": tiny_anchors,
                    "price_anchors": tiny_prices,
                }
                payload["scenario_valuations"] = [
                    {
                        "id": "base",
                        "label": "自動推薦：同業P/S",
                        "eps": None,
                        "method": "peer_ps",
                        "band_metric": "ps",
                        "metric_anchors": tiny_anchors,
                        "metric_boundaries": tiny_anchors[1:],
                        "price_anchors": tiny_prices,
                        "price_bounds": tiny_prices[1:],
                        "tier": "合理",
                        "current_pe": None,
                        "future_quarters": [],
                    }
                ]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False, allow_nan=False),
                )

            page.route("**/api/valuation/8358", _inject_ultra_low_ps)
            page.goto(f"{self.live_base}/valuation?stock_id=8358", wait_until="networkidle")
            page.wait_for_selector(".valuation-inspector", timeout=10000)

            summary = page.locator(".valuation-inspector summary", has_text="計算明細／公式拆解").first
            summary.click()
            formula_box = summary.locator("xpath=ancestor::details[1]")
            formula_text = formula_box.inner_text()
            self.assertIn(
                "0.01x / 0.02x / 0.03x / 0.04x / 0.049x / 0.051x",
                formula_text,
                f"BUG-VAL-06: expected dynamic precision anchors in formula disclosure, got:\n{formula_text}",
            )
            self.assertNotIn("0.0x", formula_text)
            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(http_errors, [])
        finally:
            ctx.close()

    def test_live_api_lightweight_detail_watchlist_roundtrip_review_queue_unknown_chart_and_overflow(self) -> None:
        # Ensure clean empty watchlist in isolated DB before & after roundtrip (BUG-VAL-12)
        st_clear, _ = self.api_server.request_json("POST", "/api/watchlist/clear")
        self.assertEqual(st_clear, 200)
        self.addCleanup(self.api_server.request_json, "POST", "/api/watchlist/clear")

        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, requested = attach_strict_page_guards(page, self.live_base)

            # 1) Open /valuation in live mode and select 8358 -> MUST fetch lightweight /api/valuation/8358
            #    and emit ZERO /api/stocks/8358/analysis calls!
            page.goto(f"{self.live_base}/valuation", wait_until="networkidle")
            page.wait_for_selector("tbody tr", timeout=10000)
            row_8358 = page.locator("tbody tr", has_text="8358").first
            row_8358.click()
            page.wait_for_selector(".valuation-inspector", timeout=10000)
            page.wait_for_load_state("networkidle")

            self.assertTrue(
                any(u.endswith("/api/valuation/8358") for u in requested),
                f"Expected lightweight GET /api/valuation/8358 in live mode; requested={requested}",
            )
            self.assertFalse(
                any("/api/stocks/8358/analysis" in u for u in requested),
                f"Live /valuation must NOT fetch heavy /api/stocks/8358/analysis; requested={requested}",
            )
            self.assertFalse(any("/static-api/" in u for u in requested))

            # 2) Expand live /api/valuation/review-queue disclosure -> pending 8358 item renders cleanly
            rq_summary = page.locator("details.review-queue-disclosure summary")
            rq_summary.click()
            rq_text = page.locator("details.review-queue-disclosure").inner_text()
            self.assertIn("8358", rq_text)
            self.assertIn("公開新聞", rq_text)

            # 3) Live Watchlist Roundtrip: click +自選 on 8358 -> POST /api/watchlist/add -> SQLite persists
            watch_btn = page.locator(".valuation-inspector button", has_text="+自選").first
            watch_btn.click()
            page.locator(".valuation-inspector button", has_text="已自選").first.wait_for(
                state="visible", timeout=10000
            )
            st_wl, wl_after_add = self.api_server.request_json("GET", "/api/watchlist")
            self.assertEqual(st_wl, 200)
            wl_ids = [str(row.get("stock_id")) for row in (wl_after_add.get("items") or [])]
            self.assertIn("8358", wl_ids)

            # Navigate to /watchlist -> verify SQLite persistence, build-candidates API, and 估值 link back
            page.goto(f"{self.live_base}/watchlist", wait_until="networkidle")
            page.wait_for_function(
                "() => (document.body.innerText || '').includes('8358')",
                timeout=10000,
            )
            self._assert_zero_overflow(page, "live-watchlist-desktop")
            st_bc, bc_payload = self.api_server.request_json("GET", "/api/watchlist/build-candidates?stock_ids=8358")
            self.assertEqual(st_bc, 200)
            self.assertIsInstance(bc_payload, dict)
            self.assertTrue(
                any(str(item.get("stock_id")) == "8358" for item in (bc_payload.get("items") or [])),
                f"Expected 8358 in build-candidates items: {bc_payload}",
            )

            val_link = page.locator("a[href*='/valuation'][href*='stock_id=8358']").first
            val_link.click()
            page.wait_for_url("**/valuation**", timeout=10000)
            page.wait_for_selector(".valuation-inspector", timeout=10000)
            page.wait_for_load_state("networkidle")
            self.assertIn("stock_id=8358", page.url)

            # Remove 8358 via live POST /api/watchlist/remove -> verify SQLite updated
            page.locator(".valuation-inspector button", has_text="已自選").first.click()
            page.locator(".valuation-inspector button", has_text="+自選").first.wait_for(
                state="visible", timeout=10000
            )
            st_wl2, wl_after_rm = self.api_server.request_json("GET", "/api/watchlist")
            self.assertEqual(st_wl2, 200)
            wl_ids_after = [str(row.get("stock_id")) for row in (wl_after_rm.get("items") or [])]
            self.assertNotIn("8358", wl_ids_after)

            # 4) Unknown stock /valuation?stock_id=9999 handled gracefully with 0 pageerrors
            page.goto(f"{self.live_base}/valuation?stock_id=9999", wait_until="networkidle")
            page.wait_for_selector("h2, h1", timeout=10000)
            page.wait_for_selector("tbody tr", timeout=10000)
            self.assertGreater(page.locator("tbody tr").count(), 0)
            self._assert_zero_overflow(page, "live-valuation-unknown-desktop")

            # 5) Live /chart?stock_id=8358&auto=1 -> OCI smoke anchors + valuation card/overlay + zero .data-note.error
            page.goto(f"{self.live_base}/chart?stock_id=8358&auto=1", wait_until="networkidle")
            page.wait_for_selector("canvas", timeout=10000)
            h2_text = " ".join(page.locator("h2").all_inner_texts())
            self.assertIn("（8358）", h2_text)
            self.assertEqual(page.locator(".data-note.error").count(), 0)
            self._assert_zero_overflow(page, "live-chart-desktop")

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(http_errors, [])
        finally:
            ctx.close()

        # 6) Mobile 390x844 zero-overflow across live /valuation, /watchlist, and /chart?stock_id=8358&auto=1
        mob_ctx = self.browser.new_context(viewport={"width": 390, "height": 844})
        try:
            mob_page = mob_ctx.new_page()
            mob_console, mob_page_err, mob_http_err, _ = attach_strict_page_guards(mob_page, self.live_base)
            for route, wait_sel in (
                ("/valuation", "tbody tr"),
                ("/watchlist", "h2"),
                ("/chart?stock_id=8358&auto=1", "canvas"),
            ):
                mob_page.goto(f"{self.live_base}{route}", wait_until="networkidle")
                mob_page.wait_for_selector(wait_sel, timeout=10000)
                self._assert_zero_overflow(mob_page, f"live-{route}-mobile")
            self.assertEqual(mob_page_err, [])
            self.assertEqual(mob_console, [])
            self.assertEqual(mob_http_err, [])
        finally:
            mob_ctx.close()

    def test_bug_val_08_null_scenario_valuations_never_crash_chart_unknown_stock_or_url_sync(self) -> None:
        """BUG-VAL-08 live Playwright regression:
        1) /chart?stock_id=8358&auto=1 with scenario_valuations=[None, ...] renders with 0 console/page errors.
        2) /valuation?stock_id=9998 (not in allItems) with [None, base] renders with 0 .error banners & 0 crashes.
        3) Searching 8358 from /valuation?stock_id=2330 with [None, ttm, alt] syncs stock_id=8358 & selects ttm .active.
        """
        st_seed, base_8358 = self.api_server.request_json("GET", "/api/valuation/8358")
        self.assertEqual(st_seed, 200)
        self.assertIsInstance(base_8358, dict)

        ctx = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            page = ctx.new_page()
            console_errors, page_errors, http_errors, _ = attach_strict_page_guards(page, self.live_base)

            # (1) ChartAnalysis.vue with valuation.scenario_valuations = [None, ...]
            chart_hits: list[str] = []

            def _poison_chart_8358(route):
                chart_hits.append(route.request.url)
                resp = route.fetch()
                payload = resp.json()
                existing = list(payload["valuation"].get("scenario_valuations") or [])
                self.assertTrue(existing, "Expected non-empty scenario_valuations on /api/stocks/8358/analysis")
                payload["valuation"]["scenario_valuations"] = [None, *existing]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False, allow_nan=False),
                )

            page.route("**/api/stocks/8358/analysis*", _poison_chart_8358)
            page.goto(f"{self.live_base}/chart?stock_id=8358&auto=1", wait_until="networkidle")
            page.wait_for_selector("canvas", timeout=10000)
            self.assertTrue(chart_hits, "Expected intercepted /api/stocks/8358/analysis request")
            h2_text = " ".join(page.locator("h2").all_inner_texts())
            self.assertIn("（8358）", h2_text)
            self.assertEqual(page.locator(".data-note.error").count(), 0)
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(http_errors, [])
            page.unroute("**/api/stocks/8358/analysis*", _poison_chart_8358)

            # (2) Valuation.vue off-table stock /valuation?stock_id=9998 with [None, base]
            off_table_hits: list[str] = []

            def _mock_off_table_9998(route):
                off_table_hits.append(route.request.url)
                payload = json.loads(json.dumps(base_8358))
                payload["stock_id"] = "9998"
                payload["name"] = "表外測試股"
                payload["snapshot"] = {**(payload.get("snapshot") or {}), "stock_id": "9998", "name": "表外測試股"}
                existing = list(payload.get("scenario_valuations") or [])
                self.assertTrue(existing, "Expected non-empty base scenario on 8358 seed payload")
                payload["scenario_valuations"] = [None, *existing]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False, allow_nan=False),
                )

            page.route("**/api/valuation/9998*", _mock_off_table_9998)
            page.goto(f"{self.live_base}/valuation?stock_id=9998", wait_until="networkidle")
            page.wait_for_selector(".valuation-inspector", timeout=10000)
            self.assertTrue(off_table_hits, "Expected intercepted /api/valuation/9998 request")
            self.assertIn("9998", page.locator(".valuation-inspector").inner_text())
            non_empty_errors = [t.strip() for t in page.locator(".error").all_inner_texts() if t.strip()]
            self.assertEqual(non_empty_errors, [], f"Unexpected .error banner on /valuation?stock_id=9998: {non_empty_errors}")
            page.unroute("**/api/valuation/9998*", _mock_off_table_9998)

            # (3) Searching 8358 from /valuation?stock_id=2330 with [None, ttm, alt] syncs URL & selects ttm .active
            search_hits: list[str] = []

            def _mock_8358_non_base_ttm(route):
                search_hits.append(route.request.url)
                resp = route.fetch()
                payload = resp.json()
                existing = list(payload.get("scenario_valuations") or [])
                self.assertTrue(existing, "Expected non-empty scenario_valuations on /api/valuation/8358")
                ttm_row = dict(existing[0])
                ttm_row["id"] = "ttm"
                ttm_row["label"] = "TTM 歷史基準"
                alt_row = dict(existing[0])
                alt_row["id"] = "conservative"
                alt_row["label"] = "保守情境"
                payload["scenario_valuations"] = [None, ttm_row, alt_row]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False, allow_nan=False),
                )

            page.route("**/api/valuation/8358*", _mock_8358_non_base_ttm)
            page.goto(f"{self.live_base}/valuation?stock_id=2330", wait_until="networkidle")
            page.wait_for_selector(".valuation-inspector", timeout=10000)
            self.assertIn("stock_id=2330", page.url)

            search_input = page.locator("form.quick-search input").first
            search_input.fill("8358")
            page.locator("form.quick-search button[type='submit']").first.click()
            page.wait_for_url("**/valuation**stock_id=8358**", timeout=10000)
            page.wait_for_selector(".valuation-inspector .scenario-switch button.active", timeout=10000)

            self.assertTrue(search_hits, "Expected intercepted /api/valuation/8358 request")
            self.assertIn("stock_id=8358", page.url)
            active_btns = page.locator(".valuation-inspector .scenario-switch button.active")
            self.assertEqual(active_btns.count(), 1)
            self.assertIn("TTM 歷史基準", active_btns.first.inner_text())

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(http_errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
