import unittest

from scripts.export_static_api import (
    StaticApiExporter,
    validate_static_analysis_coverage,
    validate_strategy_lab_payload,
)


class StaticExportQualityTests(unittest.TestCase):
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

    def test_ready_strategy_lab_quality_is_reported(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in ("breakout", "boll", "pullback", "floor")
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": count}}
                for family, count in zip(("breakout", "boll", "pullback", "floor", "floor"), (100, 80, 60, 30, 29))
            ],
            "current_count": 17,
            "decision_count": 950,
        }
        self.assertEqual(
            validate_strategy_lab_payload(payload, 1000),
            {
                "strategy_lab_status": "ready",
                "strategy_lab_ready_variants": 4,
                "strategy_lab_family_count": 4,
                "strategy_lab_current_count": 17,
                "strategy_lab_decision_count": 950,
            },
        )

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
        with self.assertRaisesRegex(RuntimeError, "ready_families=1"):
            validate_strategy_lab_payload(payload, 1000)

    def test_small_fixture_does_not_block_on_strategy_lab_coverage(self):
        self.assertEqual(
            validate_strategy_lab_payload({}, 99),
            {"strategy_lab_status": "small_dataset"},
        )


if __name__ == "__main__":
    unittest.main()
