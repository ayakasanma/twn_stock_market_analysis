#!/usr/bin/env python3
"""Cloud Run/GCS five-official-session shadow acceptance gate.

This is deliberately independent of the OCI systemd/mount gate.  It consumes
the same pipeline reports and stage/site quality contracts, but verifies the
actual per-stage Cloud Run cgroup limits, generation-pinned GCS authority, and
next-morning isolated GCS backup round-trip evidence.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sys
import time as monotonic_time
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.ops import oci_pipeline
from scripts.ops.gcp_backup import (
    BACKUP_FILES,
    COMMIT_PREFIX,
    EVIDENCE_PREFIX,
    LATEST_EVIDENCE_KEY,
)
from scripts.ops.gcp_dispatcher import (
    EVENTS as DISPATCH_EVENTS,
    SCHEDULE_POLICY,
    SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    SCHEDULE_POLICY_VERSION,
    official_market_session,
)
from scripts.ops.gcp_pipeline import (
    POINTER_KEY,
    PIPELINE_IMAGE_RE,
    AuthorityError,
    GCSObjectStore,
    GenerationConflict,
    ObjectStore,
    WRITER_ATTEMPT_PREFIX,
    WRITER_SCHEDULE_POLICY,
    WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    WRITER_SCHEDULE_POLICY_VERSION,
    canonical_json,
    materialize_authority,
    sha256_file,
    utc_now,
    validate_ephemeral_root,
    validate_pointer,
    writer_lease,
)
from scripts.ops.oci_shadow_acceptance import (
    GIB,
    TAIPEI,
    _finite_number,
    _full_manifest_errors,
    _site_errors,
    expected_market_sessions,
    load_authority_session_counts,
    load_official_calendar,
    load_pipeline_runs,
    parse_datetime,
)


CALENDAR_KEY = "evidence/calendar/twse-holiday-calendar.json"
CURRENT_REPORT_KEY = "evidence/acceptance/current.json"
HISTORY_PREFIX = "evidence/acceptance/history"
DISPATCH_TERMINAL_PREFIX = "evidence/dispatch-terminals"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CANONICAL_UTC_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{6})?Z$"
)
LEGACY_WHOLE_SECOND_UTC_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)
STAGE_POLICY = {
    "market-close": {"deadline": time(14, 30), "site": True, "memory_gb": 4},
    "mainforce": {"deadline": time(18, 20), "site": False, "memory_gb": 4},
    "full": {"deadline": time(20, 35), "site": True, "memory_gb": 8},
    "etf": {"deadline": time(23, 5), "site": True, "memory_gb": 4},
}
CURRENT_DISPATCH_EVENT_REGISTRY = {
    event.event_id: {
        "stage": event.stage,
        "at": event.at,
        "weekdays": event.weekdays,
        "lro_max_attempts": event.lro_max_attempts,
    }
    for event in DISPATCH_EVENTS
}
# These immutable rows can already exist in the append-only namespace.  Keep
# their shape readable forever, but never let a superseded slot satisfy the
# forward-only acceptance contract.
LEGACY_DISPATCH_EVENT_REGISTRY = {
    "full-1710": {
        "stage": "full",
        "at": time(17, 10),
        "weekdays": frozenset(range(5)),
        "lro_max_attempts": 3,
    },
}
DISPATCH_EVENT_REGISTRY = {
    **LEGACY_DISPATCH_EVENT_REGISTRY,
    **CURRENT_DISPATCH_EVENT_REGISTRY,
}
KNOWN_DISPATCH_EVENTS = {
    event_id: str(policy["stage"])
    for event_id, policy in DISPATCH_EVENT_REGISTRY.items()
}
REQUIRED_DISPATCH_EVENTS = {
    event_id: KNOWN_DISPATCH_EVENTS[event_id]
    for event_id in (
        "market-close-1345",
        "mainforce-1620",
        "full-1825",
        "etf-2040",
        "etf-2240",
    )
}
REQUIRED_DISPATCH_EVENT_TIMES = {
    "market-close-1345": time(13, 45),
    "mainforce-1620": time(16, 20),
    "full-1825": time(18, 25),
    "etf-2040": time(20, 40),
    "etf-2240": time(22, 40),
}
DISPATCH_EFFECTIVE_SESSION = date.fromisoformat(
    SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
)
WRITER_EVENT_TARGET_MODE = {
    "market-close-1345": "same-day",
    "mainforce-1620": "same-day",
    "full-1825": "same-day",
    "etf-2040": "same-day",
    "etf-2240": "same-day",
    # This weekday maintenance slot can run on an exchange holiday.  It
    # extends the latest authority available on or before its scheduled day;
    # future journals pin that exact generation-backed session rather than
    # inferring a target from a completion date that may cross midnight.
    "mainforce-backfill-2330": "latest-official-on-or-before",
    "kline-backfill-0230": "previous-official",
    "kline-backfill-sat-1100": "previous-official",
    "mainforce-backfill-sun-0220": "previous-official",
    "full-sat-0930": "previous-official",
    # Retained only so historical evidence is parseable.  It is never
    # creditable, even if its scheduled date is after the policy epoch.
    "full-1710": "same-day",
}
SITE_WRITER_STAGES = frozenset(
    stage for stage, policy in STAGE_POLICY.items() if policy["site"]
)
WRITER_STAGES = frozenset(
    {"market-close", "mainforce", "full", "etf", "kline-backfill", "mainforce-backfill"}
)
MAINTENANCE_STAGES = frozenset({"kline-backfill", "mainforce-backfill"})


def _canonical_utc_datetime(value: object, *, label: str) -> datetime:
    if not isinstance(value, str) or not CANONICAL_UTC_RE.fullmatch(value):
        raise AuthorityError(f"{label} is not a canonical aware UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise AuthorityError(
            f"{label} is not a canonical aware UTC timestamp"
        ) from exc
    timespec = "microseconds" if parsed.microsecond else "seconds"
    canonical = parsed.isoformat(timespec=timespec).replace("+00:00", "Z")
    if value != canonical:
        raise AuthorityError(f"{label} is not a canonical aware UTC timestamp")
    return parsed


def _normalize_attempt_report(report: dict[str, Any]) -> dict[str, Any]:
    record = {
        "run_id": str(report.get("run_id") or ""),
        "stage": str(report.get("stage") or ""),
        "started_at": str(report.get("started_at") or ""),
        "finished_at": str(report.get("finished_at") or ""),
        "status": str(report.get("status") or ""),
        "database_promoted": bool(report.get("database_promoted")),
        "site_promoted": bool(report.get("site_promoted")),
        "publish_target": str(report.get("publish_target") or ""),
        "report": report,
        "cloud_run_execution": str(report.get("cloud_run_execution") or ""),
        "malformed": None,
        "column_mismatches": [],
    }
    stage_report = report.get("stage_report") or {}
    raw_target = report.get("expected_session") or stage_report.get("target_date")
    if raw_target:
        record["target"] = _strict_date(raw_target)
        record["target_malformed"] = record["target"] is None
    else:
        observed = parse_datetime(record["finished_at"]) or parse_datetime(record["started_at"])
        record["target"] = observed.astimezone(TAIPEI).date().isoformat() if observed else None
        record["target_malformed"] = False
    return record


def _load_writer_attempts(store: ObjectStore) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    for key, listed_generation in store.list_objects(f"{WRITER_ATTEMPT_PREFIX}/"):
        if not re.fullmatch(
            rf"{re.escape(WRITER_ATTEMPT_PREFIX)}/[A-Za-z0-9._-]{{1,200}}\.json",
            key,
        ):
            raise AuthorityError(f"unexpected object in writer-attempt namespace: {key}")
        payload, generation = store.read_json(key)
        report = payload.get("record") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or not isinstance(report, dict)
            or generation != listed_generation
        ):
            raise AuthorityError(f"writer-attempt evidence is malformed: {key}")
        normalized = _normalize_attempt_report(report)
        normalized["cloud_run_execution"] = str(
            payload.get("cloud_run_execution") or ""
        )
        # This is the journal linearization timestamp.  It must survive the
        # ops.db merge so the global LRO/journal audit can prove that the
        # writer record was durable before Cloud Run declared completion.
        normalized["recorded_at"] = payload.get("recorded_at")
        normalized["schedule_policy"] = payload.get("schedule_policy")
        normalized["schedule_policy_version"] = payload.get(
            "schedule_policy_version"
        )
        normalized["schedule_policy_effective_official_session"] = payload.get(
            "schedule_policy_effective_official_session"
        )
        normalized["pipeline_image"] = payload.get("pipeline_image")
        normalized["_journal_key"] = key
        normalized["_journal_generation"] = generation
        if (
            not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", normalized["run_id"])
            or not key.endswith(f"/{normalized['run_id']}.json")
            or normalized["stage"] not in WRITER_STAGES
        ):
            raise AuthorityError(f"writer-attempt key does not match its run ID: {key}")
        _canonical_utc_datetime(
            normalized["recorded_at"], label=f"{key} recorded_at"
        )
        if not re.fullmatch(
            r"[A-Za-z0-9._-]{1,200}", normalized["cloud_run_execution"]
        ):
            raise AuthorityError(
                f"writer-attempt Cloud Run execution is malformed: {key}"
            )
        attempts.append(normalized)
    return attempts


def _load_dispatch_terminals(
    store: ObjectStore,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    terminals: list[dict[str, Any]] = []
    observed_operations: dict[str, str] = {}
    observed_executions: dict[str, str] = {}
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        raise AuthorityError("dispatch-terminal loader clock must be timezone-aware")
    current_time = current_time.astimezone(timezone.utc)
    pattern = re.compile(
        rf"{re.escape(DISPATCH_TERMINAL_PREFIX)}/"
        r"([0-9]{4}-[0-9]{2}-[0-9]{2})/"
        r"([a-z0-9-]{1,100})/([1-9][0-9]*)\.json"
    )
    for key, listed_generation in store.list_objects(f"{DISPATCH_TERMINAL_PREFIX}/"):
        match = pattern.fullmatch(key)
        if not match:
            raise AuthorityError(f"unexpected object in dispatch-terminal namespace: {key}")
        payload, generation = store.read_json(key)
        scheduled_date, event_id, raw_attempt = match.groups()
        attempt = int(raw_attempt)
        if generation != listed_generation:
            raise AuthorityError(f"dispatch-terminal generation changed while reading: {key}")
        policy = DISPATCH_EVENT_REGISTRY.get(event_id)
        payload_attempt = payload.get("attempt") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or payload.get("event_id") != event_id
            or type(payload_attempt) is not int
            or payload_attempt != attempt
            or policy is None
            or payload.get("stage") != policy["stage"]
            or attempt > int(policy["lro_max_attempts"])
        ):
            raise AuthorityError(f"dispatch-terminal evidence is malformed: {key}")

        status = payload.get("status")
        error = payload.get("error")
        if (
            status not in {"success", "failed"}
            or (status == "success" and error is not None)
            or (
                status == "failed"
                and (not isinstance(error, str) or not error.strip() or len(error) > 1000)
            )
        ):
            raise AuthorityError(f"dispatch-terminal status/error is malformed: {key}")

        operation = payload.get("operation")
        execution = payload.get("execution")
        if not isinstance(operation, str) or not re.fullmatch(r"\S{1,1000}", operation):
            raise AuthorityError(f"dispatch-terminal operation is malformed: {key}")
        if execution is not None and (
            not isinstance(execution, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", execution)
        ):
            raise AuthorityError(f"dispatch-terminal execution is malformed: {key}")

        scheduled = _canonical_utc_datetime(
            payload.get("scheduled_at"), label=f"{key} scheduled_at"
        )
        observed = _canonical_utc_datetime(
            payload.get("observed_at"), label=f"{key} observed_at"
        )
        lifecycle: dict[str, datetime | None] = {}
        for field in ("create_time", "start_time", "completion_time"):
            raw_value = payload.get(field)
            lifecycle[field] = (
                None
                if raw_value is None
                else _canonical_utc_datetime(raw_value, label=f"{key} {field}")
            )
        try:
            scheduled_session = date.fromisoformat(scheduled_date)
        except ValueError as exc:
            raise AuthorityError(
                f"dispatch-terminal scheduled date is malformed: {key}"
            ) from exc
        expected_local = datetime.combine(scheduled_session, policy["at"], TAIPEI)
        if (
            scheduled.astimezone(TAIPEI) != expected_local
            or scheduled_session.weekday() not in policy["weekdays"]
            or scheduled > observed
            or observed > current_time
        ):
            raise AuthorityError(f"dispatch-terminal timestamps are invalid: {key}")
        lifecycle_values = [
            lifecycle["create_time"],
            lifecycle["start_time"],
            lifecycle["completion_time"],
        ]
        intrinsic_errors: list[str] = []
        seen_missing_lifecycle = False
        present_lifecycle: list[datetime] = []
        for value in lifecycle_values:
            if value is None:
                seen_missing_lifecycle = True
                continue
            if seen_missing_lifecycle:
                raise AuthorityError(
                    f"dispatch-terminal lifecycle timestamps are inconsistent: {key}"
                )
            present_lifecycle.append(value)
        if present_lifecycle and not (
            scheduled <= present_lifecycle[0]
            and all(
                earlier <= later
                for earlier, later in zip(
                    present_lifecycle, present_lifecycle[1:], strict=False
                )
            )
            and present_lifecycle[-1] <= observed
        ):
            raise AuthorityError(f"dispatch-terminal timestamps are invalid: {key}")
        if len(present_lifecycle) != len(lifecycle_values):
            intrinsic_errors.append(
                "Cloud Run execution lifecycle timestamps are incomplete"
            )
        if execution is None:
            intrinsic_errors.append("Cloud Run execution identity is missing")

        is_current_event = event_id in CURRENT_DISPATCH_EVENT_REGISTRY
        policy_fields_match = (
            payload.get("schedule_policy") == SCHEDULE_POLICY
            and type(payload.get("schedule_policy_version")) is int
            and payload.get("schedule_policy_version") == SCHEDULE_POLICY_VERSION
            and payload.get("schedule_policy_effective_official_session")
            == SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
        )
        if scheduled_session >= DISPATCH_EFFECTIVE_SESSION and is_current_event:
            policy_scope = True
            if not policy_fields_match:
                intrinsic_errors.append(
                    "launch-bound schedule policy is missing or stale"
                )
            if not isinstance(payload.get("pipeline_image"), str) or not (
                PIPELINE_IMAGE_RE.fullmatch(str(payload.get("pipeline_image") or ""))
            ):
                intrinsic_errors.append(
                    "launch-bound immutable pipeline image digest is missing or invalid"
                )
            creditable = not intrinsic_errors and execution is not None
        else:
            # Legacy and pre-epoch objects remain part of the immutable audit
            # trail, but are explicitly excluded from slot/health credit.
            policy_scope = False
            creditable = False

        previous_key = observed_operations.setdefault(operation, key)
        if previous_key != key:
            raise AuthorityError(
                f"dispatch-terminal operation identity is duplicated: {previous_key}, {key}"
            )
        if execution is not None:
            previous_key = observed_executions.setdefault(execution, key)
            if previous_key != key:
                raise AuthorityError(
                    f"dispatch-terminal execution identity is duplicated: {previous_key}, {key}"
                )
        terminals.append(
            {
                **payload,
                "key": key,
                "generation": generation,
                "scheduled_date": scheduled_date,
                "attempt": attempt,
                "policy_scope": policy_scope,
                "creditable": creditable,
                "intrinsic_errors": intrinsic_errors,
            }
        )
    return terminals


def _merge_writer_runs(
    state_runs: list[dict[str, Any]], journal_runs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    merged = {str(row.get("run_id") or ""): row for row in state_runs}
    for journal in journal_runs:
        run_id = str(journal.get("run_id") or "")
        existing = merged.get(run_id)
        if existing is not None:
            for field in ("stage", "started_at", "finished_at", "status", "publish_target"):
                if str(existing.get(field) or "") != str(journal.get(field) or ""):
                    journal["column_mismatches"] = sorted(
                        set(journal.get("column_mismatches") or []) | {f"journal:{field}"}
                    )
            for field in ("database_promoted", "site_promoted"):
                if bool(existing.get(field)) != bool(journal.get(field)):
                    journal["column_mismatches"] = sorted(
                        set(journal.get("column_mismatches") or []) | {f"journal:{field}"}
                    )
        merged[run_id] = journal
    return sorted(merged.values(), key=lambda row: str(row.get("started_at") or ""))


def _strict_date(value: object) -> str | None:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError):
        return None


def _deadline(session: str, stage: str) -> datetime:
    return datetime.combine(date.fromisoformat(session), STAGE_POLICY[stage]["deadline"], TAIPEI)


def _dispatch_terminal_errors(
    terminal: dict[str, Any],
    *,
    session: str,
    now: datetime,
) -> list[str]:
    errors: list[str] = []
    event_id = str(terminal.get("event_id") or "")
    stage = str(terminal.get("stage") or "")
    scheduled = parse_datetime(terminal.get("scheduled_at"))
    created = parse_datetime(terminal.get("create_time"))
    started = parse_datetime(terminal.get("start_time"))
    completed = parse_datetime(terminal.get("completion_time"))
    observed = parse_datetime(terminal.get("observed_at"))
    expected_stage = REQUIRED_DISPATCH_EVENTS.get(event_id)
    expected_time = REQUIRED_DISPATCH_EVENT_TIMES.get(event_id)
    if terminal.get("creditable") is not True:
        errors.append("dispatch terminal is outside the active schedule policy or incomplete")
    errors.extend(str(value) for value in terminal.get("intrinsic_errors") or [])
    if (
        terminal.get("schedule_policy") != SCHEDULE_POLICY
        or terminal.get("schedule_policy_version") != SCHEDULE_POLICY_VERSION
        or terminal.get("schedule_policy_effective_official_session")
        != SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
    ):
        errors.append("dispatch terminal schedule policy binding is invalid")
    if terminal.get("scheduled_date") != session:
        errors.append("dispatch terminal belongs to another official session")
    if expected_stage != stage or expected_time is None:
        errors.append("dispatch terminal event/stage is not a required writer slot")
    if (
        scheduled is None
        or created is None
        or started is None
        or completed is None
        or observed is None
        or not scheduled <= created <= started <= completed <= observed <= now
    ):
        errors.append("dispatch terminal timestamps are missing, inverted, or in the future")
    elif expected_time is not None and scheduled.astimezone(TAIPEI) != datetime.combine(
        date.fromisoformat(session), expected_time, TAIPEI
    ):
        errors.append("dispatch terminal scheduled time differs from its exact slot")
    if terminal.get("status") != "success":
        errors.append("scheduled Cloud Run operation was not terminal-success")
    if terminal.get("status") == "success" and terminal.get("error") is not None:
        errors.append("successful dispatch terminal unexpectedly records an error")
    if terminal.get("status") == "failed" and not str(terminal.get("error") or "").strip():
        errors.append("failed dispatch terminal has no error")
    if completed is not None and stage in STAGE_POLICY and completed.astimezone(
        TAIPEI
    ) > _deadline(session, stage):
        errors.append("scheduled Cloud Run operation missed its Taipei completion deadline")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", str(terminal.get("execution") or "")):
        errors.append("dispatch terminal execution name is invalid")
    return errors


def _snapshot_not_before_backup_start(
    *,
    backup_started: datetime,
    authority_snapshot: datetime,
    raw_authority_snapshot: object,
) -> bool:
    if backup_started <= authority_snapshot:
        return True
    # Legacy backup writers truncated only the lease-held snapshot to a whole
    # second. Accept exactly that same-UTC-second serialization shape, not a
    # general clock-skew allowance; the lineage cutoff remains unchanged.
    if not LEGACY_WHOLE_SECOND_UTC_RE.fullmatch(str(raw_authority_snapshot or "")):
        return False
    return authority_snapshot.astimezone(timezone.utc) == backup_started.astimezone(
        timezone.utc
    ).replace(microsecond=0)


def _resource_errors(
    report: dict[str, Any],
    *,
    memory_gb: float,
    require_supervisor: bool = False,
) -> list[str]:
    resource = report.get("resource_usage") or report
    errors: list[str] = []
    if not resource.get("available"):
        return ["Cloud Run resource evidence is unavailable"]
    scope = resource.get("scope")
    if scope not in {"cgroup-v2", "process-tree-rusage-upper-bound"}:
        return ["Cloud Run resource evidence uses an unsupported scope"]
    effective = _finite_number(resource.get("effective_memory_bytes"))
    peak = _finite_number(resource.get("memory_peak_bytes"))
    ratio = _finite_number(resource.get("memory_peak_ratio"))
    swap = _finite_number(resource.get("swap_peak_bytes"))
    expected = memory_gb * GIB
    if effective is None or not expected * 0.80 <= effective <= expected * 1.10:
        errors.append("effective memory does not match the configured Cloud Run job")
    if peak is None or peak <= 0 or ratio is None or not 0 < ratio <= 0.90:
        errors.append("memory peak evidence is missing or exceeds 90%")
    elif effective and abs(peak / effective - ratio) > 0.01:
        errors.append("memory peak ratio is inconsistent")
    if scope == "cgroup-v2":
        if swap is None or swap < 0 or swap > GIB:
            errors.append("swap peak is missing or exceeds 1 GiB")
        events = resource.get("memory_events") or {}
        for key in ("oom", "oom_kill", "oom_group_kill"):
            if _finite_number(events.get(key)) != 0:
                errors.append(f"cgroup memory.events {key} is nonzero or missing")
        if _finite_number(resource.get("oom_count")) != 0 or _finite_number(
            resource.get("oom_kill_count")
        ) != 0:
            errors.append("cgroup OOM counters are nonzero or missing")
    else:
        process = resource.get("process") or {}
        self_peak = _finite_number(process.get("self_peak_rss_bytes"))
        child_peak = _finite_number(process.get("child_peak_rss_bytes"))
        supervisor_peak = _finite_number(process.get("supervisor_peak_rss_bytes"))
        supervisor_pid = process.get("supervisor_pid")
        expected_semantics = (
            "supervisor_maxrss_plus_parent_maxrss_plus_"
            "max_waited_child_maxrss_upper_bound"
            if require_supervisor
            else "parent_maxrss_plus_max_waited_child_maxrss_upper_bound"
        )
        if resource.get("memory_peak_semantics") != expected_semantics:
            errors.append("Cloud Run maxRSS fallback semantics are missing")
        expected_peak = (
            self_peak + child_peak
            if self_peak is not None and child_peak is not None
            else None
        )
        if require_supervisor:
            if (
                supervisor_peak is None
                or supervisor_peak <= 0
                or isinstance(supervisor_pid, bool)
                or not isinstance(supervisor_pid, int)
                # PID 1 is legitimate in Cloud Run when the outer Python
                # window supervisor is the container init.  Capture already
                # proves that this positive PID equals the live getppid() and
                # reads the matching /proc/<pid>/status VmHWM.
                or supervisor_pid < 1
            ):
                errors.append("Cloud Run mainforce supervisor maxRSS is missing")
                expected_peak = None
            elif expected_peak is not None:
                expected_peak += supervisor_peak
        if (
            self_peak is None
            or self_peak <= 0
            or child_peak is None
            or child_peak < 0
            or peak is None
            or expected_peak is None
            or abs(expected_peak - peak) > 1
        ):
            errors.append("Cloud Run maxRSS fallback arithmetic is inconsistent")
        if (
            resource.get("terminal_success_observed") is not True
            or report.get("status") not in {None, "success"}
        ):
            errors.append("Cloud Run maxRSS fallback lacks terminal-success evidence")
        if (
            _finite_number(resource.get("host_swap_bytes")) != 0
            or swap != 0
        ):
            errors.append("Cloud Run maxRSS fallback requires zero host swap")
        if (
            resource.get("memory_events_available") is not False
            or resource.get("cgroup_memory_peak_available") is not False
            or resource.get("oom_count") is not None
            or resource.get("oom_kill_count") is not None
        ):
            errors.append("Cloud Run maxRSS fallback falsely claims cgroup OOM evidence")
    return errors


def _storage_errors(report: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for label in ("storage_before", "storage_after"):
        storage = report.get(label) or {}
        free = _finite_number(storage.get("free_gb"))
        total = _finite_number(storage.get("total_gb"))
        if free is None or free < 1 or total is None or total < 9:
            errors.append(f"{label} does not prove the dedicated 10 GiB work disk/headroom")
    return errors


def _run_errors(
    record: dict[str, Any],
    *,
    session: str,
    shadow_url: str,
    now: datetime,
    apply_deadline: bool = True,
) -> list[str]:
    stage = str(record.get("stage") or "")
    report = record.get("report") or {}
    errors: list[str] = []
    if stage not in WRITER_STAGES:
        return ["unknown writer stage"]
    if record.get("malformed") or record.get("column_mismatches"):
        errors.append("pipeline row/report JSON is malformed or inconsistent")
    if record.get("target") != session:
        errors.append("writer target differs from the official session")
    if record.get("status") != "success" or report.get("status") != "success":
        errors.append("writer did not finish successfully")
    if record.get("publish_target") != "shadow" or report.get("publish_target") != "shadow":
        errors.append("writer did not publish to shadow")
    if not record.get("database_promoted") or not report.get("database_promoted"):
        errors.append("writer did not promote its database candidate")
    site_stage = stage in STAGE_POLICY and STAGE_POLICY[stage]["site"]
    if site_stage and (not record.get("site_promoted") or not report.get("site_promoted")):
        errors.append("site writer did not promote its site candidate")
    if site_stage:
        candidate_manifest = str(report.get("candidate_manifest_sha256") or "")
        authority_manifest = str(report.get("authority_manifest_sha256") or "")
        if report.get("authority_commit_status") != "committed":
            errors.append("site writer has no committed authority pointer")
        if (
            not SHA256_RE.fullmatch(candidate_manifest)
            or authority_manifest != candidate_manifest
        ):
            errors.append("site writer candidate/authority manifest identity is invalid")
    if report.get("cloudflare_rollback"):
        errors.append("writer attempted a Cloudflare rollback")
    started = parse_datetime(record.get("started_at"))
    finished = parse_datetime(record.get("finished_at"))
    if started is None or finished is None or started > finished or finished > now:
        errors.append("writer timestamps are missing, inverted, or in the future")
    if (
        apply_deadline
        and stage in STAGE_POLICY
        and finished is not None
        and finished.astimezone(TAIPEI) > _deadline(session, stage)
    ):
        errors.append("writer missed its Taipei completion deadline")
    lock_wait = _finite_number(report.get("lock_wait_seconds"))
    elapsed = _finite_number(report.get("elapsed_seconds"))
    if lock_wait is None or not 0 <= lock_wait <= 5:
        errors.append("writer lock wait exceeds the single-writer gate")
    if elapsed is None or elapsed <= 0:
        errors.append("writer elapsed time is missing")
    if stage == "full" and (elapsed is None or elapsed > 7500):
        errors.append("full export exceeded 7,500 seconds")
    expected_memory = 8 if stage == "full" else 4
    errors.extend(
        _resource_errors(
            report,
            memory_gb=expected_memory,
            require_supervisor=(
                stage == "mainforce"
                and date.fromisoformat(session) >= DISPATCH_EFFECTIVE_SESSION
            ),
        )
    )
    errors.extend(_storage_errors(report))
    if site_stage:
        policy = {"minimum_stock_count": 1800, "shadow_url": shadow_url}
        errors.extend(_site_errors(report, target=session, stage=stage, policy=policy))
        if stage == "full":
            errors.extend(_full_manifest_errors(report, session))
    stage_report = report.get("stage_report") or {}
    if stage in {"market-close", "mainforce", "etf"} and _strict_date(
        stage_report.get("target_date")
    ) != session:
        errors.append("stage report target differs from the official session")
    if stage in {"market-close", "mainforce"} and not (
        stage_report.get("validation") or {}
    ).get("ok"):
        errors.append("stage data validation did not pass")
    if stage == "etf" and (
        report.get("etf_persistence") != "publishable"
        or stage_report.get("persistence_class") != "publishable"
        or stage_report.get("status") != "success"
    ):
        errors.append("ETF result is not fully publishable")
    return sorted(set(errors))


def _load_backups(store: ObjectStore) -> list[dict[str, Any]]:
    backup_objects: dict[str, int] = {}
    for key, generation in store.list_objects("backups/releases/"):
        match = re.fullmatch(
            r"backups/releases/([0-9]{8}T[0-9]{6}Z)/(SHA256SUMS|authority\.json|chip_strategy\.db\.zst|site\.tar\.zst)",
            key,
        )
        if not match or key in backup_objects:
            raise AuthorityError(f"unexpected or ambiguous GCS backup object: {key}")
        backup_objects[key] = generation

    commits: dict[str, tuple[dict[str, Any], int]] = {}
    for key, listed_generation in store.list_objects(f"{COMMIT_PREFIX}/"):
        match = re.fullmatch(r"evidence/backup-commits/([0-9]{8}T[0-9]{6}Z)\.json", key)
        if not match:
            raise AuthorityError(f"unexpected object in backup commit namespace: {key}")
        marker, generation = store.read_json(key)
        if generation != listed_generation or match.group(1) in commits:
            raise AuthorityError(f"backup commit marker identity is ambiguous: {key}")
        commits[match.group(1)] = (marker, generation)

    backups: list[dict[str, Any]] = []
    for key, listed_generation in store.list_objects(f"{EVIDENCE_PREFIX}/"):
        match = re.fullmatch(r"evidence/backups/([0-9]{8}T[0-9]{6}Z)\.json", key)
        if not match:
            raise AuthorityError(f"unexpected object in backup evidence namespace: {key}")
        raw, generation = store.read_bytes(key)
        if generation != listed_generation:
            raise AuthorityError(f"backup evidence generation changed while reading: {key}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuthorityError(f"backup evidence is not valid JSON: {key}") from exc
        if not isinstance(payload, dict) or raw != canonical_json(payload):
            raise AuthorityError(f"backup evidence is not canonical JSON: {key}")
        marker_row = commits.pop(match.group(1), None)
        if marker_row is None:
            raise AuthorityError(f"backup evidence has no final-guard commit marker: {key}")
        marker, marker_generation = marker_row
        raw_sha256 = hashlib.sha256(raw).hexdigest()
        if (
            marker.get("status") != "committed"
            or marker.get("backup_release") != match.group(1)
            or marker.get("evidence_key") != key
            or int(marker.get("evidence_generation") or -1) != generation
            or marker.get("evidence_sha256") != raw_sha256
            or marker.get("guarded_at") != payload.get("final_guarded_at")
            or marker.get("elapsed_seconds") != payload.get("elapsed_seconds")
            or marker.get("resource_usage") != payload.get("resource_usage")
            or payload.get("evidence_commit_state") != "awaiting_guard"
        ):
            raise AuthorityError(f"backup commit marker does not bind its evidence: {key}")
        payload = dict(payload)
        payload["_key"] = key
        payload["_generation"] = generation
        payload["_raw_sha256"] = raw_sha256
        payload["_commit_generation"] = marker_generation
        payload["_commit"] = marker
        payload["_commit_valid"] = True
        expected_objects = {
            str((item or {}).get("key") or ""): int((item or {}).get("generation") or 0)
            for item in ((payload.get("backup_storage") or {}).get("objects") or [])
        }
        payload["_backup_objects_present"] = (
            len(expected_objects) == len(BACKUP_FILES)
            and {Path(key).name for key in expected_objects} == set(BACKUP_FILES)
            and all(backup_objects.get(key) == generation for key, generation in expected_objects.items())
        )
        backups.append(payload)
    if commits:
        raise AuthorityError("orphaned backup commit marker exists")
    return backups


def _backup_errors(
    evidence: dict[str, Any],
    *,
    session: str,
    etf_finished: datetime,
    site_manifest_sha256: str,
    now: datetime,
    authority_release_id: str | None = None,
    authority_pointer_generation: int | None = None,
    authority_pointer_sha256: str | None = None,
    authority_database_sha256: str | None = None,
) -> list[str]:
    errors: list[str] = []
    if not evidence.get("_commit_valid"):
        errors.append("backup has no valid independent final-guard marker")
    if not evidence.get("_backup_objects_present"):
        errors.append("backup generation-pinned GCS objects are missing")
    backup_started = parse_datetime(evidence.get("backup_started_at"))
    snapshot_declared = "authority_snapshot_at" in evidence
    authority_snapshot = parse_datetime(evidence.get("authority_snapshot_at"))
    restored = parse_datetime(evidence.get("restore_verified_at"))
    verified = parse_datetime(evidence.get("verified_at"))
    morning_start = datetime.combine(date.fromisoformat(session) + timedelta(days=1), time(0), TAIPEI)
    morning_end = datetime.combine(date.fromisoformat(session) + timedelta(days=1), time(12), TAIPEI)
    if evidence.get("status") != "success" or restored is None or verified is None:
        errors.append("backup has no successful restore/final verification")
    elif not (etf_finished < restored <= verified <= now):
        errors.append("backup restore/final timestamps are not ordered after ETF")
    if snapshot_declared:
        snapshot_ordered = (
            backup_started is not None
            and authority_snapshot is not None
            and restored is not None
            and _snapshot_not_before_backup_start(
                backup_started=backup_started,
                authority_snapshot=authority_snapshot,
                raw_authority_snapshot=evidence.get("authority_snapshot_at"),
            )
            and authority_snapshot <= restored
        )
        if not snapshot_ordered:
            errors.append("backup authority snapshot timestamp is missing or unordered")
    if restored is None or verified is None or not (
        morning_start <= restored.astimezone(TAIPEI) <= morning_end
        and morning_start <= verified.astimezone(TAIPEI) <= morning_end
    ):
        errors.append("backup did not complete in the next-morning 00:00-12:00 window")
    if evidence.get("authority_target_date") != session:
        errors.append("backup authority target differs from the session")
    if authority_release_id is not None and evidence.get("authority_release_id") != authority_release_id:
        errors.append("backup authority release differs from the current pointer")
    if authority_pointer_generation is not None and int(
        evidence.get("authority_pointer_generation") or -1
    ) != authority_pointer_generation:
        errors.append("backup authority generation differs from the current pointer")
    if authority_pointer_sha256 is not None and evidence.get(
        "authority_pointer_sha256"
    ) != authority_pointer_sha256:
        errors.append("backup pointer hash differs from the current pointer")
    if authority_database_sha256 is not None and evidence.get(
        "authority_database_sha256"
    ) != authority_database_sha256:
        errors.append("backup source database hash differs from the current authority")
    if evidence.get("site_manifest_sha256") != site_manifest_sha256 or evidence.get(
        "authority_site_manifest_sha256"
    ) != site_manifest_sha256:
        errors.append("backup site hash differs from the final validated site lineage")
    for key in (
        "database_sha256",
        "site_manifest_sha256",
        "authority_database_sha256",
        "authority_site_manifest_sha256",
        "authority_pointer_sha256",
    ):
        if not SHA256_RE.fullmatch(str(evidence.get(key) or "")):
            errors.append(f"backup {key} is missing or invalid")
    if int(evidence.get("target_kline_stocks") or 0) < 1800:
        errors.append("backup restored target K-line coverage is below 1,800")
    if evidence.get("required_stock_id") != "8358" or int(
        evidence.get("required_stock_kline_count") or 0
    ) < 1:
        errors.append("backup restore has no positive 8358 target K-line")
    if int((evidence.get("site_contract") or {}).get("exported_stock_count") or 0) < 1800:
        errors.append("backup restored site contract is incomplete")
    backup_storage = evidence.get("backup_storage") or {}
    backup_objects = backup_storage.get("objects") or []
    if (
        backup_storage.get("provider") != "gcs"
        or not backup_storage.get("round_trip_verified")
        or int(backup_storage.get("object_count") or 0) != 4
        or not isinstance(backup_objects, list)
        or len(backup_objects) != 4
    ):
        errors.append("backup has no four-object GCS round-trip proof")
    else:
        names = set()
        for item in backup_objects:
            key = str((item or {}).get("key") or "")
            names.add(Path(key).name)
            if (
                not key.startswith("backups/releases/")
                or int((item or {}).get("generation") or 0) <= 0
                or not SHA256_RE.fullmatch(str((item or {}).get("sha256") or ""))
                or int((item or {}).get("size") or 0) <= 0
            ):
                errors.append("backup GCS object identity is invalid")
        if names != {"SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst"}:
            errors.append("backup GCS object set is not closed")
    offsite = evidence.get("offsite") or {}
    if offsite.get("provider") not in {"disabled", "cloudflare-r2"}:
        errors.append("backup optional offsite provider is invalid")
    if offsite.get("provider") == "cloudflare-r2" and (
        not offsite.get("round_trip_verified")
        or int(offsite.get("object_count") or 0) != 4
    ):
        errors.append("configured R2 backup has no four-object round-trip proof")
    elapsed = _finite_number(evidence.get("elapsed_seconds"))
    if elapsed is None or not 0 < elapsed <= 7200:
        errors.append("backup elapsed time is missing or exceeds two hours")
    errors.extend(_resource_errors(evidence, memory_gb=4))
    storage = evidence.get("storage_after") or {}
    if _finite_number(storage.get("free_gb")) is None or float(storage["free_gb"]) < 1:
        errors.append("backup post-cleanup storage evidence is insufficient")
    return sorted(set(errors))


def _compact_run(record: dict[str, Any]) -> dict[str, Any]:
    report = record.get("report") or {}
    resource = report.get("resource_usage") or {}
    return {
        "run_id": record.get("run_id"),
        "stage": record.get("stage"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "cloud_run_execution": record.get("cloud_run_execution"),
        "schedule_policy_version": record.get("schedule_policy_version"),
        "pipeline_image": record.get("pipeline_image"),
        "elapsed_seconds": report.get("elapsed_seconds"),
        "manifest_sha256": report.get("candidate_manifest_sha256"),
        "memory_peak_ratio": resource.get("memory_peak_ratio"),
    }


def _final_site_lineage(
    rows: list[dict[str, Any]],
    *,
    snapshot_at: datetime,
    not_before: datetime,
) -> tuple[datetime, str] | None:
    """Return the last committed shadow site lineage captured by a backup.

    ETF is normally the final publisher, but an exact corrective full can run
    later and intentionally become the authority that the next-morning backup
    snapshots.  Binding the backup to the ETF hash unconditionally would then
    reject the correct final site.  The lineage therefore comes from the raw
    session rows rather than the deadline-filtered stage selection.  It may not
    predate the selected ETF publisher, and its upper bound is the lease-held
    pointer snapshot rather than the backup invocation time.  A late corrective
    full can therefore supply the bytes that the backup actually captured while
    its deadline error still makes the session invalid.
    """
    candidates: list[tuple[datetime, str]] = []
    for record in rows:
        report = record.get("report") or {}
        finished = parse_datetime(record.get("finished_at"))
        started = parse_datetime(record.get("started_at"))
        manifest_sha256 = str(report.get("candidate_manifest_sha256") or "")
        authority_manifest_sha256 = str(report.get("authority_manifest_sha256") or "")
        if (
            record.get("stage") not in SITE_WRITER_STAGES
            or record.get("malformed")
            or record.get("column_mismatches")
            or record.get("status") != "success"
            or report.get("status") != "success"
            or not record.get("database_promoted")
            or not report.get("database_promoted")
            or not record.get("site_promoted")
            or not report.get("site_promoted")
            or record.get("publish_target") != "shadow"
            or report.get("publish_target") != "shadow"
            or report.get("authority_commit_status") != "committed"
            or report.get("cloudflare_rollback")
            or started is None
            or finished is None
            or started > finished
            or finished < not_before
            or finished > snapshot_at
            or not SHA256_RE.fullmatch(manifest_sha256)
            or authority_manifest_sha256 != manifest_sha256
        ):
            continue
        candidates.append((finished, manifest_sha256))
    return max(candidates, key=lambda item: item[0]) if candidates else None


def _terminal_token(terminal: dict[str, Any]) -> str:
    return str(terminal.get("key") or terminal.get("operation") or "<unknown-terminal>")


def _mapped_terminal_session(
    terminal: dict[str, Any],
    *,
    official_sessions: list[str],
    calendar_rows: list[dict[str, Any]] | None = None,
) -> str | None:
    event_id = str(terminal.get("event_id") or "")
    mode = WRITER_EVENT_TARGET_MODE.get(event_id)
    scheduled = _strict_date(terminal.get("scheduled_date"))
    if mode is None or scheduled is None:
        return None
    official = sorted(
        value for value in {_strict_date(item) for item in official_sessions} if value
    )
    if mode == "same-day":
        if scheduled in official:
            return scheduled
        # A known historical holiday launch is attributable to the preceding
        # authority, but never earns success credit. The caller invalidates
        # that session. Missing year/calendar evidence must remain unmappable.
        if calendar_rows is None:
            return None
        status = official_market_session(date.fromisoformat(scheduled), calendar_rows)
        if status.get("is_trading_day"):
            return None
        candidates = [value for value in official if value < scheduled]
        return candidates[-1] if candidates else None
    if mode == "latest-official-on-or-before":
        candidates = [value for value in official if value <= scheduled]
        return candidates[-1] if candidates else None
    candidates = [value for value in official if value < scheduled]
    return candidates[-1] if candidates else None


def _audit_writer_terminal_health(
    *,
    runs: list[dict[str, Any]],
    dispatch_terminals: list[dict[str, Any]],
    official_sessions: list[str],
    shadow_url: str,
    now: datetime,
    mapping_official_sessions: list[str] | None = None,
    calendar_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bind every in-scope Cloud Run writer journal to exactly one LRO.

    Core slot selection is intentionally separate.  This audit also covers
    maintenance and weekend writers so a failed/OOM/reset attempt invalidates
    the official session it targets, while a clean Saturday full can preserve
    site lineage without replacing Friday's required weekday full slot or
    inheriting Friday's completion deadline.
    """

    official = sorted(
        value for value in {_strict_date(item) for item in official_sessions} if value
    )
    lower_bound = max(
        SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
        official[0] if official else SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION,
    )
    global_errors: list[str] = []
    session_errors: dict[str, list[str]] = {session: [] for session in official}
    healthy_run_ids: set[str] = set()
    terminal_run_ids: dict[str, str] = {}
    run_contract_errors: dict[str, list[str]] = {}

    def add_error(message: str, *, session: str | None = None) -> None:
        if session in session_errors:
            session_errors[session].append(message)
        else:
            global_errors.append(message)

    scoped_runs: list[dict[str, Any]] = []
    for record in runs:
        if str(record.get("stage") or "") not in WRITER_STAGES:
            continue
        target = _strict_date(record.get("target"))
        if target is not None and target < lower_bound:
            continue
        if record.get("malformed") or record.get("column_mismatches"):
            global_errors.append(
                f"writer {record.get('run_id')} journal conflicts with its durable pipeline row"
            )
            continue
        if target is None:
            observed = parse_datetime(record.get("started_at")) or parse_datetime(
                record.get("finished_at")
            )
            if observed is not None and observed.astimezone(TAIPEI).date().isoformat() < lower_bound:
                continue
            global_errors.append(
                f"writer {record.get('run_id')} has a malformed or unmappable target"
            )
            continue
        # Keep a parseable but non-official target until the one-to-one
        # terminal binding is evaluated below.  Older backfill journals used
        # their completion day as a fallback, so 02:30 runs could name the
        # not-yet-closed session and cross-midnight 23:30 runs could name a
        # weekend.  A matching immutable terminal lets us safely invalidate
        # the terminal's mapped official session without turning one old
        # append-only failure into a permanent global error for every future
        # session.  An unbound record still becomes global below.
        if record.get("target_malformed"):
            global_errors.append(
                f"writer {record.get('run_id')} has a malformed declared target"
            )
            continue
        if not record.get("_journal_key"):
            add_error(
                f"writer {record.get('run_id')} has no immutable writer-attempt journal",
                session=target,
            )
            continue
        journal_policy_ok = (
            record.get("schedule_policy") == SCHEDULE_POLICY
            and type(record.get("schedule_policy_version")) is int
            and record.get("schedule_policy_version") == SCHEDULE_POLICY_VERSION
            and record.get("schedule_policy_effective_official_session")
            == SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
            and WRITER_SCHEDULE_POLICY == SCHEDULE_POLICY
            and WRITER_SCHEDULE_POLICY_VERSION == SCHEDULE_POLICY_VERSION
            and WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
            == SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
        )
        run_id = str(record.get("run_id") or "")
        contract_errors: list[str] = []
        if not journal_policy_ok:
            contract_errors.append("writer has no current schedule-policy binding")
        if not isinstance(record.get("pipeline_image"), str) or not (
            PIPELINE_IMAGE_RE.fullmatch(str(record.get("pipeline_image") or ""))
        ):
            contract_errors.append("writer has no immutable pipeline-image binding")
        if contract_errors:
            run_contract_errors[run_id] = contract_errors
            for message in contract_errors:
                add_error(f"writer {run_id}: {message}", session=target)
        scoped_runs.append(record)

    scoped_terminals: list[tuple[dict[str, Any], str]] = []
    for terminal in dispatch_terminals:
        if str(terminal.get("stage") or "") not in WRITER_STAGES:
            continue
        if terminal.get("policy_scope") is not True:
            continue
        scheduled_date = _strict_date(terminal.get("scheduled_date"))
        # Every recognized event maps on or before its scheduled day. Old
        # terminal objects remain readable, but need no calendar-year probe
        # once their scheduled day is before the observation window.
        if scheduled_date is not None and scheduled_date < lower_bound:
            continue
        mapped = _mapped_terminal_session(
            terminal,
            official_sessions=mapping_official_sessions or official,
            calendar_rows=calendar_rows,
        )
        if mapped is not None and mapped < lower_bound:
            continue
        if mapped is None:
            if scheduled_date is not None and scheduled_date < lower_bound:
                continue
            global_errors.append(
                f"dispatch {_terminal_token(terminal)} cannot map to an official target session"
            )
            continue
        scoped_terminals.append((terminal, mapped))

    runs_by_execution: dict[str, list[dict[str, Any]]] = {}
    for record in scoped_runs:
        execution = str(record.get("cloud_run_execution") or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", execution):
            global_errors.append(
                f"writer {record.get('run_id')} has no valid Cloud Run execution binding"
            )
            continue
        runs_by_execution.setdefault(execution, []).append(record)
    for execution, matches in runs_by_execution.items():
        if len(matches) != 1:
            global_errors.append(
                f"Cloud Run execution {execution} is bound to multiple writer journals"
            )

    terminals_by_execution: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for terminal, mapped in scoped_terminals:
        execution = terminal.get("execution")
        if isinstance(execution, str) and execution:
            terminals_by_execution.setdefault(execution, []).append((terminal, mapped))

    for terminal, mapped in scoped_terminals:
        token = _terminal_token(terminal)
        terminal_errors: list[str] = []
        if (
            WRITER_EVENT_TARGET_MODE.get(str(terminal.get("event_id") or "")) == "same-day"
            and terminal.get("scheduled_date") != mapped
        ):
            terminal_errors.append("core market writer was dispatched on an official non-trading day")
        terminal_errors.extend(str(value) for value in terminal.get("intrinsic_errors") or [])
        if terminal.get("creditable") is not True:
            terminal_errors.append("terminal has no creditable Execution lifecycle")
        if terminal.get("status") != "success":
            terminal_errors.append("Cloud Run operation was not terminal-success")
        execution = terminal.get("execution")
        matches = runs_by_execution.get(str(execution), []) if execution else []
        if len(matches) != 1:
            terminal_errors.append("terminal is not bound to exactly one writer journal")
        else:
            record = matches[0]
            run_id = str(record.get("run_id") or "")
            target = str(record.get("target") or "")
            terminal_errors.extend(run_contract_errors.get(run_id) or [])
            if target != mapped:
                terminal_errors.append(
                    f"writer target {target} conflicts with mapped session {mapped}"
                )
            if record.get("stage") != terminal.get("stage"):
                global_errors.append(
                    f"writer {run_id} stage differs from {token} terminal stage"
                )
                terminal_errors.append("terminal stage differs from its writer journal")
            for field in (
                "schedule_policy",
                "schedule_policy_version",
                "schedule_policy_effective_official_session",
                "pipeline_image",
            ):
                if record.get(field) != terminal.get(field):
                    terminal_errors.append(
                        f"terminal {field} differs from its writer journal"
                    )
            try:
                scheduled = _canonical_utc_datetime(
                    terminal.get("scheduled_at"), label=f"dispatch {token} scheduled_at"
                )
                created = _canonical_utc_datetime(
                    terminal.get("create_time"), label=f"dispatch {token} create_time"
                )
                started = _canonical_utc_datetime(
                    terminal.get("start_time"), label=f"dispatch {token} start_time"
                )
                writer_started = _canonical_utc_datetime(
                    record.get("started_at"), label=f"writer {run_id} started_at"
                )
                writer_finished = _canonical_utc_datetime(
                    record.get("finished_at"), label=f"writer {run_id} finished_at"
                )
                journal_recorded = _canonical_utc_datetime(
                    record.get("recorded_at"), label=f"writer {run_id} recorded_at"
                )
                completed = _canonical_utc_datetime(
                    terminal.get("completion_time"),
                    label=f"dispatch {token} completion_time",
                )
                observed = _canonical_utc_datetime(
                    terminal.get("observed_at"), label=f"dispatch {token} observed_at"
                )
            except AuthorityError as exc:
                terminal_errors.append(str(exc))
            else:
                if (
                    not scheduled
                    <= created
                    <= started
                    <= writer_started
                    <= writer_finished
                    <= journal_recorded
                    <= completed
                    <= observed
                    <= now
                ):
                    terminal_errors.append(
                        "scheduled/Execution/writer/journal timestamps are not totally ordered"
                    )
            terminal_errors.extend(
                _run_errors(
                    record,
                    session=target,
                    shadow_url=shadow_url,
                    now=now,
                    apply_deadline=str(terminal.get("event_id") or "")
                    in REQUIRED_DISPATCH_EVENTS,
                )
            )
            if not terminal_errors and target == mapped:
                healthy_run_ids.add(run_id)
                terminal_run_ids[token] = run_id
        for message in terminal_errors:
            add_error(f"dispatch {token}: {message}", session=mapped)

    for record in scoped_runs:
        execution = str(record.get("cloud_run_execution") or "")
        matches = terminals_by_execution.get(execution) or []
        if len(matches) != 1:
            add_error(
                f"writer {record.get('run_id')} is not bound to exactly one dispatch terminal",
                session=str(record.get("target") or ""),
            )

    return {
        "global_errors": sorted(set(global_errors)),
        "session_errors": {
            session: sorted(set(values)) for session, values in session_errors.items()
        },
        "healthy_run_ids": healthy_run_ids,
        "terminal_run_ids": terminal_run_ids,
    }


def evaluate_session(
    session: str,
    *,
    runs: list[dict[str, Any]],
    dispatch_terminals: list[dict[str, Any]] | None = None,
    backups: list[dict[str, Any]],
    coverage: dict[str, int],
    shadow_url: str,
    now: datetime,
    terminal_health: dict[str, Any] | None = None,
    official_sessions: list[str] | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    rows = [record for record in runs if record.get("target") == session]
    enforce_dispatch = dispatch_terminals is not None
    if enforce_dispatch and terminal_health is None:
        terminal_health = _audit_writer_terminal_health(
            runs=runs,
            dispatch_terminals=dispatch_terminals or [],
            official_sessions=official_sessions or [session],
            shadow_url=shadow_url,
            now=now,
        )
    if terminal_health is not None:
        errors.extend(str(value) for value in terminal_health.get("global_errors") or [])
        errors.extend(
            str(value)
            for value in (terminal_health.get("session_errors") or {}).get(session, [])
        )
    session_terminals = [
        terminal
        for terminal in dispatch_terminals or []
        if terminal.get("scheduled_date") == session
        and terminal.get("event_id") in REQUIRED_DISPATCH_EVENTS
    ]
    terminals_by_event: dict[str, list[dict[str, Any]]] = {}
    for terminal in session_terminals:
        event_id = str(terminal.get("event_id") or "")
        terminals_by_event.setdefault(event_id, []).append(terminal)
        terminal_errors = _dispatch_terminal_errors(
            terminal,
            session=session,
            now=now,
        )
        errors.extend(
            f"dispatch {event_id} attempt {terminal.get('attempt')}: {value}"
            for value in terminal_errors
        )
    if enforce_dispatch:
        for event_id in REQUIRED_DISPATCH_EVENTS:
            terminals = terminals_by_event.get(event_id) or []
            if not terminals:
                errors.append(f"missing terminal Cloud Run evidence for {event_id}")
            elif sum(
                terminal.get("status") == "success"
                and terminal.get("creditable") is True
                for terminal in terminals
            ) != 1:
                errors.append(f"{event_id} does not have exactly one terminal-success operation")

    bad_attempts: list[dict[str, Any]] = []
    selected: dict[str, dict[str, Any]] = {}
    if enforce_dispatch:
        runs_by_execution: dict[str, list[dict[str, Any]]] = {}
        for record in runs:
            execution = str(record.get("cloud_run_execution") or "")
            if execution:
                runs_by_execution.setdefault(execution, []).append(record)
        healthy_run_ids = set((terminal_health or {}).get("healthy_run_ids") or set())
        for terminal in session_terminals:
            stage = str(terminal.get("stage") or "")
            execution = str(terminal.get("execution") or "")
            matching_runs = runs_by_execution.get(execution) or []
            if len(matching_runs) != 1:
                errors.append(
                    f"dispatch {terminal.get('event_id')} terminal is not bound to exactly one writer journal"
                )
                continue
            record = matching_runs[0]
            run_errors = _run_errors(
                record,
                session=session,
                shadow_url=shadow_url,
                now=now,
                apply_deadline=True,
            )
            if (
                terminal.get("stage") != record.get("stage")
                or terminal.get("status") != "success"
                or terminal.get("creditable") is not True
            ):
                run_errors.append(
                    "writer does not match a creditable terminal-success core operation"
                )
            if str(record.get("run_id") or "") not in healthy_run_ids:
                run_errors.append("writer failed the global terminal/journal health audit")
            if run_errors:
                bad_attempts.append(
                    {
                        "run_id": record.get("run_id"),
                        "stage": stage,
                        "errors": sorted(set(run_errors)),
                    }
                )
                errors.extend(
                    f"{stage} {record.get('run_id')}: {value}"
                    for value in run_errors
                )
                continue
            finished = parse_datetime(record.get("finished_at"))
            if finished and (
                stage not in selected
                or finished > parse_datetime(selected[stage].get("finished_at"))
            ):
                selected[stage] = record
    else:
        # Diagnostic compatibility for narrowly scoped unit callers.  The
        # production collector always supplies immutable dispatch evidence.
        for record in rows:
            stage = str(record.get("stage") or "")
            if stage not in WRITER_STAGES:
                continue
            run_errors = _run_errors(
                record, session=session, shadow_url=shadow_url, now=now
            )
            if run_errors:
                bad_attempts.append(
                    {"run_id": record.get("run_id"), "stage": stage, "errors": run_errors}
                )
                errors.extend(
                    f"{stage} {record.get('run_id')}: {value}" for value in run_errors
                )
            elif stage in STAGE_POLICY:
                finished = parse_datetime(record.get("finished_at"))
                if finished and (
                    stage not in selected
                    or finished > parse_datetime(selected[stage].get("finished_at"))
                ):
                    selected[stage] = record
    for stage in STAGE_POLICY:
        if stage not in selected:
            errors.append(f"missing clean {stage} run")
    if int(coverage.get(session) or 0) < 1800:
        errors.append("current authority has fewer than 1,800 valid target K-lines")

    matching_backups: list[tuple[datetime, dict[str, Any], list[str]]] = []
    etf = selected.get("etf")
    etf_finished = parse_datetime(etf.get("finished_at")) if etf else None
    if etf and etf_finished:
        for evidence in backups:
            if evidence.get("authority_target_date") != session:
                continue
            backup_started_at = parse_datetime(evidence.get("backup_started_at"))
            if backup_started_at is None:
                continue
            if "authority_snapshot_at" in evidence:
                snapshot_at = parse_datetime(evidence.get("authority_snapshot_at"))
                if snapshot_at is None:
                    continue
            else:
                # Legacy immutable backups predate the lease-held snapshot
                # field.  Retain their original conservative invocation-time
                # cutoff; every newly created backup declares the stronger
                # authority-specific timestamp.
                snapshot_at = backup_started_at
            final_site = _final_site_lineage(
                rows,
                snapshot_at=snapshot_at,
                not_before=etf_finished,
            )
            if final_site is None:
                continue
            final_site_finished, site_hash = final_site
            backup_errors = _backup_errors(
                evidence,
                session=session,
                etf_finished=final_site_finished,
                site_manifest_sha256=site_hash,
                now=now,
            )
            verified = parse_datetime(evidence.get("verified_at"))
            if verified:
                matching_backups.append((verified, evidence, backup_errors))
    valid_backups = [row for row in matching_backups if not row[2]]
    backup: dict[str, Any] | None = None
    if valid_backups:
        backup = max(valid_backups, key=lambda row: row[0])[1]
    else:
        errors.append("no valid next-morning isolated GCS round-trip backup")
        for _, evidence, backup_errors in matching_backups:
            errors.extend(f"backup {evidence.get('backup_release')}: {value}" for value in backup_errors)
    return {
        "session": session,
        "status": "valid" if not errors else "invalid",
        "target_kline_stocks": int(coverage.get(session) or 0),
        "runs": {stage: _compact_run(record) for stage, record in selected.items()},
        "bad_attempts": bad_attempts,
        "dispatch_terminals": [
            {
                "event_id": terminal.get("event_id"),
                "attempt": terminal.get("attempt"),
                "operation": terminal.get("operation"),
                "execution": terminal.get("execution"),
                "status": terminal.get("status"),
                "schedule_policy": terminal.get("schedule_policy"),
                "schedule_policy_version": terminal.get("schedule_policy_version"),
                "pipeline_image": terminal.get("pipeline_image"),
                "completion_time": terminal.get("completion_time"),
                "generation": terminal.get("generation"),
            }
            for terminal in sorted(
                session_terminals,
                key=lambda row: (
                    str(row.get("scheduled_at") or ""),
                    int(row.get("attempt") or 0),
                ),
            )
        ],
        "backup": {
            "backup_release": backup.get("backup_release"),
            "verified_at": backup.get("verified_at"),
            "authority_release_id": backup.get("authority_release_id"),
        }
        if backup
        else None,
        "errors": sorted(set(errors)),
    }


def _calendar(store: ObjectStore, path: Path, *, now: datetime) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    generation = 0
    try:
        cached, generation = store.read_json(CALENDAR_KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
    except FileNotFoundError:
        pass
    rows, evidence = load_official_calendar(path, now=now)
    payload = json.loads(path.read_text(encoding="utf-8"))
    try:
        store.write_json(CALENDAR_KEY, payload, if_generation_match=generation)
    except GenerationConflict as exc:
        raise AuthorityError("official calendar generation changed during acceptance") from exc
    return rows, evidence


def _commit_report(store: ObjectStore, report: dict[str, Any]) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    history_key = f"{HISTORY_PREFIX}/{stamp}.json"
    history_generation = store.write_json(history_key, report, if_generation_match=0)
    try:
        try:
            _, current_generation = store.read_json(CURRENT_REPORT_KEY)
        except FileNotFoundError:
            current_generation = 0
        store.write_json(CURRENT_REPORT_KEY, report, if_generation_match=current_generation)
    except Exception:
        with contextlib.suppress(Exception):
            store.delete(history_key, if_generation_match=history_generation)
        raise


def collect(
    args: argparse.Namespace,
    store: ObjectStore,
    *,
    assume_lease: bool = False,
) -> dict[str, Any]:
    now = parse_datetime(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        raise AuthorityError("--now is not a valid timezone-aware datetime")
    started = monotonic_time.monotonic()
    owner = os.getenv("CLOUD_RUN_EXECUTION", "local-acceptance") + ":acceptance"
    lease = contextlib.nullcontext() if assume_lease else writer_lease(
        store, owner=owner, ttl_seconds=3600
    )
    with lease:
        pointer, pointer_generation = store.read_json(POINTER_KEY)
        validate_pointer(pointer)
        root = args.root.resolve()
        if root.exists():
            for child in root.iterdir():
                if child.name == "lost+found":
                    continue
                shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
        else:
            root.mkdir(parents=True)
        try:
            materialize_authority(store, pointer, root)
            validate_ephemeral_root(root)
            calendar_rows, calendar_evidence = _calendar(
                store, root / "state" / "twse-holiday-calendar.json", now=now
            )
            mapping_sessions = expected_market_sessions(
                calendar_rows, now=now, count=max(args.required_sessions + 15, 20) + 1
            )
            # The extra predecessor is mapping context, not another credited
            # observation day. Otherwise the first 02:30 terminal in each
            # rolling window globally poisons all later sessions forever.
            sessions = mapping_sessions[1:]
            runs = _merge_writer_runs(
                load_pipeline_runs(root / "state" / "ops.db", since=now - timedelta(days=120)),
                _load_writer_attempts(store),
            )
            dispatch_terminals = _load_dispatch_terminals(store, now=now)
            backups = _load_backups(store)
            try:
                latest_raw, latest_generation = store.read_bytes(LATEST_EVIDENCE_KEY)
                latest_payload = json.loads(latest_raw.decode("utf-8"))
            except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
                latest_raw, latest_generation, latest_payload = b"", 0, None
            coverage = load_authority_session_counts(
                root / "db" / "current" / "chip_strategy.db", sessions
            )
            terminal_health = _audit_writer_terminal_health(
                runs=runs,
                dispatch_terminals=dispatch_terminals,
                official_sessions=sessions,
                shadow_url=args.shadow_url,
                now=now,
                mapping_official_sessions=mapping_sessions,
                calendar_rows=calendar_rows,
            )
            results = [
                evaluate_session(
                    session,
                    runs=runs,
                    dispatch_terminals=dispatch_terminals,
                    backups=backups,
                    coverage=coverage,
                    shadow_url=args.shadow_url,
                    now=now,
                    terminal_health=terminal_health,
                    official_sessions=sessions,
                )
                for session in sessions
            ]
            valid_suffix: list[dict[str, Any]] = []
            for result in reversed(results):
                if result["status"] != "valid":
                    break
                valid_suffix.append(result)
            valid_suffix.reverse()
            prospective = valid_suffix[-args.required_sessions :]
            maintenance = {
                stage: [
                    _compact_run(record)
                    for record in runs
                    if record.get("stage") == stage
                    and record.get("target") in {row["session"] for row in prospective}
                    and record.get("run_id") in terminal_health["healthy_run_ids"]
                    and not _run_errors(
                        record,
                        session=str(record.get("target")),
                        shadow_url=args.shadow_url,
                        now=now,
                    )
                ]
                for stage in MAINTENANCE_STAGES
            }
            errors: list[str] = list(terminal_health["global_errors"])
            if len(valid_suffix) >= args.required_sessions:
                for stage, rows in maintenance.items():
                    if not rows:
                        errors.append(f"no clean {stage} run in the prospective five-session suffix")
            expected_latest = sessions[-1]
            if pointer.get("expected_session") != expected_latest:
                errors.append("current GCS authority target is not the latest official session")
            manifest = root / "site" / "current" / "static-api" / "_manifest.json"
            if sha256_file(manifest) != pointer["manifest_sha256"]:
                errors.append("current local site manifest differs from the GCS pointer")
            latest_backup = next(
                (
                    row
                    for row in backups
                    if row.get("authority_release_id") == pointer["release_id"]
                    and canonical_json({k: v for k, v in row.items() if not k.startswith("_")})
                    == latest_raw
                    and (row.get("_commit") or {}).get("latest_generation")
                    == latest_generation
                    and latest_payload
                    == {k: v for k, v in row.items() if not k.startswith("_")}
                ),
                None,
            )
            if latest_backup is None:
                errors.append("current GCS authority has no exact isolated GCS backup")
            else:
                latest_backup_errors = _backup_errors(
                    latest_backup,
                    session=expected_latest,
                    etf_finished=parse_datetime(latest_backup.get("backup_started_at"))
                    or now - timedelta(seconds=1),
                    site_manifest_sha256=pointer["manifest_sha256"],
                    now=now,
                    authority_release_id=pointer["release_id"],
                    authority_pointer_generation=pointer_generation,
                    authority_pointer_sha256=hashlib.sha256(canonical_json(pointer)).hexdigest(),
                    authority_database_sha256=sha256_file(
                        root / "db" / "current" / "chip_strategy.db"
                    ),
                )
                if latest_backup_errors:
                    errors.extend(
                        f"current backup: {value}" for value in latest_backup_errors
                    )

            remote: dict[str, Any] | None = None
            browser: dict[str, Any] | None = None
            ready_candidate = len(valid_suffix) >= args.required_sessions and not errors
            if ready_candidate:
                remote = oci_pipeline.smoke_pages(
                    args.shadow_url,
                    expected_session=expected_latest,
                    expected_manifest_sha256=pointer["manifest_sha256"],
                    deployment_kind=pointer["site_deployment_kind"],
                )
                env, _ = oci_pipeline.build_runtime_environments(
                    root / "db" / "current" / "chip_strategy.db"
                )
                browser = oci_pipeline.browser_smoke_pages(args.shadow_url, process_env=env)
                if not remote.get("ok") or remote.get("manifest_sha256") != pointer["manifest_sha256"]:
                    errors.append("current remote shadow manifest/HTTP contract failed")
                if not browser.get("ok") or int(browser.get("chart_canvas_count") or 0) < 1:
                    errors.append("current remote Chromium contract failed")
            status = "ready" if ready_candidate and not errors else "collecting"
            newest_result = results[-1]
            latest_deadline = _deadline(expected_latest, "etf") + timedelta(hours=13)
            if newest_result["status"] == "invalid" and now.astimezone(TAIPEI) > latest_deadline:
                status = "invalid"
                errors.extend(newest_result["errors"])
            report = {
                "schema_version": 1,
                "platform": "gcp-cloud-run",
                "generated_at": utc_now(),
                "status": status,
                "required_sessions": args.required_sessions,
                "valid_consecutive_sessions": len(valid_suffix),
                "expected_latest_session": expected_latest,
                "calendar": calendar_evidence,
                "authority": {
                    "release_id": pointer["release_id"],
                    "pointer_generation": pointer_generation,
                    "pointer_sha256": hashlib.sha256(canonical_json(pointer)).hexdigest(),
                    "target": pointer.get("expected_session"),
                    "manifest_sha256": pointer["manifest_sha256"],
                    "latest_backup": latest_backup.get("backup_release") if latest_backup else None,
                },
                "sessions": results,
                "accepted_suffix": [row["session"] for row in prospective],
                "maintenance": maintenance,
                "remote": remote,
                "browser": browser,
                "elapsed_seconds": round(monotonic_time.monotonic() - started, 3),
                "errors": sorted(set(errors)),
            }
            current_after, generation_after = store.read_json(POINTER_KEY)
            if generation_after != pointer_generation or canonical_json(current_after) != canonical_json(pointer):
                raise AuthorityError("authority pointer changed during acceptance")
            _commit_report(store, report)
            return report
        finally:
            for child in list(root.iterdir()) if root.exists() else []:
                if child.name == "lost+found":
                    continue
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() and not child.is_symlink() else child.unlink(missing_ok=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GCP Cloud Run five-session shadow gate")
    parser.add_argument("mode", nargs="?", choices=("collect", "require-ready"), default="collect")
    parser.add_argument("--bucket", default=os.getenv("TWN_STOCK_GCS_BUCKET"), required=not os.getenv("TWN_STOCK_GCS_BUCKET"))
    parser.add_argument("--root", type=Path, default=Path(os.getenv("TWN_STOCK_GCP_WORK_ROOT", "/workspace")))
    parser.add_argument("--required-sessions", type=int, default=5)
    parser.add_argument("--shadow-url", default=os.getenv("CLOUDFLARE_SHADOW_URL", "https://gcp-shadow.twn-stock-market-analysis.pages.dev"))
    parser.add_argument("--now", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 5 <= args.required_sessions <= 20:
        parser.error("required sessions must be between 5 and 20")
    parsed = urlsplit(args.shadow_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        parser.error("shadow URL must be an HTTPS origin")
    args.shadow_url = args.shadow_url.rstrip("/")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = collect(args, GCSObjectStore(args.bucket))
    except Exception as exc:
        print(json.dumps({"status": "invalid", "errors": [str(exc)[:2000]]}, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.mode == "require-ready":
        return 0 if report.get("status") == "ready" else 1
    return 2 if report.get("status") == "invalid" else 0


if __name__ == "__main__":
    raise SystemExit(main())
