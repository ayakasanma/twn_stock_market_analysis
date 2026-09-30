#!/usr/bin/env python3
"""Authenticated Cloud Run scheduler dispatcher for the GCP fallback.

One Cloud Scheduler job calls this service every five minutes.  The service
maps Taipei wall-clock time to fixed pipeline jobs, persists generation-matched
dispatch markers, and polls the Cloud Run long-running operation.  Most failed
invocations may retry at most three times; mainforce is one persistent 16:20
execution whose bounded source retries stay inside the job, so the dispatcher
never creates a second mainforce LRO.  Actual market writers still serialize
through the authority lease in :mod:`scripts.ops.gcp_pipeline`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.services.scheduled_refresh import market_session_from_calendar_rows

try:
    from fastapi import FastAPI, HTTPException
except ImportError:  # schedule-contract unit tests do not need the HTTP runtime
    FastAPI = None  # type: ignore[assignment,misc]
    HTTPException = RuntimeError  # type: ignore[assignment,misc]

from scripts.ops.gcp_pipeline import (
    GCSObjectStore,
    GenerationConflict,
    LEASE_KEY,
    PIPELINE_IMAGE_RE,
    WRITER_SCHEDULE_POLICY,
    WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    WRITER_SCHEDULE_POLICY_VERSION,
    AuthorityError,
    parse_utc,
    utc_now,
)


try:
    TAIPEI = ZoneInfo("Asia/Taipei")
except ZoneInfoNotFoundError:  # Windows dependency-light test fallback; Taiwan has no DST
    TAIPEI = timezone(timedelta(hours=8), name="Asia/Taipei")
MAX_ATTEMPTS = 3
RECONCILE_HOURS = 6
INDETERMINATE_LAUNCH_STATES = frozenset({"launching", "dispatch_indeterminate"})
GLOBAL_LAUNCH_BLOCKER_KEY = "dispatch/global-launch-blocker.json"
TERMINAL_EVIDENCE_PREFIX = "evidence/dispatch-terminals"
SCHEDULE_POLICY = WRITER_SCHEDULE_POLICY
SCHEDULE_POLICY_VERSION = WRITER_SCHEDULE_POLICY_VERSION
# Terminal evidence predating this official session remains readable for
# audit/history, but the acceptance gate must never credit it toward a new
# clean suffix.  This makes the stricter LRO/journal contract forward-only.
SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION = (
    WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
)
PIPELINE_IMAGE_ENV = "TWN_STOCK_PIPELINE_IMAGE"
CALENDAR_KEY = "evidence/calendar/twse-holiday-calendar.json"
CORE_MARKET_EVENT_IDS = frozenset(
    {"market-close-1345", "mainforce-1620", "full-1825", "etf-2040", "etf-2240"}
)


def official_market_session(
    reference: date, rows: Any,
) -> dict[str, Any]:
    """Resolve only within a validated, covered official calendar year."""

    if not isinstance(rows, list) or not rows:
        raise AuthorityError("official TWSE calendar rows are unavailable")
    years: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise AuthorityError("official TWSE calendar has a malformed row")
        raw = row.get("Date")
        if not isinstance(raw, str) or len(raw) != 7 or not raw.isdigit():
            raise AuthorityError("official TWSE calendar has a malformed date")
        try:
            parsed = date(int(raw[:3]) + 1911, int(raw[3:5]), int(raw[5:]))
        except ValueError as exc:
            raise AuthorityError("official TWSE calendar has an invalid date") from exc
        years.add(parsed.year)
    if reference.year not in years:
        raise AuthorityError(
            f"official TWSE calendar does not cover scheduled year {reference.year}"
        )
    return market_session_from_calendar_rows(reference, rows)


def _launch_market_session(
    store: GCSObjectStore, scheduled: datetime, *, now: datetime,
) -> dict[str, Any]:
    """Read the acceptance-maintained calendar; never infer a missing year."""

    try:
        payload, _ = store.read_json(CALENDAR_KEY)
    except FileNotFoundError as exc:
        raise AuthorityError("official TWSE calendar cache is unavailable") from exc
    if not isinstance(payload, dict):
        raise AuthorityError("official TWSE calendar cache is malformed")
    fetched = parse_utc(payload.get("fetched_at"), label="official calendar fetched_at")
    age = now.astimezone(timezone.utc) - fetched
    if age < timedelta(0) or age > timedelta(days=370):
        raise AuthorityError("official TWSE calendar cache is future-dated or stale")
    return official_market_session(scheduled.astimezone(TAIPEI).date(), payload.get("rows"))


@dataclass(frozen=True)
class ScheduleEvent:
    event_id: str
    stage: str
    weekdays: frozenset[int]
    at: time
    catchup_minutes: int
    lro_max_attempts: int = MAX_ATTEMPTS


@dataclass(frozen=True)
class OperationObservation:
    status: str
    error: str | None
    execution: str | None = None
    create_time: str | None = None
    start_time: str | None = None
    completion_time: str | None = None


EVENTS = (
    ScheduleEvent("backup-0130", "backup", frozenset({1, 2, 3, 4, 5}), time(1, 30), 180),
    ScheduleEvent("acceptance-0215", "acceptance", frozenset({1, 2, 3, 4, 5}), time(2, 15), 15),
    # One persistent writer owns the bounded source retries. Separate early
    # jobs would journal a predictable pre-publication failure and make the
    # strict five-session gate impossible to satisfy even after later success.
    ScheduleEvent("market-close-1345", "market-close", frozenset(range(5)), time(13, 45), 10),
    ScheduleEvent(
        "mainforce-1620",
        "mainforce",
        frozenset(range(5)),
        time(16, 20),
        0,
        lro_max_attempts=1,
    ),
    # Mainforce's absolute supervisor stops at 18:18 and its stale lease expires
    # at 18:19.  Full therefore has one launch minute at 18:25 and no catch-up
    # retry; a still-running predecessor makes the session fail closed.
    ScheduleEvent("full-1825", "full", frozenset(range(5)), time(18, 25), 0),
    ScheduleEvent("etf-2040", "etf", frozenset(range(5)), time(20, 40), 115),
    ScheduleEvent("etf-2240", "etf", frozenset(range(5)), time(22, 40), 60),
    ScheduleEvent("acceptance-2310", "acceptance", frozenset(range(5)), time(23, 10), 15),
    ScheduleEvent("kline-backfill-0230", "kline-backfill", frozenset({1, 2, 3, 4, 5}), time(2, 30), 240),
    ScheduleEvent("kline-backfill-sat-1100", "kline-backfill", frozenset({5}), time(11, 0), 240),
    ScheduleEvent("mainforce-backfill-2330", "mainforce-backfill", frozenset(range(5)), time(23, 30), 120),
    ScheduleEvent("mainforce-backfill-sun-0220", "mainforce-backfill", frozenset({6}), time(2, 20), 240),
    ScheduleEvent("full-sat-0930", "full", frozenset({5}), time(9, 30), 180),
)


def due_events(now: datetime) -> list[tuple[datetime, ScheduleEvent]]:
    if now.tzinfo is None:
        raise ValueError("dispatcher time must be timezone-aware")
    local = now.astimezone(TAIPEI)
    rows: list[tuple[datetime, ScheduleEvent]] = []
    # A bounded catch-up window may cross Taipei midnight (the weekday 23:30
    # mainforce backfill currently remains launchable through 01:30).  Examine
    # yesterday as well as today so a writer lease held at 23:59 cannot erase
    # the remainder of that window.  Keep the original scheduled date on the
    # row: marker identity and acceptance target mapping must not drift to the
    # post-midnight calendar date.
    for day in (local.date() - timedelta(days=1), local.date()):
        weekday = day.weekday()
        for event in EVENTS:
            if weekday not in event.weekdays:
                continue
            scheduled = datetime.combine(day, event.at, tzinfo=TAIPEI)
            if _within_launch_window(scheduled, event, local):
                rows.append((scheduled, event))
    return sorted(rows, key=lambda item: item[0])


def _within_launch_window(
    scheduled: datetime,
    event: ScheduleEvent,
    now: datetime,
) -> bool:
    """Return whether a new RunJob request may still be issued.

    ``catchup_minutes`` names the final scheduler minute, not only its exact
    ``:00`` instant.  Accept sub-minute Cloud Scheduler jitter in that final
    minute, but close the launch window before the next minute begins.  LROs
    may still be reconciled for six hours after this window closes.
    """

    if scheduled.tzinfo is None or now.tzinfo is None:
        raise ValueError("dispatcher launch-window times must be timezone-aware")
    local_now = now.astimezone(scheduled.tzinfo)
    cutoff_exclusive = scheduled + timedelta(
        minutes=event.catchup_minutes + 1
    )
    return scheduled <= local_now < cutoff_exclusive


def recent_events(now: datetime) -> list[tuple[datetime, ScheduleEvent]]:
    """Return bounded prior events whose Cloud Run LRO still needs polling.

    A full export can finish after its original catch-up window.  Limiting LRO
    reconciliation to currently-due events would strand that marker forever
    and hide a failed run.  Six hours covers the hard writer lease and job
    timeouts without making old schedule rows eligible indefinitely.
    """

    if now.tzinfo is None:
        raise ValueError("dispatcher time must be timezone-aware")
    local = now.astimezone(TAIPEI)
    rows: list[tuple[datetime, ScheduleEvent]] = []
    for offset in (0, 1):
        day = local.date() - timedelta(days=offset)
        weekday = day.weekday()
        for event in EVENTS:
            if weekday not in event.weekdays:
                continue
            scheduled = datetime.combine(day, event.at, tzinfo=TAIPEI)
            if scheduled <= local <= scheduled + timedelta(hours=RECONCILE_HOURS):
                rows.append((scheduled, event))
    return sorted(rows, key=lambda item: item[0])


def marker_key(day: date, event: ScheduleEvent) -> str:
    return f"dispatch/{day.isoformat()}/{event.event_id}.json"


def terminal_evidence_key(day: date, event: ScheduleEvent, attempt: int) -> str:
    if attempt <= 0:
        raise AuthorityError("dispatch terminal evidence attempt must be positive")
    return (
        f"{TERMINAL_EVIDENCE_PREFIX}/{day.isoformat()}/"
        f"{event.event_id}/{attempt}.json"
    )


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise AuthorityError("dispatcher clock must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clock_now(clock: Callable[[], datetime] | None) -> datetime:
    value = (clock or (lambda: datetime.now(TAIPEI)))()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise AuthorityError("dispatcher clock must return a timezone-aware datetime")
    return value


def _validated_pipeline_image(value: object) -> str:
    image = str(value or "").strip()
    if not PIPELINE_IMAGE_RE.fullmatch(image):
        raise AuthorityError(
            "dispatcher requires an immutable pipeline image @sha256 digest"
        )
    return image


def _current_launch_contract(pipeline_image: str) -> dict[str, Any]:
    return {
        "schedule_policy": SCHEDULE_POLICY,
        "schedule_policy_version": SCHEDULE_POLICY_VERSION,
        "schedule_policy_effective_official_session": (
            SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
        ),
        "pipeline_image": _validated_pipeline_image(pipeline_image),
    }


def _launch_contract_from_marker(marker: dict[str, Any]) -> dict[str, Any]:
    """Return only the contract committed before RunJob.

    Missing fields are retained as ``None`` so a pre-v2 in-flight operation can
    still terminalize once without being silently upgraded into the current
    acceptance policy.
    """

    return {
        "schedule_policy": marker.get("schedule_policy"),
        "schedule_policy_version": marker.get("schedule_policy_version"),
        "schedule_policy_effective_official_session": marker.get(
            "schedule_policy_effective_official_session"
        ),
        "pipeline_image": marker.get("pipeline_image"),
    }


def _timestamp_iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc_iso(value)
    to_datetime = getattr(value, "ToDatetime", None)
    if callable(to_datetime):
        try:
            parsed = to_datetime(tzinfo=timezone.utc)
        except TypeError:
            parsed = to_datetime()
        if not isinstance(parsed, datetime):
            raise AuthorityError("Cloud Run execution timestamp is malformed")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return _utc_iso(parsed)
    raise AuthorityError("Cloud Run execution timestamp is malformed")


class CloudRunJobs:
    def __init__(self, project: str, location: str, prefix: str) -> None:
        try:
            from google.cloud import run_v2
        except ImportError as exc:  # pragma: no cover - production image gate
            raise AuthorityError("google-cloud-run is required by the dispatcher") from exc
        self._run_v2 = run_v2
        self._client = run_v2.JobsClient()
        self._operations = self._client.transport.operations_client
        self._project = project
        self._location = location
        self._prefix = prefix

    def run(self, stage: str) -> str:
        name = f"projects/{self._project}/locations/{self._location}/jobs/{self._prefix}-{stage}"
        operation = self._client.run_job(request=self._run_v2.RunJobRequest(name=name))
        return str(operation.operation.name)

    def _unpack_execution(self, payload: object) -> object | None:
        if payload is None:
            return None
        if str(getattr(payload, "name", "") or ""):
            return payload
        unpack = getattr(payload, "Unpack", None)
        if not callable(unpack):
            return None
        try:
            wrapped = self._run_v2.Execution()
            protobuf = self._run_v2.Execution.pb(wrapped)
            if not unpack(protobuf):
                return None
            return self._run_v2.Execution.wrap(protobuf)
        except (AttributeError, TypeError, ValueError):
            return None

    def _execution_observation(self, operation: object) -> dict[str, str | None]:
        values: dict[str, str | None] = {
            "execution": None,
            "create_time": None,
            "start_time": None,
            "completion_time": None,
        }
        # A completed RunJob normally packs Execution in response.  Failed
        # operations can expose it only through metadata, so merge both and
        # retain the first non-empty value for every field.
        for payload in (
            getattr(operation, "response", None),
            getattr(operation, "metadata", None),
        ):
            execution = self._unpack_execution(payload)
            if execution is None:
                continue
            name = str(getattr(execution, "name", "") or "").strip()
            if name and values["execution"] is None:
                values["execution"] = name.rsplit("/", 1)[-1]
            for field in ("create_time", "start_time", "completion_time"):
                if values[field] is None:
                    values[field] = _timestamp_iso(getattr(execution, field, None))
        return values

    def status(self, operation_name: str) -> OperationObservation:
        operation = self._operations.get_operation(name=operation_name)
        details = self._execution_observation(operation)
        if not operation.done:
            return OperationObservation("running", None, **details)
        if operation.HasField("error") and operation.error.code:
            return OperationObservation(
                "failed",
                f"{operation.error.code}: {operation.error.message}"[:1000],
                **details,
            )
        return OperationObservation("success", None, **details)


def _active_lease(store: GCSObjectStore, now: datetime) -> bool:
    try:
        payload, _ = store.read_json(LEASE_KEY)
    except FileNotFoundError:
        return False
    return parse_utc(payload.get("expires_at"), label="writer lease expires_at") >= now.astimezone(timezone.utc)


def _check_global_launch_blocker(
    store: GCSObjectStore,
) -> tuple[dict[str, Any] | None, int]:
    try:
        blocker, generation = store.read_json(GLOBAL_LAUNCH_BLOCKER_KEY)
    except FileNotFoundError:
        return None, 0
    if blocker.get("schema_version") != 1:
        raise AuthorityError("global dispatch launch blocker schema is invalid")
    state = str(blocker.get("status") or "")
    if state == "resolved":
        return blocker, generation
    if state != "launching":
        raise AuthorityError("global dispatch launch blocker state is invalid")

    referenced_key = str(blocker.get("marker_key") or "")
    intent = str(blocker.get("dispatch_intent") or "")
    if not referenced_key.startswith("dispatch/") or not intent:
        raise AuthorityError("global dispatch launch blocker binding is malformed")
    try:
        marker, _ = store.read_json(referenced_key)
    except FileNotFoundError as exc:
        raise AuthorityError(
            "indeterminate Cloud Run launch blocks all future dispatches: "
            f"marker missing for {intent}"
        ) from exc
    marker_state = str(marker.get("status") or "")
    marker_intent = str(marker.get("dispatch_intent") or "")
    operation_name = str(marker.get("operation") or "").strip()
    if marker_intent != intent:
        raise AuthorityError(
            "indeterminate Cloud Run launch blocks all future dispatches: "
            f"intent mismatch for {intent}"
        )
    if _launch_contract_from_marker(marker) != _launch_contract_from_marker(blocker):
        raise AuthorityError(
            "indeterminate Cloud Run launch blocks all future dispatches: "
            f"launch contract mismatch for {intent}"
        )
    if marker_state == "launch_expired" and not operation_name:
        # This state is written only after the post-intent clock recheck and
        # before jobs.run.  It therefore proves that no request was issued.
        blocker.update(status="resolved", resolved_at=utc_now(), resolution="launch_expired")
        generation = store.write_json(
            GLOBAL_LAUNCH_BLOCKER_KEY,
            blocker,
            if_generation_match=generation,
        )
        return blocker, generation
    if marker_state in {"dispatched", "success", "failed"} and operation_name:
        # The operation-name commit is the recovery point after RunJob.  A
        # prior failure to clear the blocker can be repaired without issuing a
        # second request because the LRO is now generation-bound in the marker.
        blocker.update(
            status="resolved",
            operation=operation_name,
            resolved_at=utc_now(),
            resolution="operation_committed",
        )
        generation = store.write_json(
            GLOBAL_LAUNCH_BLOCKER_KEY,
            blocker,
            if_generation_match=generation,
        )
        return blocker, generation
    raise AuthorityError(
        "indeterminate Cloud Run launch blocks all future dispatches: "
        f"{intent} has no committed operation"
    )


def _write_terminal_evidence(
    store: GCSObjectStore,
    *,
    scheduled: datetime,
    event: ScheduleEvent,
    attempt: int,
    operation_name: str,
    launch_marker: dict[str, Any],
    observation: OperationObservation,
    observed_at: datetime,
) -> tuple[str, int, dict[str, Any]]:
    if observation.status not in {"success", "failed"}:
        raise AuthorityError("only terminal Cloud Run operations may emit evidence")
    execution = str(observation.execution or "").strip().rsplit("/", 1)[-1] or None
    key = terminal_evidence_key(scheduled.date(), event, attempt)
    payload: dict[str, Any] = {
        "schema_version": 1,
        **_launch_contract_from_marker(launch_marker),
        "scheduled_at": _utc_iso(scheduled),
        "event_id": event.event_id,
        "stage": event.stage,
        "attempt": attempt,
        "operation": operation_name,
        "execution": execution,
        "status": observation.status,
        "error": observation.error,
        "create_time": observation.create_time,
        "start_time": observation.start_time,
        "completion_time": observation.completion_time,
        "observed_at": _utc_iso(observed_at),
    }
    try:
        generation = store.write_json(key, payload, if_generation_match=0)
    except GenerationConflict:
        existing, generation = store.read_json(key)
        expected = dict(payload)
        expected["observed_at"] = existing.get("observed_at")
        if existing != expected:
            raise AuthorityError(
                f"immutable dispatch terminal evidence conflicts with LRO: {key}"
            )
        payload = existing
    return key, generation, payload


def dispatch_once(
    store: GCSObjectStore,
    jobs: CloudRunJobs,
    *,
    now: datetime,
    clock: Callable[[], datetime] | None = None,
    pipeline_image: str | None = None,
) -> dict[str, Any]:
    launch_contract = _current_launch_contract(
        pipeline_image if pipeline_image is not None else os.getenv(PIPELINE_IMAGE_ENV)
    )
    _, blocker_generation = _check_global_launch_blocker(store)
    due = due_events(now)
    recent = recent_events(now)

    # First reconcile previously dispatched operations.  A failed LRO is moved
    # to retry_due without creating a second writer while it is still running.
    retryable: list[tuple[datetime, ScheduleEvent]] = []
    for scheduled, event in recent:
        key = marker_key(scheduled.date(), event)
        try:
            marker, generation = store.read_json(key)
        except FileNotFoundError:
            continue
        operation_name = str(marker.get("operation") or "")
        state = str(marker.get("status") or "")
        if state == "success":
            continue
        if state in INDETERMINATE_LAUNCH_STATES:
            raise AuthorityError(
                "indeterminate Cloud Run launch blocks all future dispatches: "
                f"{marker.get('dispatch_intent') or event.event_id}"
            )
        if operation_name and state == "dispatched":
            observation = jobs.status(operation_name)
            if observation.status == "running":
                return {"status": "running", "event": event.event_id, "operation": operation_name}
            attempt = int(marker.get("attempts") or 0)
            evidence_key, evidence_generation, evidence = _write_terminal_evidence(
                store,
                scheduled=scheduled,
                event=event,
                attempt=attempt,
                operation_name=operation_name,
                launch_marker=marker,
                observation=observation,
                # Polling can cross the operation's completion boundary, so
                # sample a fresh clock after jobs.status rather than reusing
                # the request's scheduling timestamp.
                observed_at=_clock_now(clock),
            )
            marker.update(
                status=observation.status,
                finished_at=evidence["observed_at"],
                error=observation.error,
                execution=evidence["execution"],
                terminal_evidence={
                    "key": evidence_key,
                    "generation": evidence_generation,
                },
            )
            store.write_json(key, marker, if_generation_match=generation)
            if observation.status == "success":
                continue
            marker, generation = store.read_json(key)
        attempts = int(marker.get("attempts") or 0)
        if attempts >= event.lro_max_attempts:
            continue
        retry_after = marker.get("retry_after")
        if retry_after and parse_utc(retry_after, label="dispatch retry_after") > now.astimezone(timezone.utc):
            continue
        if _within_launch_window(scheduled, event, now):
            retryable.append((scheduled, event))

    if not due and not retryable:
        return {"status": "idle", "checked_at": utc_now(), "reason": "no event due"}

    if _active_lease(store, now):
        return {"status": "busy", "checked_at": utc_now(), "reason": "authority writer lease is active"}

    # Dispatch at most one due job.  The next five-minute scheduler tick handles
    # another backlog item after the shared authority becomes idle.
    candidates = sorted(set(due + retryable), key=lambda item: item[0])
    due_keys = {(scheduled, event.event_id) for scheduled, event in due}
    calendar_error: AuthorityError | None = None
    for scheduled, event in candidates:
        # Reconciliation above remains unconditional, including old LROs that
        # were accidentally dispatched on holidays. Only new market launches
        # are filtered; backup, acceptance and maintenance retain their slots.
        if event.event_id in CORE_MARKET_EVENT_IDS:
            try:
                trading = _launch_market_session(store, scheduled, now=now)
            except AuthorityError as exc:
                # Do not let a failed market launch block an acceptance slot
                # that can refresh the calendar, or an independent backup.
                calendar_error = exc
                continue
            if not trading.get("is_trading_day"):
                continue
        key = marker_key(scheduled.date(), event)
        try:
            marker, generation = store.read_json(key)
        except FileNotFoundError:
            if (scheduled, event.event_id) not in due_keys:
                continue
            marker = {
                "schema_version": 1,
                **launch_contract,
                "event_id": event.event_id,
                "stage": event.stage,
                "scheduled_at": scheduled.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "status": "pending",
                "attempts": 0,
                "created_at": utc_now(),
            }
            try:
                generation = store.write_json(key, marker, if_generation_match=0)
            except GenerationConflict:
                marker, generation = store.read_json(key)
        if (
            marker.get("status") == "success"
            or int(marker.get("attempts") or 0) >= event.lro_max_attempts
        ):
            continue
        if marker.get("status") == "dispatched" and marker.get("operation"):
            continue
        retry_after = marker.get("retry_after")
        if retry_after and parse_utc(retry_after, label="dispatch retry_after") > now.astimezone(timezone.utc):
            continue
        attempts = int(marker.get("attempts") or 0) + 1
        intent = (
            f"{scheduled.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}"
            f"/{event.event_id}/{attempts}"
        )
        blocker = {
            "schema_version": 1,
            **launch_contract,
            "status": "launching",
            "marker_key": key,
            "dispatch_intent": intent,
            "event_id": event.event_id,
            "stage": event.stage,
            "attempt": attempts,
            "scheduled_at": _utc_iso(scheduled),
            "armed_at": utc_now(),
        }
        blocker_generation = store.write_json(
            GLOBAL_LAUNCH_BLOCKER_KEY,
            blocker,
            if_generation_match=blocker_generation,
        )
        # Linearize the launch before calling the non-idempotent RunJob API.
        # If RunJob succeeds but persisting its operation name fails, this
        # per-event intent and the global blocker both remain and prevent every
        # later scheduler tick from issuing any new execution.
        marker.update(
            **launch_contract,
            status="launching",
            attempts=attempts,
            dispatch_intent=intent,
            operation=None,
            launch_intent_at=utc_now(),
            retry_after=(now.astimezone(timezone.utc) + timedelta(minutes=10))
            .isoformat()
            .replace("+00:00", "Z"),
            error=None,
            finished_at=None,
            execution=None,
            terminal_evidence=None,
        )
        generation = store.write_json(key, marker, if_generation_match=generation)
        launch_now = _clock_now(clock)
        if not _within_launch_window(scheduled, event, launch_now):
            marker.update(
                status="launch_expired",
                finished_at=_utc_iso(launch_now),
                error="dispatch launch window expired before jobs.run",
            )
            generation = store.write_json(key, marker, if_generation_match=generation)
            blocker.update(
                status="resolved",
                resolved_at=_utc_iso(launch_now),
                resolution="launch_expired",
            )
            store.write_json(
                GLOBAL_LAUNCH_BLOCKER_KEY,
                blocker,
                if_generation_match=blocker_generation,
            )
            return {
                "status": "idle",
                "checked_at": _utc_iso(launch_now),
                "reason": "launch window expired before jobs.run",
            }
        operation_name = str(jobs.run(event.stage)).strip()
        if not operation_name:
            # Keep the already-committed launch intent ambiguous rather than
            # turning an untrackable accepted request into a retry candidate.
            raise AuthorityError("Cloud Run RunJob returned no operation name")
        marker.update(
            status="dispatched",
            operation=operation_name,
            dispatched_at=utc_now(),
        )
        generation = store.write_json(key, marker, if_generation_match=generation)
        blocker.update(
            status="resolved",
            operation=operation_name,
            resolved_at=utc_now(),
            resolution="operation_committed",
        )
        store.write_json(
            GLOBAL_LAUNCH_BLOCKER_KEY,
            blocker,
            if_generation_match=blocker_generation,
        )
        return {
            "status": "dispatched",
            "event": event.event_id,
            "stage": event.stage,
            "attempt": attempts,
            "operation": operation_name,
        }
    if calendar_error is not None:
        raise calendar_error
    return {"status": "idle", "checked_at": utc_now(), "reason": "due events already terminal"}


def health() -> dict[str, str]:
    return {"status": "ok", "checked_at": utc_now()}


def dispatch() -> dict[str, Any]:
    bucket = os.getenv("TWN_STOCK_GCS_BUCKET")
    project = os.getenv("GOOGLE_CLOUD_PROJECT")
    location = os.getenv("TWN_STOCK_GCP_REGION", "us-west1")
    prefix = os.getenv("TWN_STOCK_GCP_JOB_PREFIX", "twn-stock")
    if not bucket or not project:
        raise HTTPException(status_code=500, detail="dispatcher environment is incomplete")
    try:
        now = datetime.now(TAIPEI)
        return dispatch_once(
            GCSObjectStore(bucket),
            CloudRunJobs(project, location, prefix),
            now=now,
            clock=lambda: datetime.now(TAIPEI),
            pipeline_image=os.getenv(PIPELINE_IMAGE_ENV),
        )
    except (AuthorityError, GenerationConflict, OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)[:1000]) from exc


if FastAPI is not None:
    app = FastAPI(title="TWN Stock Cloud Run Dispatcher")
    app.get("/health")(health)
    app.post("/dispatch")(dispatch)
else:  # pragma: no cover - only reached by dependency-light unit tests
    app = None
