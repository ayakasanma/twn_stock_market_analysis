import re
import unittest
from pathlib import Path


class EtfFrontendLayoutTests(unittest.TestCase):
    def test_workbench_collapses_before_shell_content_overflows(self):
        css = Path(
            "frontend/src/components/etf/etf-explorer-workbench.css"
        ).read_text(encoding="utf-8")
        responsive = re.search(
            r"@media\s*\(max-width:\s*(\d+)px\)\s*\{"
            r"(?P<body>.*?\.etf-workbench__body\s*\{"
            r"[^}]*grid-template-columns:\s*1fr;[^}]*\})",
            css,
            re.DOTALL,
        )

        self.assertIsNotNone(responsive)
        self.assertGreaterEqual(int(responsive.group(1)), 1100)

    def test_decision_tab_defers_large_toolkit_and_top_holdings(self):
        source = Path("frontend/src/views/EtfFlow.vue").read_text(encoding="utf-8")
        initial_fetch = re.search(
            r"async function fetchAll\([^)]*\)\s*\{(?P<body>.*?)\n\}",
            source,
            re.DOTALL,
        )

        self.assertIsNotNone(initial_fetch)
        promise_all = re.search(
            r"await Promise\.all\(\[(?P<body>.*?)\]\);",
            initial_fetch.group("body"),
            re.DOTALL,
        )
        self.assertIsNotNone(promise_all)
        self.assertNotIn("fetchToolkit", promise_all.group("body"))
        self.assertNotIn("fetchTopHoldings", promise_all.group("body"))
        self.assertIn("ensureActiveTabData(activeTab.value, force)", initial_fetch.group("body"))

    def test_stock_lookup_is_an_independent_multi_stock_tool(self):
        flow = Path("frontend/src/views/EtfFlow.vue").read_text(encoding="utf-8")
        suite = Path("frontend/src/components/etf/EtfToolSuite.vue").read_text(
            encoding="utf-8"
        )

        self.assertIn('{ id: "stock-lookup", label: "股票反查"', flow)
        self.assertIn("mode === 'stock-lookup'", suite)
        self.assertIn("buildStockEtfIntersection", suite)
        self.assertIn("buildStockEtfFlowRows", suite)
        self.assertIn("selectedLookupIds.length >= 3", suite)
        self.assertIn("各股票權重與揭露日", suite)
        self.assertIn("ETF 進出紀錄", suite)
        self.assertIn("最新一期相對前一期揭露", suite)
        self.assertIn("ETF 持股變動趨勢", suite)
        self.assertIn("buildStockTrendSeries", suite)
        self.assertIn("getStockTrendWindowSummary", suite)
        self.assertIn('aria-label="比較區間"', suite)
        self.assertIn("近期趨勢", suite)
        self.assertIn('@submit.prevent="submitLookupInput"', suite)
        self.assertIn('lookupSearch.value?.submit()', suite)
        self.assertIn('clear-on-submit', suite)

    def test_stock_search_invalidates_previous_selection_and_has_a_label(self):
        source = Path("frontend/src/components/StockSearch.vue").read_text(encoding="utf-8")
        self.assertIn(':aria-label="placeholder"', source)
        self.assertIn('query.value.trim() : ""', source)
        self.assertIn('defineExpose({ submit: resolveAndSubmit', source)
        self.assertIn('if (props.clearOnSubmit)', source)

    def test_static_retry_uses_a_cache_busting_url(self):
        cache = Path("frontend/src/stores/apiCache.js").read_text(encoding="utf-8")

        self.assertIn('const { force = false, ...requestInit } = init || {}', cache)
        self.assertIn('`${target}?refresh=${Date.now()}`', cache)
        self.assertIn('cache: force ? "reload"', cache)

    def test_m4_workbench_uses_backend_score_breakdown_and_hoisted_compare_tray(self):
        workbench = Path(
            "frontend/src/components/etf/EtfExplorerWorkbench.vue"
        ).read_text(encoding="utf-8")
        flow = Path("frontend/src/views/EtfFlow.vue").read_text(encoding="utf-8")

        self.assertNotIn("parsed - 45", workbench)
        self.assertNotIn("parsed * 4", workbench)
        self.assertIn("selectedBreakdown", workbench)
        self.assertIn("<EtfCompareTray", flow)
        self.assertIn("/api/etf/top-holdings?only_active=false", flow)
        self.assertNotIn("/api/etf/top-holdings?only_active=true", flow)


if __name__ == "__main__":
    unittest.main()

