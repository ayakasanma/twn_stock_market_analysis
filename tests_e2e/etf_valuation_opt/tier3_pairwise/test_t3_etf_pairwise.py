"""Tier 3 Cross-Feature Pairwise Combinations — ETF Domain & Static/Layout Contracts.

Verifies cross-module parity across `stock_etf_exposure` / `preload_etf_exposure_by_stock` /
`stock_analysis_payload`, incremental ETF patch preservation, Python/JS static URL slug parity,
tracked universe consistency, diff × flow ranking parity, export × toolkit contracts, and
`frontend/package.json` test-glob coverage (`OPS-C2`).
"""
from __future__ import annotations

import json
import re
import shlex
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import (
    FRONTEND_DIR,
    REPO_ROOT,
    eval_frontend_esm,
)
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    ETF_AS_OF,
    build_etf_universe_db,
    build_unpriced_only_etf_db,
    open_db_session,
)
from tests_e2e.helpers.contracts import assert_all_finite, load_strict_json


class TestT3EtfPairwise(unittest.TestCase):
    """Pairwise cross-feature interaction tests for the ETF domain."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t3_etf_pair_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "etf_pair.db"
        self.meta = build_etf_universe_db(self.db_path, include_strategy_snapshot=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. stock_etf_exposure == preload_etf_exposure_by_stock == stock_analysis_payload.etf across all exposure archetypes
    def test_exposure_triple_parity_live_preload_and_analysis_payload(self) -> None:
        from backend.services.etf_holdings_loader import stock_etf_exposure
        from backend.services.stock_analysis import stock_analysis_payload
        from scripts.export_static_api import empty_etf_exposure, preload_etf_exposure_by_stock

        with open_db_session(self.db_path) as db:
            preloaded = preload_etf_exposure_by_stock(db)
            self.assertIsNotNone(preloaded)

            # Check active+passive held (2330), mixed buyer+exiter (8358), fully exited (2603),
            # single-snapshot insufficient_history (2882), and unheld (2605)
            for sid in ("2330", "8358", "2603", "2882", "2605"):
                live = stock_etf_exposure(db, sid)
                pre = preloaded.get(sid) or empty_etf_exposure(sid)
                ana_live = stock_analysis_payload(db, sid)["etf"]
                ana_pre = stock_analysis_payload(
                    db,
                    sid,
                    export_context={"etf_exposure_by_stock": preloaded},
                )["etf"]

                self.assertEqual(
                    live,
                    pre,
                    f"ETF-F4 parity mismatch for {sid}: stock_etf_exposure != preload_etf_exposure_by_stock",
                )
                self.assertEqual(
                    live,
                    ana_live,
                    f"ETF-F4 parity mismatch for {sid}: stock_etf_exposure != stock_analysis_payload(live).etf",
                )
                self.assertEqual(
                    live,
                    ana_pre,
                    f"ETF-F4 parity mismatch for {sid}: stock_etf_exposure != stock_analysis_payload(preload).etf",
                )

    # 2. Incremental --kind etf patch x Valuation x Fallback provenance x strategy_lab_family_ids x exited position clearing
    def test_incremental_etf_patch_preserves_valuation_fallback_and_strategy_families(self) -> None:
        from scripts.export_incremental_static import export_etf_patch
        from scripts.export_static_api import api_slug_strict
        from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS

        static_dir = self.tmp_dir / "static-api"
        static_dir.mkdir(parents=True)

        # Seed cached strategy lab + computed analysis for 8358 & 2603 + fallback analysis for 2317
        (static_dir / "api_market_strategy-lab.json").write_text(
            json.dumps({"as_of": ETF_AS_OF, "stock_decisions": [{"stock_id": "2330", "view_score": 30.0, "action": "偏向多方"}]}),
            encoding="utf-8",
        )
        ana_8358 = {
            "stock_id": "8358",
            "as_of": "2026-06-29",
            "valuation": {"sentinel": "val_8358_preserved"},
            "etf": {"stale": True},
        }
        ana_2603 = {
            "stock_id": "2603",
            "as_of": "2026-06-29",
            "valuation": {"sentinel": "val_2603_preserved"},
            "etf": {"holder_count": 3, "items": [{"etf_id": "00981A"}]},
        }
        ana_2317_fb = {
            "stock_id": "2317",
            "as_of": "2026-06-20",
            "etf": {"sentinel": "fallback_untouched"},
        }
        (static_dir / f"{api_slug_strict('/api/stocks/8358/analysis')}.json").write_text(json.dumps(ana_8358), encoding="utf-8")
        (static_dir / f"{api_slug_strict('/api/stocks/2603/analysis')}.json").write_text(json.dumps(ana_2603), encoding="utf-8")
        (static_dir / f"{api_slug_strict('/api/stocks/2317/analysis')}.json").write_text(json.dumps(ana_2317_fb), encoding="utf-8")

        manifest = {
            "count": 4,
            "exported_stock_count": 3,
            "required_stock_asset_count": 4,
            "analysis_fallback_count": 1,
            "analysis_fallback_allowed": 5,
            "strategy_lab_family_ids": list(EXPECTED_STRATEGY_FAMILY_IDS),
            "urls": [
                {"url": "/api/market/strategy-lab", "file": "api_market_strategy-lab.json", "source": "computed"},
                {"url": "/api/stocks/8358/analysis", "file": "api_stocks_8358_analysis.json", "source": "computed"},
                {"url": "/api/stocks/2603/analysis", "file": "api_stocks_2603_analysis.json", "source": "computed"},
                {"url": "/api/stocks/2317/analysis", "file": "api_stocks_2317_analysis.json", "source": "fallback"},
            ],
        }
        (static_dir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        with open_db_session(self.db_path) as db:
            export_etf_patch(db, static_dir, manifest)

        updated_manifest = load_strict_json(static_dir / "_manifest.json")
        self.assertEqual(updated_manifest["strategy_lab_family_ids"], list(EXPECTED_STRATEGY_FAMILY_IDS))
        self.assertIn("etf", updated_manifest.get("incremental_updates", {}))
        # Must export new top-holdings?only_active=false (+1 asset, ETF-F6)
        manifest_urls = {e["url"] for e in updated_manifest["urls"]}
        self.assertIn(
            "/api/etf/top-holdings?only_active=false",
            manifest_urls,
            "ETF-F6: export_etf_patch must include /api/etf/top-holdings?only_active=false",
        )
        # Never add standalone /api/etf/stock/* files
        self.assertFalse(any(u.startswith("/api/etf/stock/") for u in manifest_urls))

        patched_8358 = load_strict_json(static_dir / "api_stocks_8358_analysis.json")
        patched_2603 = load_strict_json(static_dir / "api_stocks_2603_analysis.json")
        untouched_2317 = load_strict_json(static_dir / "api_stocks_2317_analysis.json")

        self.assertEqual(patched_8358["valuation"], {"sentinel": "val_8358_preserved"})
        self.assertEqual(patched_8358["as_of"], "2026-06-29")
        self.assertEqual(patched_8358["etf"].get("exited_etf_count"), 2)

        self.assertEqual(patched_2603["valuation"], {"sentinel": "val_2603_preserved"})
        self.assertEqual(patched_2603["etf"]["holder_count"], 0)
        self.assertEqual(patched_2603["etf"].get("exited_etf_count"), 1)

        self.assertEqual(untouched_2317, ana_2317_fb)

    # 3. Python api_slug_strict(url) == JS staticApiSlug(url) across ALL ETF & Valuation URLs
    def test_static_url_slug_parity_python_vs_js_all_etf_and_valuation_urls(self) -> None:
        from scripts.export_static_api import api_slug_strict

        test_urls = [
            "/api/etf/status",
            "/api/etf/overview",
            "/api/etf/overview?only_active=true",
            "/api/etf/overview?only_active=false",
            "/api/etf/recommendations",
            "/api/etf/toolkit",
            "/api/etf/top-holdings",
            "/api/etf/top-holdings?only_active=false",
            "/api/etf/flow-ranking?days=1&only_active=false",
            "/api/etf/flow-ranking?days=60&only_active=true",
            "/api/etf/daily-changes?only_active=false",
            "/api/etf/00981A/diff",
            "/api/valuation?sort=stock_id&direction=asc&limit=5000",
            "/api/valuation/detail-index?quarters=8",
            "/api/valuation/review-queue",
            "/api/stocks/8358/analysis",
            "/api/stocks/8358/kline?limit=360&tf=D",
            "/api/market/entry-signals?limit=5000",
        ]
        py_map = {u: api_slug_strict(u) for u in test_urls}

        js = f"""
        import {{ staticApiSlug }} from "./src/stores/apiCache.js";
        const urls = {json.dumps(test_urls)};
        const out = {{}};
        for (const u of urls) out[u] = staticApiSlug(u);
        console.log(JSON.stringify(out));
        """
        js_map = eval_frontend_esm(self, js)
        self.assertEqual(py_map, js_map, "Python api_slug_strict() and JS staticApiSlug() must match 1-to-1")
        self.assertEqual(py_map["/api/etf/top-holdings?only_active=false"], "api_etf_top-holdings_only_active_false")

    # 4. Tracked universe consistency across overview x recommendations x toolkit x daily_changes x data_status
    def test_tracked_universe_consistency_across_all_etf_endpoints(self) -> None:
        from backend.services.data_status import stock_data_coverage
        from backend.services.etf_holdings_loader import (
            daily_etf_changes,
            etf_overview,
            etf_recommendations,
            select_tracked_etf_ids,
        )
        from backend.services.etf_toolkit import etf_toolkit_payload

        with open_db_session(self.db_path) as db:
            tracked = set(select_tracked_etf_ids(db, include_passive=True, passive_limit=30))
            ov_ids = {x["etf_id"] for x in etf_overview(db)}
            rec_ids = {x["etf_id"] for x in etf_recommendations(db, as_of=ETF_AS_OF)["items"]}
            tk_ids = {x["etf_id"] for x in etf_toolkit_payload(db, as_of=date.fromisoformat(ETF_AS_OF))["performance"]["items"]}
            dc_ids = {x["etf_id"] for x in daily_etf_changes(db, only_active=False)["items"]}
            cov_2330 = next(x for x in stock_data_coverage(db, q="2330", limit=10)["items"] if x["stock_id"] == "2330")

        self.assertEqual(len(tracked), 52)
        self.assertEqual(ov_ids, tracked, f"etf_overview diverged from tracked universe: diff={ov_ids ^ tracked}")
        self.assertEqual(rec_ids, tracked, f"etf_recommendations diverged from tracked universe: diff={rec_ids ^ tracked}")
        self.assertEqual(tk_ids, tracked, f"etf_toolkit diverged from tracked universe: diff={tk_ids ^ tracked}")
        self.assertTrue(dc_ids.issubset(tracked), f"daily_etf_changes leaked untracked ETFs: {dc_ids - tracked}")
        self.assertGreaterEqual(int(cov_2330["etf_holder_count"]), self.meta["total_2330_count"])

    # 5. etf_holdings_diff x stock_flow_ranking parity on full exits and unpriced holdings
    def test_holdings_diff_and_flow_ranking_parity_on_exits_and_unpriced(self) -> None:
        from backend.services.etf_holdings_loader import etf_holdings_diff, stock_flow_ranking

        with open_db_session(self.db_path) as db:
            diff_981 = etf_holdings_diff(db, "00981A")
            flow_active = stock_flow_ranking(db, days=1, only_active=True)

        removed_2603 = next(x for x in diff_981["items"] if x["stock_id"] == "2603")
        self.assertEqual(removed_2603["status"], "removed")
        self.assertEqual(removed_2603["change_shares"], -500_000)

        sell_2603 = next((x for x in flow_active["sells"] if x["stock_id"] == "2603"), None)
        self.assertIsNotNone(sell_2603, "Full exit of 2603 in 00981A diff must appear in stock_flow_ranking.sells")
        self.assertEqual(sell_2603["total_change_shares"], -500_000)

        # Unpriced-only DB parity: diff changed_count == 1 with net_buy_value=None AND flow_ranking keeps 1998
        unpriced_db = self.tmp_dir / "unpriced_pair.db"
        build_unpriced_only_etf_db(unpriced_db)
        with open_db_session(unpriced_db) as db:
            d = etf_holdings_diff(db, "00988A")
            f = stock_flow_ranking(db, days=1, only_active=True)
        self.assertIsNone(d["net_buy_value"])
        self.assertIn("1998", {x["stock_id"] for x in f["buys"]})

    # 6. export_etf_static_assets(require_toolkit=True) exports top-holdings?only_active=false + all 52 recs strictly finite
    def test_export_etf_static_assets_emits_all_52_recs_and_all_etf_top_holdings(self) -> None:
        from scripts.export_static_api import StaticApiExporter, export_etf_static_assets

        out_dir = self.tmp_dir / "etf_static"
        exporter = StaticApiExporter(out_dir)
        with open_db_session(self.db_path) as db:
            summary = export_etf_static_assets(exporter, db, require_toolkit=True)

        assert_all_finite(self, summary)
        urls = {e["url"]: e for e in exporter.urls}
        self.assertIn(
            "/api/etf/top-holdings?only_active=false",
            urls,
            "ETF-F6: export_etf_static_assets must export /api/etf/top-holdings?only_active=false",
        )
        recs_payload = load_strict_json(out_dir / urls["/api/etf/recommendations"]["file"])
        self.assertEqual(len(recs_payload["items"]), 52, "ETF-F3: exported recommendations must include all 52 tracked ETFs")
        self.assertIn("score_breakdown", recs_payload["items"][0])

    # 7. OPS-C2 & Layout Guard: frontend/package.json "test" globs cover ALL frontend/src/**/*.test.js & layout invariants hold
    def test_ops_c2_frontend_test_globs_cover_all_test_files_and_layout_guards(self) -> None:
        pkg = json.loads((FRONTEND_DIR / "package.json").read_text(encoding="utf-8"))
        test_cmd = str(pkg.get("scripts", {}).get("test", ""))
        self.assertIn("node --test", test_cmd)

        tokens = shlex.split(test_cmd)
        patterns = [tok for tok in tokens if tok.endswith(".test.js")]
        self.assertGreater(
            len(patterns),
            0,
            f"OPS-C2: No .test.js patterns found in frontend test script: {test_cmd!r}",
        )
        covered: set[str] = set()
        for pat in patterns:
            for matched in FRONTEND_DIR.glob(pat):
                if matched.is_file():
                    covered.add(matched.relative_to(FRONTEND_DIR).as_posix())
        all_js_tests = sorted(
            p.relative_to(FRONTEND_DIR).as_posix()
            for p in (FRONTEND_DIR / "src").rglob("*.test.js")
        )
        uncovered = [rel for rel in all_js_tests if rel not in covered]
        self.assertEqual(
            uncovered,
            [],
            f"OPS-C2: frontend/package.json 'test' script does not cover {uncovered} (patterns={patterns})",
        )

        # Layout & deferred-fetch guard invariants (matching tests/test_etf_frontend_layout.py)
        css = (FRONTEND_DIR / "src/components/etf/etf-explorer-workbench.css").read_text(encoding="utf-8")
        responsive = re.search(
            r"@media\s*\(max-width:\s*(\d+)px\)\s*\{(?P<body>.*?\.etf-workbench__body\s*\{[^}]*grid-template-columns:\s*1fr;[^}]*\})",
            css,
            re.DOTALL,
        )
        self.assertIsNotNone(responsive, "OPS-C1: etf-explorer-workbench.css must keep responsive 1fr breakpoint")
        self.assertGreaterEqual(int(responsive.group(1)), 1100)

        flow = (FRONTEND_DIR / "src/views/EtfFlow.vue").read_text(encoding="utf-8")
        initial_fetch = re.search(r"async function fetchAll\([^)]*\)\s*\{(?P<body>.*?)\n\}", flow, re.DOTALL)
        self.assertIsNotNone(initial_fetch)
        promise_all = re.search(r"await Promise\.all\(\[(?P<body>.*?)\]\);", initial_fetch.group("body"), re.DOTALL)
        self.assertIsNotNone(promise_all)
        self.assertNotIn("fetchToolkit", promise_all.group("body"))
        self.assertNotIn("fetchTopHoldings", promise_all.group("body"))


if __name__ == "__main__":
    unittest.main()
