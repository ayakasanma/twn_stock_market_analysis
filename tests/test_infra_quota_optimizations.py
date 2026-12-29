from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.scheduled_refresh import (
    TWSE_HOLIDAY_SCHEDULE_URL,
    TWSE_RWD_HOLIDAY_SCHEDULE_URL,
    resolve_scheduled_target,
    scheduled_data_snapshot,
    twse_market_session,
    validate_mainforce_snapshot,
)
from backend.services.sinotrade_chip_loader import SNAPSHOT_ROW_FLOOR_POLICY
from scripts.backfill_kline_history import (
    backfill_batch as kline_backfill_batch,
    ensure_history_audit_table,
    select_candidates as select_kline_candidates,
)
from scripts.backfill_mainforce import (
    _non_cooldown_spans,
    backfill_mainforce_batch,
)
from scripts.ops.oci_pipeline import (
    _stage_already_promoted_today,
    record_state,
    stage_command,
)
from scripts.ops.oci_shadow_acceptance import (
    expected_market_sessions,
    load_official_calendar,
)
from scripts.refresh_daily_stage import (
    _format_stock_list_error,
    _merge_delta_mainforce_summary,
    should_retry_mainforce_attempt,
)


ROOT = Path(__file__).resolve().parents[1]


class TwseHolidayYearRolloverTests(unittest.TestCase):
    def test_twse_market_session_falls_back_to_rwd_when_openapi_rolls_over(self):
        calls: list[str] = []

        class FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        def fake_get(url, params=None, **_kwargs):
            calls.append(url)
            if url == TWSE_HOLIDAY_SCHEDULE_URL:
                # OpenAPI already rolled over to ROC 116 (2027) in late Dec 2026.
                return FakeResp([{"Date": "1160101", "Name": "開國紀念日", "Description": "放假1日"}])
            if url == TWSE_RWD_HOLIDAY_SCHEDULE_URL:
                self.assertEqual(params, {"date": "20260101", "response": "json"})
                return FakeResp(
                    {
                        "stat": "ok",
                        "data": [["2026-12-25", "行憲紀念日", "依規定放假1日。"]],
                    }
                )
            raise AssertionError(f"unexpected URL: {url}")

        with patch("backend.services.scheduled_refresh.requests.get", side_effect=fake_get):
            status = twse_market_session(date(2026, 12, 25))

        self.assertFalse(status["is_trading_day"])
        self.assertEqual(status["reason"], "official_closed")
        self.assertEqual(status["calendar_source"], "twse_rwd_year")
        self.assertTrue(status["calendar_fetch_ok"])
        self.assertEqual(len(calls), 2)

    def test_resolve_scheduled_target_caches_holiday_fetch_across_loop(self):
        fetch_count = 0

        class FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        def fake_get(url, params=None, **_kwargs):
            nonlocal fetch_count
            fetch_count += 1
            if url == TWSE_HOLIDAY_SCHEDULE_URL:
                return FakeResp(
                    [
                        {"Date": "1151225", "Name": "行憲紀念日", "Description": "依規定放假1日。"},
                    ]
                )
            raise AssertionError(f"unexpected URL: {url}")

        with patch("backend.services.scheduled_refresh.requests.get", side_effect=fake_get):
            # Sunday 2026-12-27 -> skips Sun, Sat, and Fri Dec 25 holiday -> lands on Dec 24.
            target, status = resolve_scheduled_target(
                "market-close",
                now=datetime(2026, 12, 27, 14, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            )

        self.assertEqual(target, date(2026, 12, 24))
        self.assertTrue(status["is_trading_day"])
        self.assertEqual(fetch_count, 1)

    def test_oci_shadow_acceptance_recovers_from_december_rollover_and_fresh_january(self):
        class FakeUrlopenResponse:
            def __init__(self, payload: bytes):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self._payload

        def fake_urlopen_dec(request, timeout=30):
            url = request.full_url if hasattr(request, "full_url") else str(request)
            if url == TWSE_HOLIDAY_SCHEDULE_URL:
                return FakeUrlopenResponse(
                    json.dumps([{"Date": "1160101", "Name": "開國紀念日", "Description": "放假"}]).encode()
                )
            if "date=20260101" in url:
                return FakeUrlopenResponse(
                    json.dumps(
                        {
                            "stat": "ok",
                            "data": [["2026-12-25", "行憲紀念日", "依規定放假1日。"]],
                        }
                    ).encode()
                )
            raise AssertionError(f"unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "calendar.json"
            now = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)
            with patch("scripts.ops.oci_shadow_acceptance.urllib.request.urlopen", side_effect=fake_urlopen_dec):
                rows, evidence = load_official_calendar(cache, now=now)
            self.assertEqual(evidence["source"], "twse_rwd_year")
            self.assertEqual(evidence["covered_years"], [2026])
            sessions = expected_market_sessions(rows, now=now, count=3)
            self.assertEqual(sessions, ["2026-12-22", "2026-12-23", "2026-12-24"])

        def fake_urlopen_jan(request, timeout=30):
            url = request.full_url if hasattr(request, "full_url") else str(request)
            if url == TWSE_HOLIDAY_SCHEDULE_URL:
                return FakeUrlopenResponse(
                    json.dumps([{"Date": "1160101", "Name": "開國紀念日", "Description": "放假"}]).encode()
                )
            if "date=20260101" in url:
                return FakeUrlopenResponse(
                    json.dumps(
                        {
                            "stat": "ok",
                            "data": [["2026-12-25", "行憲紀念日", "依規定放假1日。"]],
                        }
                    ).encode()
                )
            raise AssertionError(f"unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "fresh-jan.json"
            now = datetime(2027, 1, 4, 8, 0, tzinfo=timezone.utc)
            with patch("scripts.ops.oci_shadow_acceptance.urllib.request.urlopen", side_effect=fake_urlopen_jan):
                rows, evidence = load_official_calendar(cache, now=now)
            self.assertEqual(evidence["covered_years"], [2026, 2027])
            sessions = expected_market_sessions(rows, now=now, count=5)
            self.assertNotIn("2026-12-25", sessions)
            self.assertNotIn("2027-01-01", sessions)


class MainforceSmartRetryTests(unittest.TestCase):
    def test_deterministic_same_date_shortfall_skips_redundant_retry(self):
        summary = {
            "stocks_requested": 1957,
            "stocks_loaded": 1826,
            "failed_count": 0,
            "stocks_empty_or_untrusted": 131,
            "source_date_counts": {"2026-12-24": 1826},
        }
        should_retry, reason = should_retry_mainforce_attempt(summary, "2026-12-24")
        self.assertFalse(should_retry)
        self.assertEqual(reason, "deterministic_same_date_shortfall_without_network_errors")

    def test_network_failures_or_lagged_dates_still_retry(self):
        net_fail = {
            "stocks_requested": 1957,
            "stocks_loaded": 1800,
            "failed_count": 120,
            "source_date_counts": {"2026-12-24": 1800},
        }
        self.assertEqual(should_retry_mainforce_attempt(net_fail, "2026-12-24"), (True, "transient_network_failures"))

        lagged = {
            "stocks_requested": 1957,
            "stocks_loaded": 1800,
            "failed_count": 0,
            "source_date_counts": {"2026-12-24": 1500, "2026-12-23": 300},
        }
        self.assertEqual(should_retry_mainforce_attempt(lagged, "2026-12-24"), (True, "upstream_source_date_lag"))

    def test_delta_retry_merge_satisfies_mainforce_validator(self):
        base = {
            "stocks_requested": 1950,
            "stocks_loaded": 1800,
            "failed_count": 150,
            "stocks_empty_or_untrusted": 0,
            "stocks_below_required_rows": 0,
            "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
            "source_date_counts": {"2026-12-24": 1800},
        }
        delta = {
            "stocks_requested": 150,
            "stocks_loaded": 120,
            "failed_count": 10,
            "stocks_empty_or_untrusted": 20,
            "stocks_below_required_rows": 0,
            "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
            "source_date_counts": {"2026-12-24": 120},
        }
        merged = _merge_delta_mainforce_summary(base, delta, target_iso="2026-12-24")
        self.assertTrue(merged["delta_retry"])
        self.assertEqual(merged["stocks_requested"], 1950)
        self.assertEqual(merged["stocks_loaded"], 1920)
        snapshot = {
            "target_date": "2026-12-24",
            "stock_count": 1980,
            "target_kline_stocks": 1950,
            "latest_mainforce_date": "2026-12-24",
            "target_mainforce_stocks": 1920,
            "target_mainforce_below_required_stocks": 0,
        }
        self.assertTrue(validate_mainforce_snapshot(snapshot, current_run=merged)["ok"])

    def test_stock_list_error_surfaces_underlying_details(self):
        msg = _format_stock_list_error(
            {"error": "timeout", "source_errors": {"twse": "503"}},
            0,
            1800,
        )
        self.assertIn("timeout", msg)
        self.assertIn("twse", msg)


class BackfillCooldownTests(unittest.TestCase):
    def test_kline_backfill_cooldown_skips_zero_progress_partial_retry(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(
                text(
                    "CREATE TABLE kline_technical "
                    "(stock_id TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('1111'), ('2222'), ('3333')"))
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('1111', '2026-12-24', 10, 11, 9, 10, 100),"
                    "('2222', '2026-12-24', 20, 21, 19, 20, 100),"
                    "('3333', '2026-12-24', 30, 31, 29, 30, 100)"
                )
            )

        with Session(engine) as db:
            ensure_history_audit_table(db)
            db.execute(
                text(
                    """
                    INSERT INTO kline_history_backfill VALUES
                      ('1111', 'finmind', '2016-01-01', '2026-12-24', 1957, 1957, 'partial_retry', '2026-12-20'),
                      ('2222', 'finmind', '2016-01-01', '2026-12-24', 1000, 1500, 'partial_retry', '2026-12-20'),
                      ('3333', 'finmind', '2016-01-01', '2026-12-24', 1957, 1957, 'partial_retry', '2026-11-01')
                    """
                )
            )
            db.commit()
            candidates = select_kline_candidates(
                db,
                limit=10,
                target_bars=2520,
                partial_retry_cooldown_days=21,
                reference_date=date(2026, 12, 25),
            )
            self.assertEqual(candidates, ["3333", "2222"])

            # When all remaining candidates are on cooldown, backfill_batch is a clean no-op.
            db.execute(
                text(
                    "UPDATE kline_history_backfill SET rows_before=rows_after, attempted_at='2026-12-24'"
                )
            )
            db.commit()
            with patch("scripts.backfill_kline_history.taipei_today", return_value=date(2026, 12, 25)):
                result = kline_backfill_batch(
                    db,
                    limit=10,
                    target_bars=2520,
                    years=10,
                    partial_retry_cooldown_days=21,
                )
            self.assertEqual(result["status"], "already_ready")
            self.assertEqual(result["stocks"], 0)
            self.assertFalse(result["database_mutated"])

    def test_mainforce_backfill_miss_cooldown_and_span_splitting(self):
        spans = _non_cooldown_spans(
            [date(2026, 8, 26), date(2026, 8, 27), date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7), date(2026, 11, 2)],
            {date(2026, 8, 26), date(2026, 8, 27), date(2026, 10, 7)},
        )
        self.assertEqual(spans, [(date(2026, 10, 5), date(2026, 10, 6)), (date(2026, 11, 2), date(2026, 11, 2))])

        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(
                text(
                    "CREATE TABLE kline_technical "
                    "(date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE daily_chip "
                    "(date TEXT, stock_id TEXT, securities_trader_id TEXT, securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER)"
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('2249'), ('8358')"))
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('2026-12-22', '2249', 10, 11, 9, 10, 100),"
                    "('2026-12-23', '2249', 10, 11, 9, 10, 100),"
                    "('2026-12-24', '2249', 10, 11, 9, 10, 100),"
                    "('2026-12-24', '8358', 220, 226, 215, 225, 100)"
                )
            )

        fake_miss_result = {
            "loaded_total": 0,
            "tasks_planned": 2,
            "tasks_skipped_existing": 0,
            "items": [
                {"stock_id": "2249", "date": "2026-12-22", "loaded": 0, "error": "Sinotrade mainforce table is missing"},
                {"stock_id": "2249", "date": "2026-12-23", "loaded": 0, "error": "Sinotrade mainforce table is missing"},
            ],
        }
        with Session(engine) as db, patch(
            "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 25)
        ), patch(
            "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
            return_value=fake_miss_result,
        ) as loader:
            first = backfill_mainforce_batch(db, limit=10, history_days=60, min_days=60, miss_cooldown_days=30)
            self.assertEqual(first["status"], "completed")
            self.assertEqual(first["as_of"], "2026-12-24")
            self.assertEqual(first["history_end_date"], "2026-12-23")
            # Stock 8358 is missing ONLY on as_of (2026-12-24) and must never be touched by tolerant backfill.
            self.assertEqual(first["stock_ids"], ["2249"])
            self.assertEqual(first["misses_recorded"], 2)
            self.assertTrue(first["database_mutated"])
            self.assertEqual(loader.call_count, 1)
            _, kwargs = loader.call_args
            self.assertEqual(kwargs["start_date"], date(2026, 12, 22))
            self.assertEqual(kwargs["end_date"], date(2026, 12, 23))

            second = backfill_mainforce_batch(db, limit=10, history_days=60, min_days=60, miss_cooldown_days=30)
            self.assertEqual(second["status"], "already_ready")
            self.assertEqual(second["history_end_date"], "2026-12-23")
            self.assertEqual(second["stocks"], 0)
            self.assertEqual(second["skipped_cooldown_stocks"], 1)
            self.assertFalse(second["database_mutated"])
            self.assertEqual(loader.call_count, 1)


