import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from scripts.ops.gcp_pipeline import AuthorityError, GenerationConflict, LEASE_KEY
from scripts.ops.gcp_dispatcher import (
    CloudRunJobs,
    CALENDAR_KEY,
    EVENTS,
    GLOBAL_LAUNCH_BLOCKER_KEY,
    MAX_ATTEMPTS,
    OperationObservation,
    SCHEDULE_POLICY,
    SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    SCHEDULE_POLICY_VERSION,
    TAIPEI,
    dispatch_once as _dispatch_once,
    due_events,
    marker_key,
    recent_events,
    terminal_evidence_key,
)

TEST_PIPELINE_IMAGE = "us-west1-docker.pkg.dev/test/twn-stock/pipeline@sha256:" + "a" * 64


def dispatch_once(
    store: object,
    jobs: object,
    *,
    now: datetime,
    clock=None,
):
    """Keep historical schedule tests deterministic while injecting the clock."""

    return _dispatch_once(
        store,
        jobs,
        now=now,
        clock=clock or (lambda: now),
        pipeline_image=TEST_PIPELINE_IMAGE,
    )


class MemoryStore:
    def __init__(self) -> None:
        # A covered official annual calendar is required for market launches.
        # The production holiday cases below replace this minimal fixture.
        self.rows: dict[str, tuple[dict[str, object], int]] = {
            CALENDAR_KEY: ({
                "fetched_at": "2026-07-01T00:00:00Z",
                "rows": [{"Date": "1150101", "Description": "依規定放假1日。"}],
            }, 1),
        }

    def read_json(self, key: str) -> tuple[dict[str, object], int]:
        try:
            payload, generation = self.rows[key]
        except KeyError as exc:
            raise FileNotFoundError(key) from exc
        return deepcopy(payload), generation

    def write_json(
        self,
        key: str,
        payload: dict[str, object],
        *,
        if_generation_match: int,
    ) -> int:
        current_generation = self.rows.get(key, ({}, 0))[1]
        if current_generation != if_generation_match:
            raise AssertionError("unexpected generation mismatch in dispatcher test")
        generation = current_generation + 1
        self.rows[key] = (deepcopy(payload), generation)
        return generation


class FailedJobs:
    def __init__(self) -> None:
        self.runs: list[str] = []

    def run(self, stage: str) -> str:
        self.runs.append(stage)
        return f"operations/{stage}-{len(self.runs)}"

    def status(self, operation_name: str) -> OperationObservation:
        stage = operation_name.split("/", 1)[-1].rsplit("-", 1)[0]
        return OperationObservation(
            "failed",
            f"injected terminal failure for {operation_name}",
            execution=f"twn-stock-{stage}-execution",
            create_time="2026-07-28T08:20:01Z",
            start_time="2026-07-28T08:20:02Z",
            completion_time="2026-07-28T08:20:03Z",
        )


class SequencedJobs(FailedJobs):
    def __init__(self, observations: list[OperationObservation]) -> None:
        super().__init__()
        self.observations = list(observations)

    def status(self, operation_name: str) -> OperationObservation:
        if not self.observations:
            raise AssertionError(f"unexpected status poll: {operation_name}")
        return self.observations.pop(0)


class PostRunWriteFailureStore(MemoryStore):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.failed = False

    def write_json(
        self,
        key: str,
        payload: dict[str, object],
        *,
        if_generation_match: int,
    ) -> int:
        if (
            not self.failed
            and key.startswith("dispatch/2026-07-28/full-1825")
            and payload.get("status") == "dispatched"
        ):
            self.failed = True
            raise self.error
        return super().write_json(
            key,
            payload,
            if_generation_match=if_generation_match,
        )


