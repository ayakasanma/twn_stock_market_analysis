#!/usr/bin/env python3
"""Authenticated Cloud Run scheduler dispatcher for the GCP fallback.

One Cloud Scheduler job calls this service every five minutes.  The service
maps Taipei wall-clock time to fixed pipeline jobs, persists generation-matched
dispatch markers, polls the Cloud Run long-running operation, and retries a
failed invocation at most three times.  Actual market writers still serialize
through the authority lease in :mod:`scripts.ops.gcp_pipeline`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from fastapi import FastAPI, HTTPException
except ImportError:  # schedule-contract unit tests do not need the HTTP runtime
    FastAPI = None  # type: ignore[assignment,misc]
    HTTPException = RuntimeError  # type: ignore[assignment,misc]

from scripts.ops.gcp_pipeline import (
    GCSObjectStore,
    GenerationConflict,
    LEASE_KEY,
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


@dataclass(frozen=True)
class ScheduleEvent:
    event_id: str
    stage: str
    weekdays: frozenset[int]
    at: time
    catchup_minutes: int


EVENTS = (
    ScheduleEvent("backup-0130", "backup", frozenset({1, 2, 3, 4, 5}), time(1, 30), 180),
    ScheduleEvent("acceptance-0215", "acceptance", frozenset({1, 2, 3, 4, 5}), time(2, 15), 15),
    ScheduleEvent("market-close-1335", "market-close", frozenset(range(5)), time(13, 35), 14),
    ScheduleEvent("market-close-1350", "market-close", frozenset(range(5)), time(13, 50), 14),
    ScheduleEvent("market-close-1405", "market-close", frozenset(range(5)), time(14, 5), 9),
    ScheduleEvent("market-close-1415", "market-close", frozenset(range(5)), time(14, 15), 15),
    ScheduleEvent("mainforce-1620", "mainforce", frozenset(range(5)), time(16, 20), 45),
    ScheduleEvent("full-1710", "full", frozenset(range(5)), time(17, 10), 120),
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
    for event in EVENTS:
        if local.weekday() not in event.weekdays:
            continue
        scheduled = datetime.combine(local.date(), event.at, tzinfo=TAIPEI)
        if scheduled <= local <= scheduled + timedelta(minutes=event.catchup_minutes):
            rows.append((scheduled, event))
    return sorted(rows, key=lambda item: item[0])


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

    def status(self, operation_name: str) -> tuple[str, str | None]:
        operation = self._operations.get_operation(name=operation_name)
        if not operation.done:
            return "running", None
        if operation.HasField("error") and operation.error.code:
            return "failed", f"{operation.error.code}: {operation.error.message}"[:1000]
        return "success", None


def _active_lease(store: GCSObjectStore, now: datetime) -> bool:
    try:
        payload, _ = store.read_json(LEASE_KEY)
    except FileNotFoundError:
        return False
    return parse_utc(payload.get("expires_at"), label="writer lease expires_at") >= now.astimezone(timezone.utc)


def dispatch_once(
    store: GCSObjectStore,
    jobs: CloudRunJobs,
    *,
    now: datetime,
) -> dict[str, Any]:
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
        if operation_name and state == "dispatched":
            status, error = jobs.status(operation_name)
            if status == "running":
                return {"status": "running", "event": event.event_id, "operation": operation_name}
            marker.update(status=status, finished_at=utc_now(), error=error)
            store.write_json(key, marker, if_generation_match=generation)
            if status == "success":
                continue
            marker, generation = store.read_json(key)
        attempts = int(marker.get("attempts") or 0)
        if attempts >= MAX_ATTEMPTS:
            continue
        retry_after = marker.get("retry_after")
        if retry_after and parse_utc(retry_after, label="dispatch retry_after") > now.astimezone(timezone.utc):
            continue
        retryable.append((scheduled, event))

    if not due and not retryable:
        return {"status": "idle", "checked_at": utc_now(), "reason": "no event due"}

    if _active_lease(store, now):
        return {"status": "busy", "checked_at": utc_now(), "reason": "authority writer lease is active"}

    # Dispatch at most one due job.  The next five-minute scheduler tick handles
    # another backlog item after the shared authority becomes idle.
    candidates = sorted(set(due + retryable), key=lambda item: item[0])
    due_keys = {(scheduled, event.event_id) for scheduled, event in due}
    for scheduled, event in candidates:
        key = marker_key(scheduled.date(), event)
        try:
            marker, generation = store.read_json(key)
        except FileNotFoundError:
            if (scheduled, event.event_id) not in due_keys:
                continue
            marker = {
                "schema_version": 1,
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
        if marker.get("status") == "success" or int(marker.get("attempts") or 0) >= MAX_ATTEMPTS:
            continue
        if marker.get("status") == "dispatched" and marker.get("operation"):
            continue
        retry_after = marker.get("retry_after")
        if retry_after and parse_utc(retry_after, label="dispatch retry_after") > now.astimezone(timezone.utc):
            continue
        attempts = int(marker.get("attempts") or 0) + 1
        operation_name = jobs.run(event.stage)
        marker.update(
            status="dispatched",
            attempts=attempts,
            operation=operation_name,
            dispatched_at=utc_now(),
            retry_after=(now.astimezone(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            error=None,
        )
        store.write_json(key, marker, if_generation_match=generation)
        return {
            "status": "dispatched",
            "event": event.event_id,
            "stage": event.stage,
            "attempt": attempts,
            "operation": operation_name,
        }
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
        return dispatch_once(
            GCSObjectStore(bucket),
            CloudRunJobs(project, location, prefix),
            now=datetime.now(TAIPEI),
        )
    except (AuthorityError, GenerationConflict, OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)[:1000]) from exc


if FastAPI is not None:
    app = FastAPI(title="TWN Stock Cloud Run Dispatcher")
    app.get("/health")(health)
    app.post("/dispatch")(dispatch)
else:  # pragma: no cover - only reached by dependency-light unit tests
    app = None
