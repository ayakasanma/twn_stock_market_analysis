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


if __name__ == "__main__":
    unittest.main()
