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
from scripts.ops.gcp_pipeline import (
    POINTER_KEY,
    AuthorityError,
    GCSObjectStore,
    GenerationConflict,
    ObjectStore,
    WRITER_ATTEMPT_PREFIX,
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
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LEGACY_WHOLE_SECOND_UTC_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)
STAGE_POLICY = {
    "market-close": {"deadline": time(14, 30), "site": True, "memory_gb": 4},
    "mainforce": {"deadline": time(17, 5), "site": False, "memory_gb": 4},
    "full": {"deadline": time(19, 15), "site": True, "memory_gb": 8},
    "etf": {"deadline": time(23, 5), "site": True, "memory_gb": 4},
}
SITE_WRITER_STAGES = frozenset(
    stage for stage, policy in STAGE_POLICY.items() if policy["site"]
)
WRITER_STAGES = frozenset(
    {"market-close", "mainforce", "full", "etf", "kline-backfill", "mainforce-backfill"}
)
MAINTENANCE_STAGES = frozenset({"kline-backfill", "mainforce-backfill"})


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
    for key, _generation in store.list_objects(f"{WRITER_ATTEMPT_PREFIX}/"):
        if not re.fullmatch(
            rf"{re.escape(WRITER_ATTEMPT_PREFIX)}/[A-Za-z0-9._-]{{1,200}}\.json",
            key,
        ):
            raise AuthorityError(f"unexpected object in writer-attempt namespace: {key}")
        payload, _ = store.read_json(key)
        report = payload.get("record") if isinstance(payload, dict) else None
        if payload.get("schema_version") != 1 or not isinstance(report, dict):
            raise AuthorityError(f"writer-attempt evidence is malformed: {key}")
        normalized = _normalize_attempt_report(report)
        if not normalized["run_id"] or not key.endswith(f"/{normalized['run_id']}.json"):
            raise AuthorityError(f"writer-attempt key does not match its run ID: {key}")
        attempts.append(normalized)
    return attempts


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


def _resource_errors(report: dict[str, Any], *, memory_gb: float) -> list[str]:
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
        if resource.get("memory_peak_semantics") != (
            "parent_maxrss_plus_max_waited_child_maxrss_upper_bound"
        ):
            errors.append("Cloud Run maxRSS fallback semantics are missing")
        if (
            self_peak is None
            or self_peak <= 0
            or child_peak is None
            or child_peak < 0
            or peak is None
            or abs((self_peak + child_peak) - peak) > 1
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
    if stage in STAGE_POLICY and finished is not None and finished.astimezone(TAIPEI) > _deadline(
        session, stage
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
    errors.extend(_resource_errors(report, memory_gb=expected_memory))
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


def evaluate_session(
    session: str,
    *,
    runs: list[dict[str, Any]],
    backups: list[dict[str, Any]],
    coverage: dict[str, int],
    shadow_url: str,
    now: datetime,
) -> dict[str, Any]:
    errors: list[str] = []
    rows = [record for record in runs if record.get("target") == session]
    bad_attempts: list[dict[str, Any]] = []
    selected: dict[str, dict[str, Any]] = {}
    for record in rows:
        stage = str(record.get("stage") or "")
        if stage not in WRITER_STAGES:
            continue
        run_errors = _run_errors(record, session=session, shadow_url=shadow_url, now=now)
        if run_errors:
            bad_attempts.append({"run_id": record.get("run_id"), "stage": stage, "errors": run_errors})
            errors.extend(f"{stage} {record.get('run_id')}: {value}" for value in run_errors)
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
            sessions = expected_market_sessions(
                calendar_rows, now=now, count=max(args.required_sessions + 15, 20)
            )
            runs = _merge_writer_runs(
                load_pipeline_runs(root / "state" / "ops.db", since=now - timedelta(days=120)),
                _load_writer_attempts(store),
            )
            backups = _load_backups(store)
            try:
                latest_raw, latest_generation = store.read_bytes(LATEST_EVIDENCE_KEY)
                latest_payload = json.loads(latest_raw.decode("utf-8"))
            except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
                latest_raw, latest_generation, latest_payload = b"", 0, None
            coverage = load_authority_session_counts(
                root / "db" / "current" / "chip_strategy.db", sessions
            )
            results = [
                evaluate_session(
                    session,
                    runs=runs,
                    backups=backups,
                    coverage=coverage,
                    shadow_url=args.shadow_url,
                    now=now,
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
                    and not _run_errors(
                        record,
                        session=str(record.get("target")),
                        shadow_url=args.shadow_url,
                        now=now,
                    )
                ]
                for stage in MAINTENANCE_STAGES
            }
            errors: list[str] = []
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
