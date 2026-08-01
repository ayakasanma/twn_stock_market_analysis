import unittest
from datetime import datetime
from pathlib import Path

from scripts.ops.gcp_dispatcher import TAIPEI, due_events, marker_key, recent_events


class DispatcherScheduleTests(unittest.TestCase):
    def test_terraform_injects_project_id_into_dispatcher(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        service = terraform.split(
            'resource "google_cloud_run_v2_service" "dispatcher"', 1
        )[1].split('resource "google_cloud_run_v2_service_iam_member"', 1)[0]
        self.assertRegex(
            service,
            r'name\s*=\s*"GOOGLE_CLOUD_PROJECT"\s+value\s*=\s*var\.project_id',
        )

    def test_artifact_registry_keeps_only_two_rollback_images(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        repository = terraform.split(
            'resource "google_artifact_registry_repository" "pipeline"', 1
        )[1].split('resource "google_service_account" "builder"', 1)[0]
        self.assertIn("cleanup_policy_dry_run = false", repository)
        self.assertRegex(repository, r"keep_count\s*=\s*2")
        self.assertRegex(repository, r'tag_state\s*=\s*"ANY"')
        self.assertNotIn("older_than", repository)

    def test_default_service_accounts_are_deprivileged_not_deleted(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        resource = terraform.split(
            'resource "google_project_default_service_accounts" "deprivilege"', 1
        )[1].split('resource "google_storage_bucket" "authority"', 1)[0]
        self.assertRegex(resource, r'action\s*=\s*"DEPRIVILEGE"')
        self.assertNotRegex(resource, r'action\s*=\s*"(?:DELETE|DISABLE)"')

    def test_dispatcher_can_reconcile_cloud_run_operations(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        self.assertIn('permissions = ["run.operations.get"]', terraform)
        self.assertIn(
            "google_project_iam_member.dispatcher_operation_viewer", terraform
        )

    def test_acceptance_runs_after_next_morning_backup(self) -> None:
        now = datetime(2026, 7, 30, 2, 20, tzinfo=TAIPEI)
        self.assertIn(
            "acceptance-0215", {event.event_id for _, event in due_events(now)}
        )

    def test_market_close_attempt_is_due_in_its_bounded_window(self):
        rows = due_events(datetime(2026, 7, 28, 13, 47, tzinfo=TAIPEI))
        self.assertEqual([event.event_id for _, event in rows], ["market-close-1345"])

    def test_market_close_attempt_expires_before_next_slot(self):
        rows = due_events(datetime(2026, 7, 28, 13, 55, 1, tzinfo=TAIPEI))
        self.assertEqual(rows, [])

    def test_official_friday_runs_every_required_daily_slot(self):
        cases = (
            ((13, 45), {"market-close-1345"}),
            ((16, 20), {"mainforce-1620"}),
            ((17, 10), {"full-1710"}),
            ((20, 40), {"etf-2040"}),
            ((22, 40), {"etf-2240"}),
            # The 22:40 ETF remains in its reconciliation window while the
            # independent 23:10 acceptance event becomes due.
            ((23, 10), {"etf-2240", "acceptance-2310"}),
        )
        for (hour, minute), expected in cases:
            with self.subTest(hour=hour, minute=minute):
                rows = due_events(
                    datetime(2026, 7, 31, hour, minute, tzinfo=TAIPEI)
                )
                self.assertEqual({event.event_id for _, event in rows}, expected)

    def test_friday_session_next_morning_evidence_runs_on_saturday(self):
        cases = (
            ((1, 30), {"backup-0130"}),
            ((2, 15), {"backup-0130", "acceptance-0215"}),
            (
                (2, 30),
                {"backup-0130", "acceptance-0215", "kline-backfill-0230"},
            ),
        )
        for (hour, minute), expected in cases:
            with self.subTest(hour=hour, minute=minute):
                rows = due_events(
                    datetime(2026, 8, 1, hour, minute, tzinfo=TAIPEI)
                )
                self.assertEqual({event.event_id for _, event in rows}, expected)

    def test_full_lro_is_reconciled_after_original_catchup_window(self):
        now = datetime(2026, 7, 28, 20, 30, tzinfo=TAIPEI)
        self.assertNotIn("full-1710", {event.event_id for _, event in due_events(now)})
        self.assertIn("full-1710", {event.event_id for _, event in recent_events(now)})

    def test_weekend_jobs_do_not_dispatch_on_weekday(self):
        rows = due_events(datetime(2026, 7, 28, 11, 5, tzinfo=TAIPEI))
        self.assertEqual(rows, [])

    def test_saturday_full_and_kline_windows_are_distinct(self):
        morning = due_events(datetime(2026, 8, 1, 9, 35, tzinfo=TAIPEI))
        noon = due_events(datetime(2026, 8, 1, 11, 5, tzinfo=TAIPEI))
        self.assertEqual([event.event_id for _, event in morning], ["full-sat-0930"])
        self.assertIn("kline-backfill-sat-1100", [event.event_id for _, event in noon])

    def test_sunday_mainforce_backfill_has_a_bounded_four_hour_catchup(self):
        due = due_events(datetime(2026, 8, 2, 2, 20, tzinfo=TAIPEI))
        last = due_events(datetime(2026, 8, 2, 6, 20, tzinfo=TAIPEI))
        expired = due_events(datetime(2026, 8, 2, 6, 20, 1, tzinfo=TAIPEI))
        self.assertEqual(
            [event.event_id for _, event in due],
            ["mainforce-backfill-sun-0220"],
        )
        self.assertEqual(
            [event.event_id for _, event in last],
            ["mainforce-backfill-sun-0220"],
        )
        self.assertNotIn(
            "mainforce-backfill-sun-0220",
            [event.event_id for _, event in expired],
        )

    def test_marker_key_is_date_and_event_scoped(self):
        scheduled, event = due_events(datetime(2026, 7, 28, 16, 21, tzinfo=TAIPEI))[0]
        self.assertEqual(marker_key(scheduled.date(), event), "dispatch/2026-07-28/mainforce-1620.json")


if __name__ == "__main__":
    unittest.main()