class OciPipelineAndOpsHardeningTests(unittest.TestCase):
    def test_stage_command_uses_taipei_sunday_and_market_close_retries(self):
        cmd, _ = stage_command("market-close", "/usr/bin/python3", Path("/tmp/run"))
        self.assertIn("--attempts", cmd)
        self.assertIn("3", cmd)
        self.assertIn("--retry-seconds", cmd)

        # Saturday 18:20 UTC == Sunday 02:20 Asia/Taipei -> must select 240 batch.
        sat_utc_sun_taipei = datetime(2026, 12, 26, 18, 20, tzinfo=timezone.utc)
        with patch("scripts.ops.oci_pipeline.datetime") as fake_dt:
            fake_dt.now.side_effect = lambda tz=None: sat_utc_sun_taipei.astimezone(tz) if tz else sat_utc_sun_taipei.replace(tzinfo=None)
            bf_cmd, _ = stage_command("mainforce-backfill", "/usr/bin/python3", Path("/tmp/run"))
        self.assertIn("240", bf_cmd)

    def test_idempotent_stage_skip_only_matches_promoted_same_day_incremental_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime(2026, 12, 24, 6, 15, tzinfo=timezone.utc)  # 14:15 Taipei
            record_state(
                root,
                {
                    "run_id": "20261224T135500-market-close-1",
                    "stage": "market-close",
                    "started_at": "2026-12-24T05:50:00Z",
                    "finished_at": "2026-12-24T05:58:00Z",
                    "status": "success",
                    "database_promoted": True,
                    "site_promoted": True,
                    "publish_target": "shadow",
                },
            )
            record_state(
                root,
                {
                    "run_id": "20261224T204000-etf-2",
                    "stage": "etf",
                    "started_at": "2026-12-24T12:40:00Z",
                    "finished_at": "2026-12-24T12:45:00Z",
                    "status": "cacheable_partial",
                    "database_promoted": True,
                    "site_promoted": False,
                    "publish_target": "shadow",
                },
            )
            hit = _stage_already_promoted_today(root, stage="market-close", publish_target="shadow", now=now)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["run_id"], "20261224T135500-market-close-1")
            # Different publish target or cacheable_partial ETF or full stage must NOT skip.
            self.assertIsNone(_stage_already_promoted_today(root, stage="market-close", publish_target="production", now=now))
            self.assertIsNone(_stage_already_promoted_today(root, stage="etf", publish_target="shadow", now=now))
            self.assertIsNone(_stage_already_promoted_today(root, stage="full", publish_target="shadow", now=now))

    def test_ops_scripts_docker_and_workflows_contracts(self):
        sync_release = (ROOT / "ops" / "oci" / "bin" / "sync-release.sh").read_text(encoding="utf-8")
        self.assertIn("skipping in-place rebuild", sync_release)
        self.assertIn("bootstrap-marker-status", sync_release)
        self.assertIn("Refusing to re-grant bootstrap sudo", sync_release)

        waiter = (ROOT / "ops" / "oci" / "terraform" / "capacity-waiter-retry.sh").read_text(encoding="utf-8")
        self.assertIn("NotAuthorizedOrNotFound", waiter)
        self.assertIn("retaining pending-instance-id", waiter)

        main_tf = (ROOT / "ops" / "oci" / "terraform" / "main.tf").read_text(encoding="utf-8")
        self.assertIn("local.x86_image_ocid", main_tf)
        self.assertIn("ignore_changes = [source_details[0].source_id]", main_tf)

        notifier = (ROOT / "ops" / "oci" / "bin" / "notify-failure.py").read_text(encoding="utf-8")
        self.assertIn("ssl.create_default_context()", notifier)
        self.assertIn("SMTP_SSL", notifier)

        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM node:22-slim", dockerfile)
        self.assertIn("ca-certificates", dockerfile)
        self.assertIn("USER appuser", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)

        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        for excluded in ("frontend/public/static-api", "*.db-wal", "*.db-shm", "ops/", "tests/"):
            self.assertIn(excluded, dockerignore)

        # Validate YAML syntax and CLI safety across every GitHub workflow.
        for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            body = wf.read_text(encoding="utf-8")
            parsed = yaml.safe_load(body)
            self.assertIsInstance(parsed, dict, wf.name)
            # gh CLI --jq takes a single expression and rejects jq's --arg flags.
            self.assertNotIn("--jq --arg", body, f"invalid gh --jq --arg in {wf.name}")

        for incremental_wf in ("refresh-market-close.yml", "refresh-etf-holdings.yml"):
            body = (ROOT / ".github" / "workflows" / incremental_wf).read_text(encoding="utf-8")
            self.assertNotIn("--output artifacts/market-close-kline-patch.json", body)
            self.assertNotIn("--output artifacts/etf-patch.json", body)
            self.assertIn('test -n "${CLOUDFLARE_API_TOKEN:-}"', body)
            self.assertIn('test -n "${CLOUDFLARE_ACCOUNT_ID:-}"', body)

        research_wf = (ROOT / ".github" / "workflows" / "validate-strategy-research.yml").read_text(encoding="utf-8")
        self.assertIn("--output-dir artifacts/strategy-research", research_wf)
        self.assertIn('--github-step-summary "${GITHUB_STEP_SUMMARY}"', research_wf)
        self.assertNotIn("--full-out", research_wf)
        self.assertIn("diff -u /tmp/strategy-cache-before.sha256 /tmp/strategy-cache-after.sha256", research_wf)

        watchdog_wf = (ROOT / ".github" / "workflows" / "daily-refresh-watchdog.yml").read_text(encoding="utf-8")
        self.assertIn('[ "${session_dow}" -eq 3 ]', watchdog_wf)

        # Validate bash syntax of every OCI shell script.
        for script in sorted((ROOT / "ops" / "oci").rglob("*.sh")):
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
