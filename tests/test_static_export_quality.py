import unittest
import time
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from scripts.export_static_api import (
    EXPECTED_STRATEGY_FAMILIES,
    StaticApiExporter,
    all_global_stock_symbols,
    available_static_chart_anchor_ids,
    validate_market_stock_universe,
    validate_global_stock_cache_coverage,
    validate_required_stock_assets,
    validate_static_asset_completeness,
    validate_static_analysis_coverage,
    validate_static_kline_coverage,
    validate_strategy_lab_payload,
    ordered_stock_export_bundles,
)


class StaticExportQualityTests(unittest.TestCase):
    def test_stable_chart_anchors_do_not_depend_on_mutable_rankings(self):
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                        date TEXT NOT NULL,
                        stock_id TEXT NOT NULL,
                        close REAL,
                        PRIMARY KEY (date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, close) VALUES
                    ('2026-07-30', '0050', 52.5),
                    ('2026-07-30', '0052', 148.4),
                    ('2026-07-30', '0056', 38.2),
                    ('2026-07-30', '2330', 1200),
                    ('2026-07-30', '00919', 0)
                    """
                )
            )
        with Session(engine) as db:
            self.assertEqual(available_static_chart_anchor_ids(db), ["0050", "0052", "0056"])

    def test_parallel_stock_bundles_preserve_manifest_order(self):
        def producer(stock_id):
            if stock_id == "1001":
                time.sleep(0.03)
            return {"stock_id": stock_id}

        rows = list(
            ordered_stock_export_bundles(
                ["1001", "1002", "1003", "1004"],
                workers=3,
                producer=producer,
            )
        )
        self.assertEqual([row["stock_id"] for row in rows], ["1001", "1002", "1003", "1004"])

    def test_global_export_universe_comes_from_taxonomy_not_cache(self):
        with patch(
            "scripts.export_static_api.listed_global_leader_symbols",
            return_value={"nvda", "005930.ks", "NVDA"},
        ):
            self.assertEqual(all_global_stock_symbols(object()), ["005930.KS", "NVDA"])

    def test_global_cache_gate_blocks_cold_or_wide_partial_cache(self):
        expected = [f"G{idx:03d}" for idx in range(100)]
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 100/100"):
            validate_global_stock_cache_coverage(expected, [])
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 3/100"):
            validate_global_stock_cache_coverage(expected, expected[:-3])

        self.assertEqual(
            validate_global_stock_cache_coverage(expected, expected[:-2]),
            {
                "configured_global_stock_count": 100,
                "cached_global_stock_count": 98,
                "global_cache_missing_stock_count": 2,
                "global_cache_missing_stock_allowed": 2,
                "global_cache_gate_enforced": True,
            },
        )
        self.assertFalse(
            validate_global_stock_cache_coverage(expected, [], enforce=False)[
                "global_cache_gate_enforced"
            ]
        )

    def test_global_export_authority_excludes_taiwan_and_commodity_leaders(self):
        symbols = set(all_global_stock_symbols())
        self.assertIn("NVDA", symbols)
        self.assertNotIn("2330", symbols)
        self.assertNotIn("HG=F", symbols)
        self.assertNotIn("GC=F", symbols)

    def test_large_analysis_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/analysis",
                "source": "fallback",
                "error": "missing bind parameter",
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static analysis coverage failed"):
            validate_static_analysis_coverage(exporter, 1000)

    def test_small_fallback_count_is_reported(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/2330/analysis", "source": "computed"},
            {"url": "/api/stocks/8358/analysis", "source": "fallback", "error": "example"},
        ]
        self.assertEqual(
            validate_static_analysis_coverage(exporter, 1000),
            {"analysis_fallback_count": 1, "analysis_fallback_allowed": 10},
        )

    def test_large_export_requires_ready_strategy_lab_with_enough_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "strategy lab coverage failed"):
            validate_strategy_lab_payload(
                {
                    "status": "ready",
                    "families": [{"family": "breakout"}] * 3,
                    "variants": [{"metrics": {"sample_count": 29}}] * 10,
                },
                1000,
            )

    def test_market_universe_gate_blocks_narrow_or_missing_regression_stock(self):
        with self.assertRaisesRegex(RuntimeError, "too small"):
            validate_market_stock_universe(["2330"], minimum=1000, required_stock_ids=["8358"])
        with self.assertRaisesRegex(RuntimeError, "missing required"):
            validate_market_stock_universe(
                [f"{1000 + idx:04d}" for idx in range(1000)],
                minimum=1000,
                required_stock_ids=["8358"],
            )

    def test_required_regression_stock_cannot_hide_inside_global_tolerance(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/8358/kline?limit=360&tf=D", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=200&tf=W", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=120&tf=M", "source": "computed"},
            {
                "url": "/api/stocks/8358/analysis",
                "source": "fallback",
                "error": "regression",
            },
        ]
        with self.assertRaisesRegex(RuntimeError, "required stock static assets failed"):
            validate_required_stock_assets(exporter, ["8358"])

        exporter.urls[-1] = {"url": "/api/stocks/8358/analysis", "source": "computed"}
        self.assertEqual(
            validate_required_stock_assets(exporter, ["8358"]),
            {"required_stock_asset_ids": ["8358"], "required_stock_asset_count": 4},
        )

    def test_per_symbol_asset_completeness_rejects_missing_or_duplicate_urls(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = []
        with self.assertRaisesRegex(RuntimeError, "asset completeness failed"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

        exporter.urls = [
            {"url": url, "source": "computed"}
            for url in [
                "/api/stocks/8358/kline?limit=360&tf=D",
                "/api/stocks/8358/kline?limit=200&tf=W",
                "/api/stocks/8358/kline?limit=120&tf=M",
                "/api/stocks/8358/analysis",
                "/api/stocks/NVDA/kline?limit=360&tf=D",
                "/api/stocks/NVDA/kline?limit=200&tf=W",
                "/api/stocks/NVDA/kline?limit=120&tf=M",
            ]
        ]
        self.assertEqual(
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"]),
            {"expected_taiwan_stock_asset_count": 4, "expected_global_stock_asset_count": 3},
        )
        exporter.urls.append(dict(exporter.urls[0]))
        with self.assertRaisesRegex(RuntimeError, "duplicates"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

    def test_large_kline_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/kline?limit=360&tf=D",
                "source": "fallback",
                "empty": True,
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static K-line coverage failed"):
            validate_static_kline_coverage(exporter, 1000, [])

    def test_ready_strategy_lab_quality_is_reported(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.5},
            }
            for idx in range(995)
        ]
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "current_count": 17,
            "evidence_policy": {"actionable_long_family_count": 2},
            "decision_count": len(decisions),
            "stock_decisions": decisions,
        }
        self.assertEqual(
            validate_strategy_lab_payload(payload, 1000),
            {
                "strategy_lab_status": "ready",
                "strategy_lab_ready_variants": 7,
                "strategy_lab_family_count": 7,
                "strategy_lab_current_count": 17,
                "strategy_lab_actionable_long_family_count": 2,
                "strategy_lab_decision_count": 995,
                "strategy_lab_market_view_count": 995,
                "strategy_lab_quarantined_decision_count": 0,
            },
        )
        payload["evidence_policy"]["actionable_long_family_count"] = 0
        with self.assertRaisesRegex(RuntimeError, "actionable_long_families=0"):
            validate_strategy_lab_payload(payload, 1000)

    def test_unsafe_quarantined_strategy_decision_blocks_wide_export(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "decision": "wait_for_signal",
                "is_active_signal": False,
                "entry": {"range": []},
                "exit": {"stop": None, "targets": []},
                "research_quality": {"status": "quarantined"},
                "market_view": {
                    "stance": "bearish",
                    "score": 0.0,
                    "coverage_ratio": 0.0,
                    "confidence": "low",
                    "quality_status": "quarantined",
                },
            }
            for idx in range(995)
        ]
        decisions[0]["decision"] = "buy_on_confirmation"
        decisions[0]["is_active_signal"] = True
        decisions[0]["entry"] = {"range": [10.0, 10.5]}
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": decisions,
        }

        with self.assertRaisesRegex(RuntimeError, "unsafe_quarantined"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_or_insufficient_family_objects_do_not_satisfy_gate(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": "breakout", "metrics": {"status": "ready", "sample_count": 100}},
                {"family": "boll", "metrics": {"status": "insufficient", "sample_count": 5}},
                {"family": "pullback", "metrics": {"status": "insufficient", "sample_count": 0}},
                {"family": "floor", "metrics": {"status": "insufficient", "sample_count": 0}},
            ],
            "variants": [
                {"family": "breakout", "metrics": {"sample_count": 100}}
                for _ in range(4)
            ],
            "decision_count": 950,
        }
        with self.assertRaisesRegex(RuntimeError, "missing_families"):
            validate_strategy_lab_payload(payload, 1000)

    def test_invalid_market_views_block_wide_export(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": f"{1000 + idx:04d}",
                    "market_view": {"stance": "neutral", "score": 0, "coverage_ratio": 0.5},
                }
                for idx in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "valid_market_views=0/995"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_strategy_decisions_do_not_fake_market_coverage(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": "2330",
                    "market_view": {"stance": "bullish", "score": 20, "coverage_ratio": 0.5},
                }
                for _ in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "decisions=1/1000"):
            validate_strategy_lab_payload(payload, 1000)

    def test_small_fixture_does_not_block_on_strategy_lab_coverage(self):
        self.assertEqual(
            validate_strategy_lab_payload({}, 99),
            {"strategy_lab_status": "small_dataset"},
        )


if __name__ == "__main__":
    unittest.main()
