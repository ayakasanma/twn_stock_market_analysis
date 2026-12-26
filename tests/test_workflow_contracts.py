"""Contract tests for GitHub Actions workflows, schedules, and Cloudflare scheduler."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"


class WorkflowContractsTests(unittest.TestCase):
    def test_all_workflows_parse_and_avoid_broken_tz_with_date_utc(self):
        workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreaterEqual(len(workflows), 11)
        for path in workflows:
            body = path.read_text(encoding="utf-8")
            parsed = yaml.safe_load(body)
            self.assertIsInstance(parsed, dict, path.name)
            # In GNU date, `-u` forces TZ=UTC0 before parsing `-d`, so prefixing
            # `TZ=Asia/Taipei date -u -d ...` silently shifts cutoffs by +8 hours.
            self.assertNotRegex(
                body,
                r"TZ=Asia/Taipei\s+date\s+-u\b",
                f"{path.name} uses TZ=Asia/Taipei with date -u (shifts cutoff +8h)",
            )

    @unittest.skipUnless(sys.platform.startswith("linux"), "GNU date TZ= inside -d check requires Linux")
    def test_workflow_taipei_cutoff_expressions_convert_to_exact_utc(self):
        cases = [
            ("2026-12-26", "13:30:00", "2026-12-26T05:30:00Z"),
            ("2026-12-26", "16:00:00", "2026-12-26T08:00:00Z"),
            ("2026-12-26", "17:00:00", "2026-12-26T09:00:00Z"),
            ("2026-12-26", "20:00:00", "2026-12-26T12:00:00Z"),
            ("2026-12-26", "22:00:00", "2026-12-26T14:00:00Z"),
        ]
        for taipei_date, clock, expected_utc in cases:
            res = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'date -u -d "TZ=\\"Asia/Taipei\\" {taipei_date} {clock}" +%Y-%m-%dT%H:%M:%SZ',
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), expected_utc)

        for wf_name, expected_snippet in (
            ("refresh-market-close.yml", 'date -u -d "TZ=\\"Asia/Taipei\\" ${taipei_date} 13:30:00"'),
            ("refresh-mainforce-latest.yml", 'date -u -d "TZ=\\"Asia/Taipei\\" ${taipei_date} 16:00:00"'),
            ("refresh-etf-holdings.yml", 'date -u -d "TZ=\\"Asia/Taipei\\" ${taipei_date} 20:00:00"'),
            ("daily-refresh-watchdog.yml", 'date -u -d "TZ=\\"Asia/Taipei\\" ${taipei_date} $1"'),
            ("deploy-cloudflare-pages.yml", 'date -u -d "TZ=\\"Asia/Taipei\\" ${friday_date} 17:00:00"'),
        ):
            body = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
            self.assertIn(expected_snippet, body, wf_name)

    def test_legacy_schedule_triggers_remain_intact_until_cutover(self):
        expected_scheduled = {
            "backfill-kline-history.yml",
            "backfill-mainforce.yml",
            "daily-refresh-watchdog.yml",
            "deploy-cloudflare-pages.yml",
            "mirror-oci-caches.yml",
            "refresh-etf-holdings.yml",
            "refresh-mainforce-latest.yml",
            "refresh-market-close.yml",
        }
        actual_scheduled: set[str] = set()
        for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
            on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
            if isinstance(on_block, dict) and on_block.get("schedule"):
                actual_scheduled.add(path.name)
        self.assertEqual(actual_scheduled, expected_scheduled)

    def test_cloudflare_scheduler_matches_wrangler_and_workflow_inputs(self):
        wrangler_text = (ROOT / "ops" / "cloudflare-scheduler" / "wrangler.toml").read_text(
            encoding="utf-8"
        )
        toml_crons = re.findall(
            r'"([0-9*/,-]+ [0-9*/,-]+ [0-9*/,-]+ [0-9*/,-]+ [0-9*/,-]+)"',
            wrangler_text,
        )
        node = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "import { CRON_ROUTES } from './ops/cloudflare-scheduler/src/index.js'; console.log(JSON.stringify(CRON_ROUTES));",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        cron_routes = json.loads(node.stdout)
        self.assertEqual(set(toml_crons), set(cron_routes))
        self.assertLessEqual(len(toml_crons), 5)

        for route in cron_routes.values():
            wf_path = WORKFLOWS_DIR / route["workflow"]
            self.assertTrue(wf_path.is_file(), f"missing workflow: {route['workflow']}")
            parsed = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
            self.assertIn("workflow_dispatch", on_block)
            wd = on_block["workflow_dispatch"] or {}
            declared_inputs = set((wd.get("inputs") or {}).keys())
            self.assertTrue(
                set((route.get("inputs") or {}).keys()).issubset(declared_inputs),
                f"unknown inputs for {route['workflow']}",
            )


if __name__ == "__main__":
    unittest.main()
