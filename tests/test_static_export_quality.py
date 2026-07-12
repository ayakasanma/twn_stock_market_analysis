import unittest

from scripts.export_static_api import StaticApiExporter, validate_static_analysis_coverage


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


if __name__ == "__main__":
    unittest.main()
