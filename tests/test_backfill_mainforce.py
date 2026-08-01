from __future__ import annotations

import unittest

from scripts.backfill_mainforce import _exit_code


class BackfillMainforceExitCodeTests(unittest.TestCase):
    def test_upstream_coverage_gaps_remain_a_successful_progressive_run(self):
        self.assertEqual(
            _exit_code(
                {
                    "status": "completed_with_source_gaps",
                    "tasks_loaded": 52,
                    "tasks_skipped": 707,
                    "tasks_failed": 0,
                }
            ),
            0,
        )

    def test_unexpected_task_error_fails_the_writer(self):
        self.assertEqual(_exit_code({"tasks_failed": 1}), 1)
        self.assertEqual(_exit_code({"error": "database failure"}), 1)


if __name__ == "__main__":
    unittest.main()
