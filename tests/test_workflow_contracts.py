"""Contract tests for GitHub Actions workflows, schedules, and Cloudflare scheduler."""
from __future__ import annotations

import json
import re
import subprocess
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
TAIPEI = ZoneInfo("Asia/Taipei")

TWSE_2027_OPENAPI_ROWS = [
    {"Date": "1160101", "Name": "中華民國開國紀念日", "Description": "依規定放假1日。"},
    {"Date": "1160104", "Name": "國曆新年開始交易日", "Description": "國曆新年開始交易。"},
    {
        "Date": "1160201",
        "Name": "農曆春節前最後交易日",
        "Description": "農曆春節前最後交易。<br>2月2日及2月3日市場無交易，僅辦理結算交割作業。<br>",
    },
    {"Date": "1160202", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
    {"Date": "1160203", "Name": "市場無交易，僅辦理結算交割作業。", "Description": ""},
    *[
        {
            "Date": f"11602{day:02d}",
            "Name": "農曆除夕及春節",
            "Description": (
                "依規定於2月4日至2月10日放假7日。"
                "2月6日及2月7日(初一及初二)適逢例假日，於2月9日（星期二）及2月10日（星期三）補假。"
            ),
        }
        for day in range(4, 11)
    ],
    {"Date": "1160211", "Name": "農曆春節後開始交易日", "Description": "農曆春節後開始交易。"},
    {
        "Date": "1160301",
        "Name": "和平紀念日",
        "Description": "和平紀念日為2月28日適逢星期日，於3月1日（星期一）補假1日。",
    },
    {
        "Date": "1161231",
        "Name": "117年中華民國開國紀念日",
        "Description": "中華民國開國紀念日為117年1月1日適逢星期六，於116年12月31日（星期五）補假1日。",
    },
]

TWSE_2027_RWD_ROWS = [
    {**row, "Description": row["Description"].replace("<br>", "\r\n")}
    for row in TWSE_2027_OPENAPI_ROWS
]


def _extract_python_blocks(workflow_name: str, step_id_or_name: str | None = None) -> list[str]:
    parsed = yaml.safe_load((WORKFLOWS_DIR / workflow_name).read_text(encoding="utf-8"))
    blocks: list[str] = []
    for job in parsed["jobs"].values():
        for step in job["steps"]:
            if step_id_or_name is not None and (
                step.get("id") != step_id_or_name and step.get("name") != step_id_or_name
            ):
                continue
            run_body = step.get("run") or ""
            for match in re.finditer(r"python3?\s+-\s+<<'PY'\n(.*?)\nPY\b", run_body, re.DOTALL):
                blocks.append(match.group(1))
    return blocks


def _load_inline_module(code: str, label: str) -> dict:
    namespace: dict = {"__name__": f"workflow_inline_{label}"}
    exec(compile(code, label, "exec"), namespace)
    return namespace


class WorkflowContractsTests(unittest.TestCase):
    def test_all_workflows_parse_valid_bash_and_avoid_gnu_date_utc_cutoff_bugs(self):
        workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreaterEqual(len(workflows), 11)
        for path in workflows:
            body = path.read_text(encoding="utf-8")
            parsed = yaml.safe_load(body)
            self.assertIsInstance(parsed, dict, path.name)
            # Forbid both `TZ=Asia/Taipei date -u` (+8h shift) and fragile `date -u -d`
            # shell cutoff arithmetic; all Taipei->UTC cutoffs must use Python ZoneInfo.
            self.assertNotRegex(
                body,
                r"TZ=Asia/Taipei\s+date\s+-u\b",
                f"{path.name} uses TZ=Asia/Taipei with date -u (shifts cutoff +8h)",
            )
            self.assertNotRegex(
                body,
                r"\bdate\s+-u\s+-d\b",
                f"{path.name} uses fragile GNU date -u -d instead of Python ZoneInfo",
            )
            for job_name, job in parsed["jobs"].items():
                for idx, step in enumerate(job["steps"]):
                    run_body = step.get("run")
                    if not run_body:
                        continue
                    sanitized = re.sub(r"\$\{\{[^}]+\}\}", "PLACEHOLDER", run_body)
                    res = subprocess.run(
                        ["bash", "-n"],
                        input=sanitized,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(
                        res.returncode,
                        0,
                        f"bash -n failed in {path.name} ({job_name} step {idx}): {res.stderr}",
                    )

    def test_preflight_inline_python_resolves_exact_utc_cutoffs_and_overnight_lag(self):
        stage_cases = [
            (
                "refresh-market-close.yml",
                datetime(2026, 12, 28, 13, 45, tzinfo=TAIPEI),
                date(2026, 12, 28),
                "2026-12-28T05:30:00Z",
                # Dec 28 delayed cron firing at Dec 29 00:15 Taipei (Dec 28 16:15Z):
                # MUST resolve Dec 28 session & 05:30:00Z cutoff so already_ok skips duplicate runs.
                datetime(2026, 12, 28, 16, 15, 31, tzinfo=timezone.utc),
                date(2026, 12, 28),
                "2026-12-28T05:30:00Z",
            ),
            (
                "refresh-mainforce-latest.yml",
                datetime(2026, 12, 28, 16, 20, tzinfo=TAIPEI),
                date(2026, 12, 28),
                "2026-12-28T08:00:00Z",
                datetime(2026, 12, 28, 19, 13, 15, tzinfo=timezone.utc),
                date(2026, 12, 28),
                "2026-12-28T08:00:00Z",
            ),
            (
                "deploy-cloudflare-pages.yml",
                datetime(2026, 12, 28, 17, 10, tzinfo=TAIPEI),
                date(2026, 12, 28),
                "2026-12-28T09:00:00Z",
                datetime(2026, 12, 28, 19, 58, 45, tzinfo=timezone.utc),
                date(2026, 12, 28),
                "2026-12-28T09:00:00Z",
            ),
            (
                "refresh-etf-holdings.yml",
                datetime(2026, 12, 28, 20, 40, tzinfo=TAIPEI),
                date(2026, 12, 28),
                "2026-12-28T12:00:00Z",
                # Dec 28 delayed ETF cron firing at Dec 29 07:57 Taipei (Dec 28 23:57Z):
                datetime(2026, 12, 28, 23, 57, 5, tzinfo=timezone.utc),
                date(2026, 12, 28),
                "2026-12-28T12:00:00Z",
            ),
        ]

        for (
            wf_name,
            ontime_dt,
            expected_ontime_date,
            expected_ontime_utc,
            lagged_dt,
            expected_lagged_date,
            expected_lagged_utc,
        ) in stage_cases:
            with self.subTest(workflow=wf_name):
                blocks = _extract_python_blocks(wf_name, "preflight")
                self.assertEqual(len(blocks), 1, f"expected 1 preflight Python block in {wf_name}")
                mod = _load_inline_module(blocks[0], wf_name)

                s_date, cutoff_utc = mod["resolve_session_and_cutoff"](ontime_dt)
                self.assertEqual(s_date, expected_ontime_date)
                self.assertEqual(cutoff_utc, expected_ontime_utc)

                lag_date, lag_utc = mod["resolve_session_and_cutoff"](lagged_dt)
                self.assertEqual(lag_date, expected_lagged_date)
                self.assertEqual(lag_utc, expected_lagged_utc)

                # Friday cron lagging into Saturday 00:30 Taipei still maps to Friday (trading day).
                fri_lag_date, _ = mod["resolve_session_and_cutoff"](
                    datetime(2026, 12, 19, 0, 30, tzinfo=TAIPEI)
                )
                self.assertEqual(fri_lag_date, date(2026, 12, 18))
                self.assertEqual(
                    mod["evaluate_session"](fri_lag_date, rows_fetcher=lambda _y: []),
                    "RUN:trading_day:2026-12-18",
                )

                # Monday holiday (2027-03-01) lagging into Tuesday 00:30 Taipei skips as holiday.
                hol_lag_date, _ = mod["resolve_session_and_cutoff"](
                    datetime(2027, 3, 2, 0, 30, tzinfo=TAIPEI)
                )
                self.assertEqual(hol_lag_date, date(2027, 3, 1))
                self.assertEqual(
                    mod["evaluate_session"](hol_lag_date, rows_fetcher=lambda _y: TWSE_2027_OPENAPI_ROWS),
                    "SKIP:official_holiday:2027-03-01",
                )

        # Saturday TDCC gate Friday cutoff works on Saturday AND if lagged into Sunday morning.
        tdcc_blocks = _extract_python_blocks("deploy-cloudflare-pages.yml", "tdcc-gate")
        self.assertGreaterEqual(len(tdcc_blocks), 1)
        tdcc_mod = _load_inline_module(tdcc_blocks[0], "deploy-tdcc-gate")
        self.assertEqual(
            tdcc_mod["resolve_friday_cutoff_utc"](datetime(2026, 12, 26, 9, 30, tzinfo=TAIPEI)),
            "2026-12-25T09:00:00Z",
        )
        self.assertEqual(
            tdcc_mod["resolve_friday_cutoff_utc"](datetime(2026, 12, 27, 1, 30, tzinfo=TAIPEI)),
            "2026-12-25T09:00:00Z",
        )

        # Watchdog resolves exact UTC cutoffs and overnight delayed runs accurately.
        wd_blocks = _extract_python_blocks("daily-refresh-watchdog.yml")
        self.assertEqual(len(wd_blocks), 1)
        wd_mod = _load_inline_module(wd_blocks[0], "daily-refresh-watchdog.yml")

        daytime = wd_mod["resolve_watchdog_context"](datetime(2026, 12, 28, 18, 35, tzinfo=TAIPEI))
        self.assertFalse(daytime["is_overnight"])
        self.assertEqual(daytime["session_date"], "2026-12-28")
        self.assertEqual(daytime["session_dow"], 1)
        self.assertEqual(
            daytime["cutoffs"],
            {
                "13:30:00": "2026-12-28T05:30:00Z",
                "16:00:00": "2026-12-28T08:00:00Z",
                "17:00:00": "2026-12-28T09:00:00Z",
                "20:00:00": "2026-12-28T12:00:00Z",
                "22:00:00": "2026-12-28T14:00:00Z",
            },
        )

        overnight = wd_mod["resolve_watchdog_context"](
            datetime(2026, 12, 28, 17, 9, 4, tzinfo=timezone.utc)  # 2026-12-29 01:09 Taipei
        )
        self.assertTrue(overnight["is_overnight"])
        self.assertEqual(overnight["session_date"], "2026-12-28")
        self.assertEqual(overnight["session_dow"], 1)
        self.assertEqual(overnight["cutoffs"]["13:30:00"], "2026-12-28T05:30:00Z")
        self.assertEqual(overnight["cutoffs"]["20:00:00"], "2026-12-28T12:00:00Z")

        # Wednesday night delayed past midnight into Thursday 01:00 Taipei preserves session_dow=3.
        wed_overnight = wd_mod["resolve_watchdog_context"](
            datetime(2026, 12, 31, 1, 0, tzinfo=TAIPEI)
        )
        self.assertTrue(wed_overnight["is_overnight"])
        self.assertEqual(wed_overnight["session_date"], "2026-12-30")
        self.assertEqual(wed_overnight["session_dow"], 3)

    def test_all_workflow_holiday_parsers_classify_2027_feb01_and_legacy_rows_consistently(self):
        legacy_2022 = [
            {"Date": "1110126", "Name": "農曆春節前最後交易日", "Description": "農曆春節前最後交易。"},
            {"Date": "1110127", "Name": "農曆春節前最後交易日", "Description": "1月27日市場無交易，僅辦理結算交割作業。"},
            {"Date": "1110128", "Name": "農曆春節前最後交易日", "Description": "1月28日市場無交易，僅辦理結算交割作業。"},
        ]
        for wf_name, step_id in (
            ("refresh-market-close.yml", "preflight"),
            ("refresh-mainforce-latest.yml", "preflight"),
            ("refresh-etf-holdings.yml", "preflight"),
            ("deploy-cloudflare-pages.yml", "preflight"),
            ("daily-refresh-watchdog.yml", None),
        ):
            blocks = _extract_python_blocks(wf_name, step_id)
            mod = _load_inline_module(blocks[0], f"{wf_name}_cal")
            eval_session = mod["evaluate_session"]
            for fmt, rows in (("openapi", TWSE_2027_OPENAPI_ROWS), ("rwd", TWSE_2027_RWD_ROWS)):
                with self.subTest(workflow=wf_name, format=fmt):
                    self.assertEqual(
                        eval_session(date(2027, 2, 1), rows_fetcher=lambda _y, r=rows: r),
                        "RUN:trading_day:2027-02-01",
                    )
                    self.assertEqual(
                        eval_session(date(2027, 1, 4), rows_fetcher=lambda _y, r=rows: r),
                        "RUN:trading_day:2027-01-04",
                    )
                    self.assertEqual(
                        eval_session(date(2027, 2, 11), rows_fetcher=lambda _y, r=rows: r),
                        "RUN:trading_day:2027-02-11",
                    )
                    for closed_weekday in (
                        date(2027, 1, 1),
                        date(2027, 2, 2),
                        date(2027, 2, 3),
                        date(2027, 2, 4),
                        date(2027, 2, 5),
                        date(2027, 2, 8),
                        date(2027, 2, 9),
                        date(2027, 2, 10),
                        date(2027, 3, 1),
                        date(2027, 12, 31),
                    ):
                        self.assertEqual(
                            eval_session(closed_weekday, rows_fetcher=lambda _y, r=rows: r),
                            f"SKIP:official_holiday:{closed_weekday.isoformat()}",
                        )
                    self.assertEqual(
                        eval_session(date(2027, 2, 6), rows_fetcher=lambda _y, r=rows: r),
                        "SKIP:weekend:2027-02-06",
                    )
                    self.assertEqual(
                        eval_session(date(2022, 1, 26), rows_fetcher=lambda _y: legacy_2022),
                        "RUN:trading_day:2022-01-26",
                    )
                    self.assertEqual(
                        eval_session(date(2022, 1, 27), rows_fetcher=lambda _y: legacy_2022),
                        "SKIP:official_holiday:2022-01-27",
                    )

    def test_backfill_mainforce_workflow_exposes_gap_repair_inputs_and_diagnostics(self):
        path = WORKFLOWS_DIR / "backfill-mainforce.yml"
        body = path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(body)
        on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
        inputs = on_block["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["stock_limit"]["default"], "240")
        for key in (
            "target_dates",
            "gap_lookback_sessions",
            "gap_max_sessions",
            "gap_stock_limit",
            "ignore_cooldown",
            "audit_only",
        ):
            self.assertIn(key, inputs, f"missing workflow_dispatch input {key}")
        for flag in (
            "--target-dates",
            "--gap-lookback-sessions",
            "--gap-max-sessions",
            "--gap-stock-limit",
            "--ignore-cooldown",
            "--audit-only",
            "artifacts/mainforce-backfill.json",
            "audit_after",
            "gap_repair_summary",
            "Upload backfill diagnostics",
        ):
            self.assertIn(flag, body)

    def test_validated_sqlite_checkpoint_contracts_and_evaluators(self):
        import sqlite3
        import tempfile

        # 1. Structural & ordering checks across the 3 writer workflows.
        mf_body = (WORKFLOWS_DIR / "refresh-mainforce-latest.yml").read_text(encoding="utf-8")
        mf_steps = yaml.safe_load(mf_body)["jobs"]["refresh"]["steps"]
        mf_names = [s.get("name") for s in mf_steps]
        restore_mf = next(s for s in mf_steps if s.get("name") == "Restore SQLite market cache")
        self.assertEqual(restore_mf["uses"], "actions/cache/restore@v5")
        self.assertTrue(restore_mf["with"]["fail-on-cache-miss"])
        self.assertLess(
            mf_names.index("Refresh latest broker branch data"),
            mf_names.index("Evaluate validated SQLite checkpoint"),
        )
        self.assertLess(
            mf_names.index("Evaluate validated SQLite checkpoint"),
            mf_names.index("Save validated SQLite market cache"),
        )
        self.assertLess(
            mf_names.index("Save validated SQLite market cache"),
            mf_names.index("Enforce stage exit status"),
        )

        mc_body = (WORKFLOWS_DIR / "refresh-market-close.yml").read_text(encoding="utf-8")
        mc_steps = yaml.safe_load(mc_body)["jobs"]["refresh"]["steps"]
        mc_names = [s.get("name") for s in mc_steps]
        restore_mc = next(s for s in mc_steps if s.get("name") == "Restore SQLite market cache")
        self.assertEqual(restore_mc["uses"], "actions/cache/restore@v5")
        self.assertTrue(restore_mc["with"]["fail-on-cache-miss"])
        self.assertLess(
            mc_names.index("Refresh official post-close market data"),
            mc_names.index("Save validated SQLite market cache"),
        )
        self.assertLess(
            mc_names.index("Save validated SQLite market cache"),
            mc_names.index("Patch Taiwan K-lines into the cached Pages snapshot"),
        )

        dep_body = (WORKFLOWS_DIR / "deploy-cloudflare-pages.yml").read_text(encoding="utf-8")
        dep_steps = yaml.safe_load(dep_body)["jobs"]["deploy"]["steps"]
        dep_names = [s.get("name") for s in dep_steps]
        self.assertIn("--checkpoint-report artifacts/deploy-refresh-checkpoint.json", dep_body)
        self.assertLess(
            dep_names.index("Export static API cache"),
            dep_names.index("Evaluate validated SQLite checkpoint on export failure"),
        )
        self.assertLess(
            dep_names.index("Evaluate validated SQLite checkpoint on export failure"),
            dep_names.index("Save validated SQLite checkpoint on downstream failure"),
        )
        self.assertLess(
            dep_names.index("Save validated SQLite checkpoint on downstream failure"),
            dep_names.index("Enforce export exit status"),
        )
        self.assertLess(
            dep_names.index("Enforce export exit status"),
            dep_names.index("Build static frontend"),
        )

        # 2. Directly execute each workflow's inline checkpoint evaluator on valid vs corrupt/unvalidated DBs.
        mf_mod = _load_inline_module(
            _extract_python_blocks("refresh-mainforce-latest.yml", "checkpoint")[0],
            "mf_checkpoint",
        )
        mc_mod = _load_inline_module(
            _extract_python_blocks("refresh-market-close.yml", "db-checkpoint")[0],
            "mc_checkpoint",
        )
        dep_mod = _load_inline_module(
            _extract_python_blocks("deploy-cloudflare-pages.yml", "export-checkpoint")[0],
            "dep_checkpoint",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_db = tmp_dir / "valid.db"
            conn = sqlite3.connect(str(valid_db))
            conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            conn.close()

            corrupt_db = tmp_dir / "corrupt.db"
            corrupt_db.write_bytes(b"not a valid sqlite database file at all")

            report_path = tmp_dir / "report.json"

            # Mainforce checkpoint evaluator
            report_path.write_text(json.dumps({"status": "success", "skipped_refresh": False}), encoding="utf-8")
            self.assertTrue(mf_mod["evaluate_checkpoint"](report_path, valid_db)[0])
            self.assertFalse(mf_mod["evaluate_checkpoint"](report_path, corrupt_db)[0])

            report_path.write_text(json.dumps({"status": "success", "skipped_refresh": True, "database_checkpoint_ready": False}), encoding="utf-8")
            self.assertFalse(mf_mod["evaluate_checkpoint"](report_path, valid_db)[0])

            report_path.write_text(json.dumps({"status": "failed", "database_checkpoint_ready": True}), encoding="utf-8")
            self.assertTrue(mf_mod["evaluate_checkpoint"](report_path, valid_db)[0])

            report_path.write_text(json.dumps({"status": "failed", "database_checkpoint_ready": False}), encoding="utf-8")
            self.assertFalse(mf_mod["evaluate_checkpoint"](report_path, valid_db)[0])

            # Market-close checkpoint evaluator
            report_path.write_text(json.dumps({"status": "success", "skipped_refresh": False}), encoding="utf-8")
            self.assertTrue(mc_mod["evaluate_checkpoint"](report_path, valid_db)[0])
            with self.assertRaises(Exception):
                mc_mod["evaluate_checkpoint"](report_path, corrupt_db)

            report_path.write_text(json.dumps({"status": "success", "skipped_refresh": True, "database_checkpoint_ready": False}), encoding="utf-8")
            self.assertFalse(mc_mod["evaluate_checkpoint"](report_path, valid_db)[0])

            # Deploy failure checkpoint evaluator (strict boolean database_checkpoint_ready is True)
            report_path.write_text(json.dumps({"database_checkpoint_ready": True}), encoding="utf-8")
            self.assertTrue(dep_mod["evaluate_export_checkpoint"](report_path, valid_db)[0])
            self.assertFalse(dep_mod["evaluate_export_checkpoint"](report_path, corrupt_db)[0])

            report_path.write_text(json.dumps({"database_checkpoint_ready": False}), encoding="utf-8")
            self.assertFalse(dep_mod["evaluate_export_checkpoint"](report_path, valid_db)[0])

            self.assertFalse(dep_mod["evaluate_export_checkpoint"](tmp_dir / "missing.json", valid_db)[0])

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