class BlockerResolveFailureStore(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def write_json(
        self,
        key: str,
        payload: dict[str, object],
        *,
        if_generation_match: int,
    ) -> int:
        if (
            not self.failed
            and key == GLOBAL_LAUNCH_BLOCKER_KEY
            and payload.get("status") == "resolved"
        ):
            self.failed = True
            raise OSError("injected blocker resolution failure")
        return super().write_json(
            key,
            payload,
            if_generation_match=if_generation_match,
        )


class DispatcherScheduleTests(unittest.TestCase):
    def test_official_holidays_do_not_launch_any_core_market_writer(self) -> None:
        for day in (25, 28):
            for hour, minute in ((13, 45), (16, 20), (18, 25), (20, 40), (22, 40)):
                with self.subTest(day=day, time=(hour, minute)):
                    store = MemoryStore()
                    store.rows[CALENDAR_KEY] = ({
                        "fetched_at": "2026-09-24T15:00:00Z",
                        "rows": [
                            {"Date": "1150925", "Description": "依規定放假1日。"},
                            {"Date": "1150928", "Description": "依規定放假1日。"},
                        ],
                    }, 1)
                    jobs = FailedJobs()
                    result = dispatch_once(
                        store, jobs, now=datetime(2026, 9, day, hour, minute, tzinfo=TAIPEI)
                    )
                    self.assertEqual(result["status"], "idle")
                    self.assertEqual(jobs.runs, [])
                    self.assertEqual(set(store.rows), {CALENDAR_KEY})

    def test_missing_stale_future_or_uncovered_calendar_fails_before_launch(self) -> None:
        now = datetime(2026, 9, 29, 13, 45, tzinfo=TAIPEI)
        fixtures = (
            None,
            {"fetched_at": "2025-01-01T00:00:00Z", "rows": [{"Date": "1150101"}]},
            {"fetched_at": "2027-01-01T00:00:00Z", "rows": [{"Date": "1150101"}]},
            {"fetched_at": "2026-09-24T15:00:00Z", "rows": [{"Date": "1140101"}]},
            {"fetched_at": "2026-09-24T15:00:00Z", "rows": [{"Date": "1150230"}]},
            {"fetched_at": "2026-09-24T15:00:00Z", "rows": []},
        )
        for payload in fixtures:
            with self.subTest(payload=payload):
                store = MemoryStore()
                if payload is None:
                    del store.rows[CALENDAR_KEY]
                else:
                    store.rows[CALENDAR_KEY] = (payload, 1)
                jobs = FailedJobs()
                with self.assertRaises(AuthorityError):
                    dispatch_once(store, jobs, now=now)
                self.assertEqual(jobs.runs, [])
                self.assertNotIn(GLOBAL_LAUNCH_BLOCKER_KEY, store.rows)

    def test_existing_holiday_lro_is_reconciled_without_new_launch(self) -> None:
        store = MemoryStore()
        jobs = FailedJobs()
        now = datetime(2026, 9, 25, 13, 45, tzinfo=TAIPEI)
        # Reproduce an old weekday-only launch, then discover the official
        # holiday before the next tick. The old terminal must still be sealed.
        dispatch_once(store, jobs, now=now)
        store.rows[CALENDAR_KEY] = ({
            "fetched_at": "2026-09-24T15:00:00Z",
            "rows": [{"Date": "1150925", "Description": "依規定放假1日。"}],
        }, 1)
        result = dispatch_once(
            store, jobs, now=datetime(2026, 9, 25, 13, 50, tzinfo=TAIPEI)
        )
        self.assertEqual(result["status"], "idle")
        self.assertEqual(jobs.runs, ["market-close"])
        self.assertIn(
            "evidence/dispatch-terminals/2026-09-25/market-close-1345/1.json", store.rows
        )

    def test_holiday_calendar_does_not_disable_saturday_or_maintenance_slots(self) -> None:
        cases = ((26, 9, 30, "full"), (25, 23, 30, "mainforce-backfill"))
        for day, hour, minute, stage in cases:
            with self.subTest(stage=stage):
                store = MemoryStore()
                del store.rows[CALENDAR_KEY]
                jobs = FailedJobs()
                result = dispatch_once(
                    store, jobs, now=datetime(2026, 9, day, hour, minute, tzinfo=TAIPEI)
                )
                self.assertEqual(result["status"], "dispatched")
                self.assertEqual(jobs.runs, [stage])

    def test_durable_launch_intent_prevents_duplicate_after_post_run_write_failure(
        self,
    ) -> None:
        failures = (
            OSError("injected post-RunJob network failure"),
            GenerationConflict("injected post-RunJob CAS failure"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                store = PostRunWriteFailureStore(failure)
                jobs = FailedJobs()
                with self.assertRaises(type(failure)):
                    dispatch_once(
                        store,
                        jobs,
                        now=datetime(2026, 7, 28, 18, 25, tzinfo=TAIPEI),
                    )

                marker, _ = store.read_json("dispatch/2026-07-28/full-1825.json")
                self.assertEqual(marker["status"], "launching")
                self.assertEqual(marker["attempts"], 1)
                self.assertTrue(marker["dispatch_intent"])
                self.assertIsNone(marker["operation"])
                blocker, _ = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
                self.assertEqual(blocker["status"], "launching")

                # The blocker is global and permanent; it must still fail the
                # HTTP path after the six-hour recent-event horizon expires.
                with self.assertRaisesRegex(AuthorityError, "blocks all future"):
                    dispatch_once(
                        store,
                        jobs,
                        now=datetime(2026, 7, 29, 0, 30, tzinfo=TAIPEI),
                    )
                self.assertEqual(jobs.runs, ["full"])

    def test_committed_operation_safely_resolves_stale_global_blocker(self) -> None:
        store = BlockerResolveFailureStore()
        jobs = FailedJobs()
        with self.assertRaisesRegex(OSError, "blocker resolution"):
            dispatch_once(
                store,
                jobs,
                now=datetime(2026, 7, 28, 18, 25, tzinfo=TAIPEI),
            )

        marker, _ = store.read_json("dispatch/2026-07-28/full-1825.json")
        blocker, _ = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
        self.assertEqual(marker["status"], "dispatched")
        self.assertEqual(marker["operation"], "operations/full-1")
        self.assertEqual(blocker["status"], "launching")

        reconciled = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 18, 26, tzinfo=TAIPEI),
        )
        blocker, _ = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
        self.assertEqual(reconciled["status"], "idle")
        self.assertEqual(blocker["status"], "resolved")
        self.assertEqual(blocker["resolution"], "operation_committed")
        self.assertEqual(jobs.runs, ["full"])

    def test_mainforce_terminal_lro_failure_is_not_redispatched(self) -> None:
        store = MemoryStore()
        jobs = FailedJobs()
        first = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 16, 20, tzinfo=TAIPEI),
        )
        second = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 16, 25, tzinfo=TAIPEI),
        )

        self.assertEqual(first["attempt"], 1)
        self.assertEqual(second["status"], "idle")
        self.assertEqual(jobs.runs, ["mainforce"])
        event = next(event for event in EVENTS if event.event_id == "mainforce-1620")
        self.assertEqual(event.lro_max_attempts, 1)
        self.assertTrue(
            all(
                row.lro_max_attempts == MAX_ATTEMPTS
                for row in EVENTS
                if row.event_id != "mainforce-1620"
            )
        )

    def test_terminal_success_and_failure_are_immutable_execution_evidence(self) -> None:
        cases = (
            ("success", None, "twn-stock-mainforce-success", True),
            ("failed", "13: source unavailable", "twn-stock-mainforce-failed", True),
            ("success", None, None, False),
            ("failed", "13: no execution materialized", None, False),
        )
        for status, error, execution, has_lifecycle in cases:
            with self.subTest(status=status, execution=execution):
                store = MemoryStore()
                jobs = SequencedJobs(
                    [
                        OperationObservation(
                            status,
                            error,
                            execution=execution,
                            create_time="2026-07-28T08:20:01Z" if has_lifecycle else None,
                            start_time="2026-07-28T08:20:02Z" if has_lifecycle else None,
                            completion_time="2026-07-28T08:24:03Z" if has_lifecycle else None,
                        )
                    ]
                )
                dispatch_once(
                    store,
                    jobs,
                    now=datetime(2026, 7, 28, 16, 20, tzinfo=TAIPEI),
                )
                dispatch_once(
                    store,
                    jobs,
                    now=datetime(2026, 7, 28, 16, 25, tzinfo=TAIPEI),
                )

                event = next(row for row in EVENTS if row.event_id == "mainforce-1620")
                key = terminal_evidence_key(datetime(2026, 7, 28).date(), event, 1)
                evidence, generation = store.read_json(key)
                self.assertEqual(generation, 1)
                self.assertEqual(
                    set(evidence),
                    {
                        "schema_version",
                        "schedule_policy",
                        "schedule_policy_version",
                        "schedule_policy_effective_official_session",
                        "pipeline_image",
                        "scheduled_at",
                        "event_id",
                        "stage",
                        "attempt",
                        "operation",
                        "execution",
                        "status",
                        "error",
                        "create_time",
                        "start_time",
                        "completion_time",
                        "observed_at",
                    },
                )
                self.assertEqual(evidence["scheduled_at"], "2026-07-28T08:20:00Z")
                self.assertEqual(evidence["event_id"], "mainforce-1620")
                self.assertEqual(evidence["stage"], "mainforce")
                self.assertEqual(evidence["attempt"], 1)
                self.assertEqual(evidence["operation"], "operations/mainforce-1")
                self.assertEqual(evidence["execution"], execution)
                self.assertEqual(evidence["status"], status)
                self.assertEqual(evidence["error"], error)
                self.assertEqual(evidence["observed_at"], "2026-07-28T08:25:00Z")
                self.assertEqual(evidence["schedule_policy"], SCHEDULE_POLICY)
                self.assertEqual(
                    evidence["schedule_policy_version"], SCHEDULE_POLICY_VERSION
                )
                self.assertEqual(
                    evidence["schedule_policy_effective_official_session"],
                    SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
                )
                self.assertEqual(evidence["pipeline_image"], TEST_PIPELINE_IMAGE)

                # Re-reading a terminal marker never mutates the immutable
                # generation-zero evidence object.
                dispatch_once(
                    store,
                    jobs,
                    now=datetime(2026, 7, 28, 16, 30, tzinfo=TAIPEI),
                )
                unchanged, unchanged_generation = store.read_json(key)
                self.assertEqual(unchanged_generation, 1)
                self.assertEqual(unchanged, evidence)

    def test_running_mainforce_at_1825_makes_full_fail_closed(self) -> None:
        store = MemoryStore()
        jobs = SequencedJobs(
            [
                OperationObservation(
                    "running",
                    None,
                    execution="twn-stock-mainforce-running",
                ),
                OperationObservation(
                    "success",
                    None,
                    execution="twn-stock-mainforce-running",
                    create_time="2026-07-28T08:20:01Z",
                    start_time="2026-07-28T08:20:02Z",
                    completion_time="2026-07-28T10:29:30Z",
                ),
            ]
        )
        dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 16, 20, tzinfo=TAIPEI),
        )
        waiting = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 18, 25, tzinfo=TAIPEI),
        )
        missed = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 18, 30, tzinfo=TAIPEI),
        )

        self.assertEqual(waiting["status"], "running")
        self.assertEqual(missed["status"], "idle")
        self.assertEqual(jobs.runs, ["mainforce"])

    def test_terminal_inherits_launch_bound_policy_and_image_across_deployments(self) -> None:
        image_v1 = TEST_PIPELINE_IMAGE
        image_v2 = (
            "us-west1-docker.pkg.dev/test/twn-stock/pipeline@sha256:" + "b" * 64
        )
        store = MemoryStore()
        jobs = SequencedJobs(
            [
                OperationObservation(
                    "success",
                    None,
                    execution="twn-stock-mainforce-contract",
                    create_time="2026-08-12T08:20:01Z",
                    start_time="2026-08-12T08:20:02Z",
                    completion_time="2026-08-12T08:24:03Z",
                )
            ]
        )
        _dispatch_once(
            store,
            jobs,
            now=datetime(2026, 8, 12, 16, 20, tzinfo=TAIPEI),
            clock=lambda: datetime(2026, 8, 12, 16, 20, tzinfo=TAIPEI),
            pipeline_image=image_v1,
        )
        marker, _ = store.read_json("dispatch/2026-08-12/mainforce-1620.json")
        blocker, _ = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
        self.assertEqual(marker["pipeline_image"], image_v1)
        self.assertEqual(blocker["pipeline_image"], image_v1)
        self.assertEqual(marker["schedule_policy_version"], SCHEDULE_POLICY_VERSION)

        _dispatch_once(
            store,
            jobs,
            now=datetime(2026, 8, 12, 16, 25, tzinfo=TAIPEI),
            clock=lambda: datetime(2026, 8, 12, 16, 25, tzinfo=TAIPEI),
            pipeline_image=image_v2,
        )
        event = next(row for row in EVENTS if row.event_id == "mainforce-1620")
        evidence, _ = store.read_json(
            terminal_evidence_key(datetime(2026, 8, 12).date(), event, 1)
        )
        self.assertEqual(evidence["pipeline_image"], image_v1)
        self.assertNotEqual(evidence["pipeline_image"], image_v2)

    def test_pre_v2_inflight_marker_is_terminalized_without_policy_upgrade(self) -> None:
        store = MemoryStore()
        key = "dispatch/2026-08-12/mainforce-1620.json"
        store.write_json(
            key,
            {
                "schema_version": 1,
                "event_id": "mainforce-1620",
                "stage": "mainforce",
                "scheduled_at": "2026-08-12T08:20:00Z",
                "status": "dispatched",
                "attempts": 1,
                "operation": "operations/legacy-mainforce",
            },
            if_generation_match=0,
        )
        jobs = SequencedJobs(
            [
                OperationObservation(
                    "success",
                    None,
                    execution="legacy-mainforce",
                    create_time="2026-08-12T08:20:01Z",
                    start_time="2026-08-12T08:20:02Z",
                    completion_time="2026-08-12T08:24:03Z",
                )
            ]
        )
        dispatch_once(
            store,
            jobs,
            now=datetime(2026, 8, 12, 16, 25, tzinfo=TAIPEI),
        )
        event = next(row for row in EVENTS if row.event_id == "mainforce-1620")
        evidence, _ = store.read_json(
            terminal_evidence_key(datetime(2026, 8, 12).date(), event, 1)
        )
        self.assertIsNone(evidence["schedule_policy"])
        self.assertIsNone(evidence["schedule_policy_version"])
        self.assertIsNone(evidence["pipeline_image"])

    def test_dispatch_rejects_a_mutable_or_missing_pipeline_image(self) -> None:
        for image in ("", "example/pipeline:latest", "example@sha256:bad"):
            with self.subTest(image=image), self.assertRaisesRegex(
                AuthorityError, "immutable pipeline image"
            ):
                _dispatch_once(
                    MemoryStore(),
                    FailedJobs(),
                    now=datetime(2026, 8, 12, 16, 20, tzinfo=TAIPEI),
                    clock=lambda: datetime(2026, 8, 12, 16, 20, tzinfo=TAIPEI),
                    pipeline_image=image,
                )

    def test_launch_window_is_rechecked_immediately_before_run_job(self) -> None:
        store = MemoryStore()
        jobs = FailedJobs()
        result = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 18, 25, 50, tzinfo=TAIPEI),
            clock=lambda: datetime(2026, 7, 28, 18, 26, tzinfo=TAIPEI),
        )

        self.assertEqual(result["status"], "idle")
        self.assertIn("launch window expired", result["reason"])
        self.assertEqual(jobs.runs, [])
        marker, _ = store.read_json("dispatch/2026-07-28/full-1825.json")
        blocker, _ = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
        self.assertEqual(marker["status"], "launch_expired")
        self.assertEqual(blocker["status"], "resolved")

    def test_cloud_run_status_extracts_execution_from_response_and_metadata(self) -> None:
        class FakeExecution:
            def __init__(self) -> None:
                self.name = ""
                self.create_time = None
                self.start_time = None
                self.completion_time = None

            @staticmethod
            def pb(value: "FakeExecution") -> "FakeExecution":
                return value

            @staticmethod
            def wrap(value: "FakeExecution") -> "FakeExecution":
                return value

        class PackedExecution:
            def __init__(self, source: SimpleNamespace) -> None:
                self.source = source

            def Unpack(self, target: FakeExecution) -> bool:
                for field in ("name", "create_time", "start_time", "completion_time"):
                    setattr(target, field, getattr(self.source, field))
                return True

        execution = SimpleNamespace(
            name=(
                "projects/test/locations/us-west1/jobs/twn-stock-full/"
                "executions/twn-stock-full-abc12"
            ),
            create_time=datetime(2026, 7, 28, 10, 25, 1, tzinfo=timezone.utc),
            start_time=datetime(2026, 7, 28, 10, 25, 2, tzinfo=timezone.utc),
            completion_time=datetime(2026, 7, 28, 10, 30, 3, tzinfo=timezone.utc),
        )
        for response, metadata, error_code, expected_status in (
            (execution, None, 0, "success"),
            (None, PackedExecution(execution), 0, "success"),
            (None, PackedExecution(execution), 13, "failed"),
        ):
            with self.subTest(
                source="response" if response else "metadata",
                status=expected_status,
            ):
                operation = SimpleNamespace(
                    done=True,
                    response=response,
                    metadata=metadata,
                    error=SimpleNamespace(code=error_code, message="injected"),
                    HasField=lambda name, code=error_code: name == "error" and bool(code),
                )
                jobs = object.__new__(CloudRunJobs)
                jobs._run_v2 = SimpleNamespace(Execution=FakeExecution)
                jobs._operations = SimpleNamespace(
                    get_operation=lambda *, name: operation
                )
                observed = jobs.status("operations/full")
                self.assertEqual(observed.status, expected_status)
                self.assertEqual(
                    observed.error,
                    "13: injected" if expected_status == "failed" else None,
                )
                self.assertEqual(observed.execution, "twn-stock-full-abc12")
                self.assertEqual(observed.create_time, "2026-07-28T10:25:01Z")
                self.assertEqual(observed.start_time, "2026-07-28T10:25:02Z")
                self.assertEqual(observed.completion_time, "2026-07-28T10:30:03Z")

    def test_non_mainforce_terminal_lro_failure_keeps_bounded_retry(self) -> None:
        store = MemoryStore()
        jobs = FailedJobs()
        dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 13, 45, tzinfo=TAIPEI),
        )
        retried = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 13, 55, tzinfo=TAIPEI),
        )

        self.assertEqual(retried["attempt"], 2)
        self.assertEqual(jobs.runs, ["market-close", "market-close"])

    def test_terminal_failure_after_launch_cutoff_is_reconciled_without_retry(
        self,
    ) -> None:
        store = MemoryStore()
        jobs = FailedJobs()
        dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 18, 25, 30, tzinfo=TAIPEI),
        )
        reconciled = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 20, 20, tzinfo=TAIPEI),
        )
        later_tick = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 7, 28, 20, 25, tzinfo=TAIPEI),
        )

        self.assertEqual(reconciled["status"], "idle")
        self.assertEqual(later_tick["status"], "idle")
        self.assertEqual(jobs.runs, ["full"])
        marker, _ = store.read_json("dispatch/2026-07-28/full-1825.json")
        self.assertEqual(marker["status"], "failed")
        self.assertEqual(marker["attempts"], 1)

    def test_mainforce_job_timeout_covers_the_new_deadline_without_task_retry(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        mainforce = terraform.split("mainforce = {", 1)[1].split("}", 1)[0]
        writer = terraform.split(
            'resource "google_cloud_run_v2_job" "writer"', 1
        )[1].split('resource "google_cloud_run_v2_job" "bootstrap"', 1)[0]
        self.assertRegex(mainforce, r'timeout\s*=\s*"7200s"')
        self.assertRegex(writer, r'max_retries\s*=\s*0')

    def test_terraform_injects_project_id_into_dispatcher(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        service = terraform.split(
            'resource "google_cloud_run_v2_service" "dispatcher"', 1
        )[1].split('resource "google_cloud_run_v2_service_iam_member"', 1)[0]
        self.assertRegex(
            service,
            r'name\s*=\s*"GOOGLE_CLOUD_PROJECT"\s+value\s*=\s*var\.project_id',
        )
        self.assertRegex(
            service,
            r'name\s*=\s*"TWN_STOCK_PIPELINE_IMAGE"\s+value\s*=\s*var\.pipeline_image',
        )

    def test_terraform_injects_immutable_image_identity_into_every_job(self) -> None:
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        self.assertEqual(terraform.count('name  = "TWN_STOCK_PIPELINE_IMAGE"'), 6)
        variables = Path("ops/gcp/terraform/variables.tf").read_text(encoding="utf-8")
        image_variable = variables.split('variable "pipeline_image"', 1)[1].split(
            'variable "runtime_enabled"', 1
        )[0]
        self.assertIn("@sha256:[0-9a-f]{64}$", image_variable)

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
        rows = due_events(datetime(2026, 7, 28, 13, 56, tzinfo=TAIPEI))
        self.assertEqual(rows, [])

    def test_official_friday_runs_every_required_daily_slot(self):
        cases = (
            ((13, 45), {"market-close-1345"}),
            ((16, 20), {"mainforce-1620"}),
            ((18, 25), {"full-1825"}),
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
            ((1, 30), {"backup-0130", "mainforce-backfill-2330"}),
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
        self.assertNotIn("full-1825", {event.event_id for _, event in due_events(now)})
        self.assertIn("full-1825", {event.event_id for _, event in recent_events(now)})

    def test_full_has_exactly_one_launch_minute_at_1825(self) -> None:
        early = due_events(datetime(2026, 7, 28, 18, 20, tzinfo=TAIPEI))
        boundary = due_events(datetime(2026, 7, 28, 18, 25, 37, tzinfo=TAIPEI))
        expired = due_events(datetime(2026, 7, 28, 18, 26, tzinfo=TAIPEI))
        next_tick = due_events(datetime(2026, 7, 28, 18, 30, tzinfo=TAIPEI))
        self.assertNotIn("full-1825", {event.event_id for _, event in early})
        self.assertIn("full-1825", {event.event_id for _, event in boundary})
        self.assertNotIn("full-1825", {event.event_id for _, event in expired})
        self.assertNotIn("full-1825", {event.event_id for _, event in next_tick})

        jitter_jobs = FailedJobs()
        dispatched = dispatch_once(
            MemoryStore(),
            jitter_jobs,
            now=datetime(2026, 7, 28, 18, 25, 37, tzinfo=TAIPEI),
        )
        late_jobs = FailedJobs()
        idle = dispatch_once(
            MemoryStore(),
            late_jobs,
            now=datetime(2026, 7, 28, 18, 30, tzinfo=TAIPEI),
        )
        self.assertEqual(dispatched["status"], "dispatched")
        self.assertEqual(jitter_jobs.runs, ["full"])
        self.assertEqual(idle["status"], "idle")
        self.assertEqual(late_jobs.runs, [])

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
        expired = due_events(datetime(2026, 8, 2, 6, 21, tzinfo=TAIPEI))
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

    def test_weekday_mainforce_backfill_catchup_crosses_midnight(self) -> None:
        cases = (
            ((0, 5), True),
            ((1, 30), True),
            ((1, 31), False),
        )
        for (hour, minute), expected in cases:
            with self.subTest(hour=hour, minute=minute):
                rows = due_events(
                    datetime(2026, 8, 13, hour, minute, tzinfo=TAIPEI)
                )
                matches = [
                    (scheduled, event)
                    for scheduled, event in rows
                    if event.event_id == "mainforce-backfill-2330"
                ]
                self.assertEqual(bool(matches), expected)
                if expected:
                    self.assertEqual(matches[0][0].date().isoformat(), "2026-08-12")
                    self.assertEqual(
                        marker_key(matches[0][0].date(), matches[0][1]),
                        "dispatch/2026-08-12/mainforce-backfill-2330.json",
                    )

    def test_midnight_backfill_catchup_preserves_weekday_ownership(self) -> None:
        saturday = due_events(datetime(2026, 8, 15, 0, 5, tzinfo=TAIPEI))
        sunday = due_events(datetime(2026, 8, 16, 0, 5, tzinfo=TAIPEI))
        monday = due_events(datetime(2026, 8, 17, 0, 5, tzinfo=TAIPEI))

        saturday_matches = [
            (scheduled, event.event_id)
            for scheduled, event in saturday
            if event.event_id == "mainforce-backfill-2330"
        ]
        self.assertEqual(
            saturday_matches,
            [
                (
                    datetime(2026, 8, 14, 23, 30, tzinfo=TAIPEI),
                    "mainforce-backfill-2330",
                )
            ],
        )
        self.assertNotIn(
            "mainforce-backfill-2330", {event.event_id for _, event in sunday}
        )
        self.assertNotIn(
            "mainforce-backfill-2330", {event.event_id for _, event in monday}
        )

    def test_busy_2359_does_not_erase_post_midnight_backfill_launch(self) -> None:
        for hour, minute in ((0, 5), (1, 30)):
            with self.subTest(hour=hour, minute=minute):
                store = MemoryStore()
                store.write_json(
                    LEASE_KEY,
                    {"expires_at": "2026-08-12T16:00:00Z"},
                    if_generation_match=0,
                )
                jobs = FailedJobs()

                busy = dispatch_once(
                    store,
                    jobs,
                    now=datetime(2026, 8, 12, 23, 59, tzinfo=TAIPEI),
                )
                with self.assertRaises(FileNotFoundError):
                    store.read_json(
                        "dispatch/2026-08-12/mainforce-backfill-2330.json"
                    )

                launched = dispatch_once(
                    store,
                    jobs,
                    now=datetime(2026, 8, 13, hour, minute, tzinfo=TAIPEI),
                )
                self.assertEqual(busy["status"], "busy")
                self.assertEqual(launched["status"], "dispatched")
                self.assertEqual(launched["event"], "mainforce-backfill-2330")
                self.assertEqual(jobs.runs, ["mainforce-backfill"])
                marker, _ = store.read_json(
                    "dispatch/2026-08-12/mainforce-backfill-2330.json"
                )
                self.assertEqual(marker["scheduled_at"], "2026-08-12T15:30:00Z")

    def test_previous_day_terminal_reconciles_without_current_date_duplicate(self) -> None:
        store = MemoryStore()
        jobs = SequencedJobs(
            [
                OperationObservation(
                    "success",
                    None,
                    execution="twn-stock-mainforce-backfill-midnight",
                    create_time="2026-08-12T15:42:01Z",
                    start_time="2026-08-12T15:42:02Z",
                    completion_time="2026-08-12T16:04:30Z",
                )
            ]
        )
        dispatch_once(
            store,
            jobs,
            now=datetime(2026, 8, 12, 23, 42, tzinfo=TAIPEI),
        )
        reconciled = dispatch_once(
            store,
            jobs,
            now=datetime(2026, 8, 13, 0, 5, tzinfo=TAIPEI),
        )

        self.assertEqual(reconciled["status"], "idle")
        self.assertEqual(jobs.runs, ["mainforce-backfill"])
        marker, _ = store.read_json(
            "dispatch/2026-08-12/mainforce-backfill-2330.json"
        )
        self.assertEqual(marker["status"], "success")
        with self.assertRaises(FileNotFoundError):
            store.read_json("dispatch/2026-08-13/mainforce-backfill-2330.json")

    def test_previous_day_terminal_reconciliation_outlives_launch_window(self) -> None:
        at_launch_close = recent_events(
            datetime(2026, 8, 13, 1, 31, tzinfo=TAIPEI)
        )
        at_reconcile_close = recent_events(
            datetime(2026, 8, 13, 5, 30, tzinfo=TAIPEI)
        )
        after_reconcile_close = recent_events(
            datetime(2026, 8, 13, 5, 31, tzinfo=TAIPEI)
        )

        def previous_backfills(rows):
            return [
                scheduled
                for scheduled, event in rows
                if event.event_id == "mainforce-backfill-2330"
            ]

        expected = [datetime(2026, 8, 12, 23, 30, tzinfo=TAIPEI)]
        self.assertEqual(previous_backfills(at_launch_close), expected)
        self.assertEqual(previous_backfills(at_reconcile_close), expected)
        self.assertEqual(previous_backfills(after_reconcile_close), [])

    def test_marker_key_is_date_and_event_scoped(self):
        scheduled, event = due_events(
            datetime(2026, 7, 28, 16, 20, 37, tzinfo=TAIPEI)
        )[0]
        self.assertEqual(marker_key(scheduled.date(), event), "dispatch/2026-07-28/mainforce-1620.json")

    def test_mainforce_has_no_catchup_launch_after_1620_minute(self):
        within = due_events(datetime(2026, 7, 28, 16, 20, 59, tzinfo=TAIPEI))
        expired = due_events(datetime(2026, 7, 28, 16, 21, tzinfo=TAIPEI))
        self.assertIn("mainforce-1620", {event.event_id for _, event in within})
        self.assertNotIn("mainforce-1620", {event.event_id for _, event in expired})


if __name__ == "__main__":
    unittest.main()
