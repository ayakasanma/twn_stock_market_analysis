#!/usr/bin/env python3
"""Build the fail-closed five-session Oracle shadow acceptance report.

The report is reconstructed from read-only pipeline and authority databases,
the official TWSE holiday calendar, and per-backup isolated-restore evidence.
It never changes either SQLite or Pages authority.
"""
from __future__ import annotations

import argparse
import bisect
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.scheduled_refresh import (  # noqa: E402
    TWSE_HOLIDAY_SCHEDULE_URL,
    TWSE_RWD_HOLIDAY_SCHEDULE_URL,
    market_session_from_calendar_rows,
    normalize_twse_rwd_holiday_rows,
)
from scripts.ops.oci_pipeline import (  # noqa: E402
    EXPECTED_STRATEGY_FAMILY_IDS,
    exclusive_lock,
    smoke_pages,
    validate_data_root,
    validate_site_directory,
)
from scripts.ops.oci_bootstrap_contract import validate_database_manifest_contract  # noqa: E402


TAIPEI = ZoneInfo("Asia/Taipei")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GIB = 1024**3
STAGE_POLICY = {
    "market-close": {"deadline": time(14, 30), "kind": "kline", "site": True},
    "mainforce": {"deadline": time(17, 5), "kind": None, "site": False},
    "full": {"deadline": time(19, 15), "kind": "full", "site": True},
    "etf": {"deadline": time(23, 5), "kind": "etf", "site": True},
}
WRITER_STAGES = frozenset(
    {"market-close", "mainforce", "full", "etf", "kline-backfill", "mainforce-backfill"}
)
MAINTENANCE_STAGES = frozenset({"kline-backfill", "mainforce-backfill"})
MAX_RUNNING_SECONDS = 6 * 60 * 60


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def sqlite_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file() or path.is_symlink():
        raise RuntimeError(f"read-only SQLite authority is missing or unsafe: {path}")
    uri = f"file:{quote(path.resolve().as_posix(), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only=ON")
    if int(connection.execute("PRAGMA query_only").fetchone()[0]) != 1:
        connection.close()
        raise RuntimeError(f"SQLite query_only could not be enabled: {path}")
    return connection


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _calendar_payload(rows: Any, *, required_year: int) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("TWSE holiday calendar is not a JSON object list")
    if not rows:
        raise RuntimeError("TWSE holiday calendar is empty")
    years = set()
    for row in rows:
        raw = str(row.get("Date") or "").strip()
        if len(raw) == 7 and raw.isdigit():
            years.add(int(raw[:3]) + 1911)
    if required_year not in years:
        raise RuntimeError(f"TWSE holiday calendar does not cover {required_year}")
    return rows


def _calendar_years(rows: list[dict[str, Any]]) -> set[int]:
    years: set[int] = set()
    for row in rows:
        raw = str(row.get("Date") or "").strip()
        if len(raw) == 7 and raw.isdigit():
            years.add(int(raw[:3]) + 1911)
    return years


def _fetch_rwd_calendar_year(year: int, *, timeout: int) -> list[dict[str, Any]]:
    url = f"{TWSE_RWD_HOLIDAY_SCHEDULE_URL}?date={int(year):04d}0101&response=json"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "twn-stock-oci-shadow-acceptance/1"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        rows = normalize_twse_rwd_holiday_rows(_loads_strict_json(response.read().decode("utf-8")))
    return _calendar_payload(rows, required_year=int(year))


def load_official_calendar(
    cache_path: Path,
    *,
    now: datetime,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    local_now = now.astimezone(TAIPEI)
    required_year = local_now.year
    fetch_error: str | None = None
    try:
        source_name = "twse_openapi"
        try:
            request = urllib.request.Request(
                TWSE_HOLIDAY_SCHEDULE_URL,
                headers={"User-Agent": "twn-stock-oci-shadow-acceptance/1"},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                rows = _calendar_payload(
                    _loads_strict_json(response.read().decode("utf-8")),
                    required_year=required_year,
                )
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError, urllib.error.URLError):
            # TWSE OpenAPI switches to next year in late December, dropping
            # current-year entries such as Dec 25. Fall back to TWSE's official
            # year-parameterized RWD holiday schedule for required_year.
            rows = _fetch_rwd_calendar_year(required_year, timeout=timeout)
            source_name = "twse_rwd_year"
        # TWSE's endpoint normally serves only one year.  Preserve the prior
        # year's official rows from our own cache (or fetch them directly via
        # the official year-parameterized RWD endpoint in early Jan/Feb on a
        # fresh host) so cross-year five-session windows never infer December
        # holidays as weekdays.
        previous_rows: list[dict[str, Any]] = []
        with contextlib.suppress(OSError, ValueError, RuntimeError, json.JSONDecodeError):
            previous_cache = _loads_strict_json(cache_path.read_text(encoding="utf-8"))
            if not isinstance(previous_cache, dict):
                raise RuntimeError("cached TWSE calendar is not a JSON object")
            previous_rows = _calendar_payload(
                previous_cache.get("rows"),
                required_year=required_year - 1,
            )
            previous_fetched = parse_datetime(previous_cache.get("fetched_at"))
            if previous_fetched is None or now.astimezone(timezone.utc) - previous_fetched > timedelta(
                days=740
            ):
                previous_rows = []
        if not previous_rows and local_now.month <= 2:
            with contextlib.suppress(
                OSError,
                ValueError,
                RuntimeError,
                json.JSONDecodeError,
                urllib.error.URLError,
            ):
                previous_rows = _fetch_rwd_calendar_year(required_year - 1, timeout=timeout)
        merged_by_date: dict[str, dict[str, Any]] = {}
        for row in previous_rows:
            raw_date = str(row.get("Date") or "").strip()
            if (
                len(raw_date) == 7
                and raw_date.isdigit()
                and int(raw_date[:3]) + 1911 == required_year - 1
            ):
                merged_by_date[raw_date] = row
        merged_by_date.update({str(row.get("Date")): row for row in rows})
        rows = list(merged_by_date.values())
        cached = {"fetched_at": utc_now(), "rows": rows}
        atomic_write_json(cache_path, cached)
        return rows, {
            "source": source_name,
            "fetched_at": cached["fetched_at"],
            "cached": False,
            "covered_years": sorted(_calendar_years(rows)),
        }
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError, urllib.error.URLError) as exc:
        fetch_error = str(exc)[:500]

    try:
        cached = _loads_strict_json(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            raise RuntimeError("cached TWSE calendar is not a JSON object")
        rows = _calendar_payload(cached.get("rows"), required_year=required_year)
        fetched_at = parse_datetime(cached.get("fetched_at"))
        if fetched_at is None or now.astimezone(timezone.utc) - fetched_at > timedelta(days=370):
            raise RuntimeError("cached TWSE calendar is older than 370 days")
        return rows, {
            "source": "twse_openapi_cache",
            "fetched_at": fetched_at.isoformat(),
            "cached": True,
            "fetch_error": fetch_error,
            "covered_years": sorted(_calendar_years(rows)),
        }
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"official TWSE calendar fetch failed ({fetch_error}); usable cache unavailable ({exc})"
        ) from exc


def expected_market_sessions(
    rows: list[dict[str, Any]],
    *,
    now: datetime,
    count: int,
) -> list[str]:
    local = now.astimezone(TAIPEI)
    candidate = local.date() if local.timetz().replace(tzinfo=None) >= time(13, 30) else local.date() - timedelta(days=1)
    sessions: list[str] = []
    covered_years = _calendar_years(rows)
    for _ in range(90):
        if candidate.year not in covered_years:
            raise RuntimeError(
                f"official TWSE calendar does not cover candidate session year {candidate.year}"
            )
        status = market_session_from_calendar_rows(candidate, rows)
        if status.get("is_trading_day"):
            sessions.append(candidate.isoformat())
            if len(sessions) >= count:
                return list(reversed(sessions))
        candidate -= timedelta(days=1)
    raise RuntimeError(f"could not resolve {count} TWSE sessions within 90 calendar days")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def load_authority_session_counts(database: Path, sessions: list[str]) -> dict[str, int]:
    if not sessions:
        return {}
    placeholders = ",".join("?" for _ in sessions)
    query = f"""
        SELECT substr(k.date,1,10), COUNT(DISTINCT k.stock_id)
        FROM kline_technical k
        JOIN stock_basic s ON s.stock_id=k.stock_id
        WHERE substr(k.date,1,10) IN ({placeholders})
          AND LENGTH(s.stock_id)=4
          AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
          AND k.open IS NOT NULL AND typeof(k.open) IN ('integer', 'real') AND k.open>0 AND k.open<9e999
          AND k.high IS NOT NULL AND typeof(k.high) IN ('integer', 'real') AND k.high>0 AND k.high<9e999
          AND k.low IS NOT NULL AND typeof(k.low) IN ('integer', 'real') AND k.low>0 AND k.low<9e999
          AND k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close>0 AND k.close<9e999
          AND k.volume IS NOT NULL AND typeof(k.volume) IN ('integer', 'real') AND k.volume>0 AND k.volume<9e999
        GROUP BY substr(k.date,1,10)
    """
    with contextlib.closing(sqlite_readonly(database)) as db:
        rows = db.execute(query, sessions).fetchall()
    return {str(session): int(count) for session, count in rows}


_STRICT_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _strict_sqlite_flag(value: Any) -> tuple[bool, bool]:
    if not isinstance(value, bool) and isinstance(value, int) and value in (0, 1):
        return (value == 1, True)
    return (False, False)


def _record_target(record: dict[str, Any]) -> str | None:
    report = _as_dict(record.get("report"))
    stage_report = _as_dict(report.get("stage_report"))
    target = report.get("expected_session") or stage_report.get("target_date")
    if target is not None and target != "":
        return _strict_iso_date(target)
    # A SIGKILL/OOM/timeout can leave only the initial ``running`` row, before
    # the child stage writes its target. Associate that stale row with its
    # Taipei start date so an entirely missing trading-day run cannot vanish
    # from the reset evidence.
    observed = parse_datetime(record.get("finished_at")) or parse_datetime(record.get("started_at"))
    if observed:
        return observed.astimezone(TAIPEI).date().isoformat()
    return None


def load_pipeline_runs(path: Path, *, since: datetime | None = None) -> list[dict[str, Any]]:
    with contextlib.closing(sqlite_readonly(path)) as db:
        rows = db.execute(
            """
            SELECT run_id,stage,started_at,finished_at,status,database_promoted,
                   site_promoted,publish_target,report_json
            FROM pipeline_runs
            ORDER BY started_at ASC
            """
        ).fetchall()
    records: list[dict[str, Any]] = []
    for row in rows:
        try:
            report = _loads_strict_json(str(row[8] or "{}"))
            if not isinstance(report, dict):
                raise ValueError("report_json is not an object")
            malformed = None
        except (ValueError, json.JSONDecodeError) as exc:
            report = {}
            malformed = str(exc)[:300]
        db_promoted, db_promoted_valid = _strict_sqlite_flag(row[5])
        site_promoted, site_promoted_valid = _strict_sqlite_flag(row[6])
        record = {
            "run_id": str(row[0]),
            "stage": str(row[1]),
            "started_at": str(row[2]),
            "finished_at": str(row[3] or ""),
            "status": str(row[4]),
            "database_promoted": db_promoted,
            "site_promoted": site_promoted,
            "publish_target": str(row[7]),
            "report": report,
            "malformed": malformed,
        }
        mismatches = []
        for key in ("run_id", "stage", "started_at", "finished_at", "status", "publish_target"):
            if key in report and str(report.get(key) or "") != str(record.get(key) or ""):
                mismatches.append(key)
        if not db_promoted_valid:
            mismatches.append("database_promoted")
        if not site_promoted_valid:
            mismatches.append("site_promoted")
        for key in ("database_promoted", "site_promoted"):
            if key in report:
                rep_val = report.get(key)
                if not isinstance(rep_val, bool) or rep_val is not record[key]:
                    if key not in mismatches:
                        mismatches.append(key)
        record["column_mismatches"] = mismatches
        record["target"] = _record_target(record)
        stage_report = _as_dict(report.get("stage_report"))
        record["target_malformed"] = bool(
            (report.get("expected_session") or stage_report.get("target_date"))
            and record["target"] is None
        )
        if since is not None:
            observed = parse_datetime(record["started_at"]) or parse_datetime(record["finished_at"])
            if observed is not None and observed < since.astimezone(timezone.utc):
                # A corrupt start timestamp must not make a writer for a
                # current observation target disappear merely because its
                # fallback finish timestamp is old.  Keep target-relevant
                # rows for the fail-closed writer audit; only discard a row
                # when both its usable timestamp and strict target predate
                # the bounded history window.
                strict_target = _strict_iso_date(record.get("target"))
                if strict_target is None or date.fromisoformat(strict_target) < since.astimezone(
                    TAIPEI
                ).date():
                    continue
        records.append(record)
    return records


def _backup_payload_without_internal_fields(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    for key in (
        "_evidence_file",
        "_commit_marker_file",
        "_evidence_sha256",
        "_raw_evidence_commit_state",
    ):
        normalized.pop(key, None)
    return normalized


def _latest_backup_commit_errors(
    reports: list[dict[str, Any]],
    latest: dict[str, Any] | None,
) -> list[str]:
    """Require the immutable per-run JSON that commits the latest pointer.

    ``backup.sh`` durably writes the latest pointer before its historical
    commit marker.  A host power loss can therefore leave only the first file;
    that half-commit must never satisfy the current-authority cutover gate.
    """

    if latest is None:
        return []
    release_name = Path(str(latest.get("backup_release") or "")).name
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", release_name):
        return ["latest backup release name is malformed"]
    expected_file = f"{release_name}.json"
    markers = [report for report in reports if report.get("_evidence_file") == expected_file]
    if len(markers) != 1:
        return ["latest backup has no unique immutable historical commit marker"]
    if _backup_payload_without_internal_fields(markers[0]) != _backup_payload_without_internal_fields(
        latest
    ):
        return ["latest backup differs from its immutable historical commit marker"]
    return []


def _read_small_regular(path: Path, *, parent: Path, label: str) -> bytes:
    if path.parent.resolve() != parent:
        raise RuntimeError(f"{label} path is unsafe: {path}")
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as exc:
        raise RuntimeError(f"{label} path is unsafe: {path}") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size > 1024 * 1024
        ):
            raise RuntimeError(f"{label} is unsafe or unexpectedly large: {path}")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def _normalize_committed_evidence(
    payload: dict[str, Any],
    raw: bytes,
    *,
    directory: Path,
    release_name: str,
) -> dict[str, Any]:
    marker_path = directory / f"{release_name}.commit"
    marker_raw = _read_small_regular(
        marker_path,
        parent=directory,
        label="backup evidence durable commit marker",
    )
    try:
        marker = _loads_strict_json(marker_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"backup evidence commit marker is invalid: {marker_path}") from exc
    expected_marker_keys = {
        "schema_version",
        "guard_state",
        "backup_release_name",
        "evidence_sha256",
        "started_at",
        "guarded_at",
        "elapsed_seconds",
        "resource_usage",
    }
    if not isinstance(marker, dict) or set(marker) != expected_marker_keys:
        raise RuntimeError(f"backup evidence commit marker has an invalid contract: {marker_path}")
    digest = hashlib.sha256(raw).hexdigest()
    started_at = parse_datetime(marker.get("started_at"))
    guarded_at = parse_datetime(marker.get("guarded_at"))
    evidence_committed_at = parse_datetime(payload.get("evidence_committed_at"))
    elapsed = _finite_number(marker.get("elapsed_seconds"))
    schema_ver = marker.get("schema_version")
    if (
        payload.get("evidence_commit_state") != "awaiting_guard"
        or _is_bool_like(schema_ver)
        or not isinstance(schema_ver, int)
        or schema_ver != 1
        or marker.get("guard_state") != "passed"
        or marker.get("backup_release_name") != release_name
        or marker.get("evidence_sha256") != digest
        or started_at is None
        or guarded_at is None
        or evidence_committed_at is None
        or guarded_at < evidence_committed_at
        or guarded_at < started_at
        or elapsed is None
        or elapsed <= 0
        or not isinstance(marker.get("resource_usage"), dict)
    ):
        raise RuntimeError(f"backup evidence durable commit proof failed: {marker_path}")
    normalized = dict(payload)
    normalized["_raw_evidence_commit_state"] = payload.get("evidence_commit_state")
    normalized["_commit_marker_file"] = marker_path.name
    normalized["_evidence_sha256"] = digest
    normalized["evidence_commit_state"] = "committed"
    normalized["backup_started_at"] = marker["started_at"]
    normalized["verified_at"] = marker["guarded_at"]
    normalized["evidence_committed_at"] = marker["guarded_at"]
    normalized["elapsed_seconds"] = marker["elapsed_seconds"]
    normalized["resource_usage"] = marker["resource_usage"]
    return normalized


def load_backup_evidence(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    directory = root / "state" / "backup-verifications"
    reports: list[dict[str, Any]] = []
    raw_reports: dict[str, bytes] = {}
    if directory.exists():
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError(f"backup evidence directory is unsafe: {directory}")
        resolved = directory.resolve()
        for path in sorted(directory.glob("*.json")):
            if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z\.json", path.name):
                raise RuntimeError(f"backup evidence filename is invalid: {path}")
            raw = _read_small_regular(path, parent=resolved, label="backup evidence")
            try:
                payload = _loads_strict_json(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"backup evidence is invalid JSON: {path}") from exc
            if not isinstance(payload, dict):
                raise RuntimeError(f"backup evidence is not an object: {path}")
            release_name = path.stem
            if Path(str(payload.get("backup_release") or "")).name != release_name:
                raise RuntimeError(f"backup evidence release does not match its filename: {path}")
            payload = _normalize_committed_evidence(
                payload,
                raw,
                directory=resolved,
                release_name=release_name,
            )
            payload["_evidence_file"] = path.name
            reports.append(payload)
            raw_reports[release_name] = raw
        expected_commits = {f"{name}.commit" for name in raw_reports}
        observed_commits = {path.name for path in directory.glob("*.commit")}
        if observed_commits != expected_commits:
            raise RuntimeError("backup evidence directory has an orphan or missing durable commit marker")
    last_path = root / "state" / "last-backup-verify.json"
    last: dict[str, Any] | None = None
    if last_path.exists():
        state_resolved = (root / "state").resolve()
        last_raw = _read_small_regular(
            last_path,
            parent=state_resolved,
            label="last backup evidence",
        )
        try:
            last = _loads_strict_json(last_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("last backup evidence is invalid JSON") from exc
        if not isinstance(last, dict):
            raise RuntimeError("last backup evidence is not an object")
        release_name = Path(str(last.get("backup_release") or "")).name
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", release_name):
            raise RuntimeError("last backup evidence release name is malformed")
        if raw_reports.get(release_name) != last_raw:
            raise RuntimeError(
                "latest backup has no byte-identical immutable historical evidence/commit marker"
            )
        last = _normalize_committed_evidence(
            last,
            last_raw,
            directory=directory.resolve(),
            release_name=release_name,
        )
    commit_errors = _latest_backup_commit_errors(reports, last)
    if commit_errors:
        raise RuntimeError("; ".join(commit_errors))
    return reports, last


def _strict_iso_date(value: Any) -> str | None:
    if not isinstance(value, str) or not _STRICT_ISO_DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _authority_link(root: Path, kind: str) -> tuple[Path, str]:
    """Resolve one relative authority symlink without allowing mount escape."""

    kind_root = root / kind
    if kind_root.is_symlink() or not kind_root.is_dir() or kind_root.resolve() != kind_root:
        raise RuntimeError(f"{kind} authority directory is unsafe")
    link = kind_root / "current"
    releases_path = kind_root / "releases"
    if releases_path.is_symlink():
        raise RuntimeError(f"{kind} releases directory may not be a symlink")
    releases = releases_path.resolve(strict=True)
    if not releases.is_dir() or releases.is_symlink():
        raise RuntimeError(f"{kind} releases directory is unsafe")
    if not link.is_symlink():
        raise RuntimeError(f"{kind}/current must be a relative symlink")
    raw = os.readlink(link)
    if os.path.isabs(raw):
        raise RuntimeError(f"{kind}/current may not use an absolute symlink target")
    target = link.resolve(strict=True)
    if kind == "db":
        if target.parent != releases or not target.is_dir():
            raise RuntimeError("db/current must resolve to one direct db/releases child")
        release_id = target.name
    else:
        if target.name != "dist" or target.parent.parent != releases or not target.is_dir():
            raise RuntimeError("site/current must resolve to site/releases/<run-id>/dist")
        release_id = target.parent.name
    return target, release_id


def validate_acceptance_layout(root: Path) -> None:
    for name in ("state", "backup"):
        path = root / name
        if path.is_symlink() or not path.is_dir() or path.resolve() != path:
            raise RuntimeError(f"{name} directory must be a real directory on the data mount")


def inspect_current_authority(
    root: Path,
    *,
    runs: list[dict[str, Any]],
    policy: dict[str, Any],
    verify_remote: bool,
    expected_latest_session: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate current DB/site lineage and optionally the exact remote shadow."""

    database_root, database_release = _authority_link(root, "db")
    site_root, site_release = _authority_link(root, "site")
    database = database_root / "chip_strategy.db"
    if database.is_symlink() or not database.is_file() or database.resolve().parent != database_root:
        raise RuntimeError("current SQLite authority is missing or escapes its release")
    with contextlib.closing(sqlite_readonly(database)) as db:
        quick_check = db.execute("PRAGMA quick_check").fetchone()
    if not quick_check or quick_check[0] != "ok":
        raise RuntimeError("current SQLite authority failed quick_check")

    by_id = {str(record.get("run_id")): record for record in runs}
    database_run = by_id.get(database_release)
    site_run = by_id.get(site_release)
    if not database_run or not site_run:
        raise RuntimeError("current authority release has no retained pipeline lineage")
    for label, record in (("database", database_run), ("site", site_run)):
        if (
            record.get("status") != "success"
            or record.get("publish_target") != "shadow"
            or record.get("database_promoted") is not True
            or record.get("malformed")
            or record.get("column_mismatches")
        ):
            raise RuntimeError(f"current {label} authority lineage is not a successful shadow run")
    site_stage = site_run.get("stage")
    if (
        site_run.get("site_promoted") is not True
        or not isinstance(site_stage, str)
        or site_stage not in {"market-close", "full", "etf"}
    ):
        raise RuntimeError("current site authority lineage is not a promoted site run")

    site_report = _as_dict(site_run.get("report"))
    target = _strict_iso_date(site_run.get("target"))
    if not target:
        raise RuntimeError("current site authority lineage has no strict target date")
    if expected_latest_session is not None and target != expected_latest_session:
        raise RuntimeError("current site authority target is not the latest official session")
    stage = str(site_run.get("stage"))
    kind = str(STAGE_POLICY[stage]["kind"])
    local_contract = validate_site_directory(
        site_root,
        expected_session=target,
        deployment_kind=kind,
    )
    manifest = site_root / "static-api" / "_manifest.json"
    manifest_sha256 = _sha256_file(manifest)
    if manifest_sha256 != str(site_report.get("candidate_manifest_sha256") or ""):
        raise RuntimeError("current site manifest does not match its pipeline candidate hash")
    try:
        manifest_payload = _loads_strict_json(manifest.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("current site manifest is not valid JSON") from exc
    if not isinstance(manifest_payload, dict):
        raise RuntimeError("current site manifest is not an object")
    database_contract = validate_database_manifest_contract(database, manifest_payload)
    if database_contract["site_authority_target"] != target:
        raise RuntimeError("current DB/site authority targets do not match")

    clean_runs: list[tuple[datetime, dict[str, Any]]] = []
    clean_site_runs: list[tuple[datetime, dict[str, Any]]] = []
    for record in runs:
        if record.get("publish_target") != "shadow" or _writer_run_errors(
            record,
            policy=policy,
            now=now,
        ):
            continue
        finished = parse_datetime(record.get("finished_at"))
        if finished is None:
            continue
        clean_runs.append((finished, record))
        record_stage = record.get("stage")
        if (
            isinstance(record_stage, str)
            and record_stage in {"market-close", "full", "etf"}
            and record.get("site_promoted") is True
        ):
            clean_site_runs.append((finished, record))
    if not clean_runs or max(clean_runs, key=lambda item: item[0])[1].get("run_id") != database_release:
        raise RuntimeError("db/current is not the latest clean promoted shadow database release")
    if not clean_site_runs or max(clean_site_runs, key=lambda item: item[0])[1].get("run_id") != site_release:
        raise RuntimeError("site/current is not the latest clean promoted shadow site release")

    evidence: dict[str, Any] = {
        "status": "success",
        "database_release": database_release,
        "database_run_id": database_run.get("run_id"),
        "database_finished_at": database_run.get("finished_at"),
        "database_sha256": _sha256_file(database),
        "database_contract": database_contract,
        "site_release": site_release,
        "site_run_id": site_run.get("run_id"),
        "site_finished_at": site_run.get("finished_at"),
        "site_target_date": target,
        "site_deployment_kind": kind,
        "site_manifest_sha256": manifest_sha256,
        "site_contract": local_contract,
        "remote_verified": False,
    }
    if verify_remote:
        evidence["remote_smoke"] = smoke_pages(
            str(policy["shadow_url"]),
            expected_session=target,
            expected_manifest_sha256=manifest_sha256,
            deployment_kind=kind,
            attempts=3,
        )
        evidence["remote_verified"] = True
    return evidence


def _deadline(target: str, stage: str) -> datetime:
    return datetime.combine(date.fromisoformat(target), STAGE_POLICY[stage]["deadline"], TAIPEI)


def _reject_nonstandard_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def _loads_strict_json(raw: str | bytes) -> Any:
    return json.loads(raw, parse_constant=_reject_nonstandard_json_constant)


def _is_bool_like(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    t = type(value)
    return t.__module__ == "numpy" and t.__name__ in ("bool", "bool_")


def _finite_number(value: Any) -> float | None:
    if _is_bool_like(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _strict_nonneg_int(value: Any) -> int | None:
    if value is None or _is_bool_like(value):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    try:
        iv = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def _resource_errors(
    report: dict[str, Any],
    policy: dict[str, Any],
    *,
    expected_unit: str | None = None,
) -> list[str]:
    errors: list[str] = []
    raw_resource = report.get("resource_usage") if isinstance(report, dict) else None
    if not isinstance(raw_resource, dict):
        return ["unit-wide cgroup-v2 resource evidence is unavailable"]
    resource = raw_resource
    if resource.get("available") is not True or resource.get("scope") != "cgroup-v2":
        return ["unit-wide cgroup-v2 resource evidence is unavailable"]
    if expected_unit is not None:
        cgroup_path = str(resource.get("cgroup_path") or "").rstrip("/")
        cgroup_leaf = cgroup_path.rsplit("/", 1)[-1]
        if not cgroup_path.startswith("/") or cgroup_leaf != expected_unit:
            errors.append(f"cgroup evidence did not originate from {expected_unit}")
    required = (
        "host_cpu_count",
        "effective_memory_bytes",
        "memory_peak_bytes",
        "memory_peak_ratio",
        "swap_peak_bytes",
        "oom_count",
        "oom_kill_count",
        "cpu_usage_seconds",
    )
    missing = [key for key in required if key not in resource]
    events = resource.get("memory_events")
    if not isinstance(events, dict):
        missing.append("memory_events")
    else:
        for key in ("oom", "oom_kill", "oom_group_kill"):
            if key not in events:
                missing.append(f"memory_events.{key}")
    if missing:
        return [f"cgroup resource evidence is missing: {', '.join(missing)}"]
    observed_cpus = _finite_number(resource.get("host_cpu_count"))
    if observed_cpus is None or observed_cpus != int(policy["expected_ocpus"]):
        errors.append("observed CPU count does not match the root-controlled instance profile")
    expected_memory = float(policy["expected_memory_gb"]) * GIB
    observed_memory = _finite_number(resource.get("effective_memory_bytes"))
    memory_peak = _finite_number(resource.get("memory_peak_bytes"))
    memory_ratio = _finite_number(resource.get("memory_peak_ratio"))
    swap_peak = _finite_number(resource.get("swap_peak_bytes"))
    cpu_usage = _finite_number(resource.get("cpu_usage_seconds"))
    if observed_memory is None or observed_memory <= 0:
        errors.append("effective memory evidence is not finite and positive")
        observed_memory = 0.0
    if not (expected_memory * 0.80 <= observed_memory <= expected_memory * 1.10):
        errors.append("effective memory does not match the root-controlled instance profile")
    if memory_peak is None or memory_peak <= 0:
        errors.append("memory peak evidence is not finite and positive")
    if memory_ratio is None or memory_ratio <= 0:
        errors.append("memory peak ratio is not finite and positive")
    elif memory_ratio > float(policy["max_memory_peak_ratio"]):
        errors.append("memory peak exceeds the shadow acceptance limit")
    if memory_peak and observed_memory and memory_ratio is not None:
        calculated_ratio = memory_peak / observed_memory
        if abs(calculated_ratio - memory_ratio) > 0.01:
            errors.append("memory peak ratio is inconsistent with the raw cgroup values")
    if swap_peak is None or swap_peak < 0 or swap_peak > int(policy["max_swap_peak_bytes"]):
        errors.append("swap peak is missing or exceeds the shadow acceptance limit")
    if cpu_usage is None or cpu_usage < 0:
        errors.append("cgroup CPU usage evidence is missing or invalid")
    for key in ("oom_count", "oom_kill_count"):
        counter = _finite_number(resource.get(key))
        if counter is None or counter != 0:
            errors.append(f"cgroup {key} is nonzero")
    events = _as_dict(resource.get("memory_events"))
    for key in ("oom", "oom_kill", "oom_group_kill"):
        value = _finite_number(events.get(key))
        if value is None or value != 0:
            errors.append(f"cgroup memory.events {key} is nonzero")
    if _finite_number(events.get("oom")) != _finite_number(resource.get("oom_count")):
        errors.append("cgroup oom counters are inconsistent")
    if _finite_number(events.get("oom_kill")) != _finite_number(resource.get("oom_kill_count")):
        errors.append("cgroup oom_kill counters are inconsistent")
    return errors


def _storage_errors(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    errors = []
    report_d = _as_dict(report)
    for label in ("storage_before", "storage_after"):
        storage = _as_dict(report_d.get(label))
        free_gb = _finite_number(storage.get("free_gb"))
        total_gb = _finite_number(storage.get("total_gb"))
        if free_gb is None or total_gb is None or total_gb <= 0:
            errors.append(f"{label} evidence is missing or non-finite")
        elif free_gb < float(policy["minimum_free_gb"]):
            errors.append(f"{label} is below the minimum free-space gate")
    return errors


def _site_errors(
    report: dict[str, Any],
    *,
    target: str,
    stage: str,
    policy: dict[str, Any],
) -> list[str]:
    errors: list[str] = []
    report_d = _as_dict(report)
    expected_kind = STAGE_POLICY[stage]["kind"]
    contract = _as_dict(report_d.get("site_contract"))
    if contract.get("expected_session") != target or contract.get("deployment_kind") != expected_kind:
        errors.append("local site contract target or deployment kind does not match")
    exported_stock_count = _strict_nonneg_int(contract.get("exported_stock_count"))
    if exported_stock_count is None or exported_stock_count < int(policy["minimum_stock_count"]):
        errors.append("local site contract has fewer than the required Taiwan stocks")
    taiwan_asset_count = _strict_nonneg_int(contract.get("taiwan_asset_count"))
    if taiwan_asset_count is None or taiwan_asset_count < int(policy["minimum_stock_count"]) * 4:
        errors.append("local site contract Taiwan asset count is incomplete")
    candidate_hash = str(report_d.get("candidate_manifest_sha256") or "")
    if not SHA256_RE.fullmatch(candidate_hash):
        errors.append("candidate manifest SHA-256 is missing or invalid")
    smoke = _as_dict(report_d.get("smoke"))
    if smoke.get("ok") is not True:
        errors.append("remote HTTP/data-contract smoke did not pass")
    if str(smoke.get("base_url") or "").rstrip("/") != str(policy["shadow_url"]).rstrip("/"):
        errors.append("remote smoke did not target the configured Oracle shadow URL")
    if smoke.get("expected_session") != target or smoke.get("deployment_kind") != expected_kind:
        errors.append("remote smoke target or deployment kind does not match")
    if smoke.get("manifest_sha256") != candidate_hash:
        errors.append("remote manifest SHA-256 does not match the candidate")
    browser = _as_dict(report_d.get("browser_smoke"))
    raw_routes = browser.get("checked_routes")
    routes = (
        {route for route in raw_routes if isinstance(route, str)}
        if isinstance(raw_routes, list)
        else set()
    )
    required_routes = {"/", "/chart?stock_id=8358&auto=1", "/etf-flow"}
    if browser.get("ok") is not True or not required_routes.issubset(routes):
        errors.append("Chromium smoke did not cover all critical routes")
    chart_canvas_count = _strict_nonneg_int(browser.get("chart_canvas_count"))
    if chart_canvas_count is None or chart_canvas_count < 1:
        errors.append("Chromium chart smoke rendered no canvas")
    return errors


def _full_manifest_errors(report: dict[str, Any], target: str) -> list[str]:
    errors: list[str] = []
    evidence = _as_dict(_as_dict(report).get("manifest_evidence"))
    freshness = _as_dict(evidence.get("production_freshness"))
    quality = _as_dict(evidence.get("quality"))
    export = _as_dict(evidence.get("export"))
    if freshness.get("ok") is not True or _strict_iso_date(freshness.get("target_date")) != target:
        errors.append("full manifest production freshness is missing or stale")
    if _as_dict(freshness.get("market")).get("ok") is not True:
        errors.append("full manifest market freshness evidence did not pass")
    if _as_dict(freshness.get("mainforce")).get("ok") is not True:
        errors.append("full manifest mainforce freshness evidence did not pass")
    for count_key, allowed_key in (
        ("analysis_fallback_count", "analysis_fallback_allowed"),
        ("kline_affected_stock_count", "kline_affected_stock_allowed"),
        ("global_cache_missing_stock_count", "global_cache_missing_stock_allowed"),
        ("global_kline_affected_stock_count", "global_kline_affected_stock_allowed"),
    ):
        count_val = _strict_nonneg_int(quality.get(count_key))
        allowed_val = _strict_nonneg_int(quality.get(allowed_key))
        if count_val is None or allowed_val is None:
            errors.append(f"full manifest evidence is missing {count_key}")
        elif count_val > allowed_val:
            errors.append(f"full manifest quality gate failed: {count_key}")
    family_count = _strict_nonneg_int(quality.get("strategy_lab_family_count"))
    if family_count is None or family_count < 7:
        errors.append("full manifest strategy family evidence is incomplete")
    if quality.get("strategy_lab_family_ids") != list(EXPECTED_STRATEGY_FAMILY_IDS):
        errors.append("full manifest strategy family IDs are incomplete")
    ready_variants = _strict_nonneg_int(quality.get("strategy_lab_ready_variants"))
    if ready_variants is None or ready_variants < 4:
        errors.append("full manifest strategy ready-variant evidence is incomplete")
    actionable_long = _strict_nonneg_int(quality.get("strategy_lab_actionable_long_family_count"))
    if actionable_long is None or actionable_long < 1:
        errors.append("full manifest has no actionable long family")
    stock_workers = _strict_nonneg_int(export.get("static_export_stock_workers"))
    if stock_workers != 1:
        errors.append("full exporter did not use the production serial worker contract")
    phases = export.get("static_export_stock_phase_seconds")
    required_phases = {"prefetch", "klines", "analysis", "total"}
    if not isinstance(phases, dict) or not required_phases.issubset(phases):
        errors.append("full exporter phase timing evidence is missing")
    elif any(
        (phase_val := _finite_number(phases.get(key))) is None or phase_val < 0
        for key in required_phases
    ):
        errors.append("full exporter phase timing evidence is invalid")
    return errors


def _stage_errors(
    record: dict[str, Any],
    *,
    target: str,
    policy: dict[str, Any],
    now: datetime,
) -> list[str]:
    stage = str(record["stage"])
    report = _as_dict(record.get("report"))
    errors: list[str] = []
    if record.get("malformed"):
        errors.append("pipeline report JSON is malformed")
    if record.get("column_mismatches"):
        errors.append("pipeline columns disagree with report JSON")
    if record.get("publish_target") != "shadow" or report.get("publish_target") != "shadow":
        errors.append("run did not publish to shadow")
    if record.get("status") != "success" or report.get("status") != "success":
        errors.append("run status is not success")
    if record.get("database_promoted") is not True:
        errors.append("database candidate was not promoted")
    if STAGE_POLICY[stage]["site"] and record.get("site_promoted") is not True:
        errors.append("site candidate was not promoted")
    if record.get("target") != target:
        errors.append("run target does not match the official session")
    if record.get("target_malformed"):
        errors.append("run target is not a strict ISO calendar date")
    started = parse_datetime(record.get("started_at"))
    finished = parse_datetime(record.get("finished_at"))
    if started is None or started > now:
        errors.append("run start timestamp is missing, invalid, or in the future")
    if finished is not None and finished > now:
        errors.append("run finish timestamp is in the future")
    if started is not None and finished is not None and started > finished:
        errors.append("run start timestamp is after its finish timestamp")
    if finished is None or finished.astimezone(TAIPEI) > _deadline(target, stage):
        errors.append("run missed its Taipei completion deadline")
    lock_wait = _finite_number(report.get("lock_wait_seconds"))
    elapsed = _finite_number(report.get("elapsed_seconds"))
    if lock_wait is None or lock_wait < 0 or lock_wait > float(policy["max_lock_wait_seconds"]):
        errors.append("pipeline lock wait indicates an overlapping writer")
    if elapsed is None or elapsed <= 0:
        errors.append("pipeline elapsed time evidence is missing")
    if stage == "full" and (elapsed is None or elapsed > float(policy["max_full_seconds"])):
        errors.append("full pipeline exceeded the maximum accepted runtime")
    errors.extend(_resource_errors(report, policy, expected_unit=f"twn-stock@{stage}.service"))
    errors.extend(_storage_errors(report, policy))
    if STAGE_POLICY[stage]["site"]:
        errors.extend(_site_errors(report, target=target, stage=stage, policy=policy))
    stage_report = _as_dict(report.get("stage_report"))
    if stage in {"market-close", "mainforce", "etf"} and _strict_iso_date(
        stage_report.get("target_date")
    ) != target:
        errors.append("stage report target does not match the official session")
    if stage in {"market-close", "mainforce"} and _as_dict(stage_report.get("validation")).get("ok") is not True:
        errors.append("stage data validation did not pass")
    if stage == "etf":
        if report.get("etf_persistence") != "publishable" or stage_report.get("persistence_class") != "publishable":
            errors.append("ETF run was not fully publishable")
        if stage_report.get("status") != "success":
            errors.append("ETF refresh report is not successful")
    if stage == "full":
        errors.extend(_full_manifest_errors(report, target))
    return errors


def _compact_run(record: dict[str, Any]) -> dict[str, Any]:
    report = _as_dict(record.get("report"))
    resource = _as_dict(report.get("resource_usage"))
    storage_after = _as_dict(report.get("storage_after"))
    return {
        "run_id": record.get("run_id"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "elapsed_seconds": report.get("elapsed_seconds"),
        "lock_wait_seconds": report.get("lock_wait_seconds"),
        "manifest_sha256": report.get("candidate_manifest_sha256"),
        "memory_peak_bytes": resource.get("memory_peak_bytes"),
        "memory_peak_ratio": resource.get("memory_peak_ratio"),
        "swap_peak_bytes": resource.get("swap_peak_bytes"),
        "cpu_usage_seconds": resource.get("cpu_usage_seconds"),
        "storage_free_gb": storage_after.get("free_gb"),
    }


def _writer_run_errors(
    record: dict[str, Any],
    *,
    policy: dict[str, Any],
    now: datetime | None = None,
) -> list[str]:
    """Apply fail-closed health checks to every persistent-host writer attempt."""

    stage = str(record.get("stage") or "")
    report = _as_dict(record.get("report"))
    errors: list[str] = []
    if stage not in WRITER_STAGES:
        return ["unknown persistent writer stage"]
    if record.get("malformed"):
        errors.append("pipeline report JSON is malformed")
    if record.get("column_mismatches"):
        errors.append("pipeline columns disagree with report JSON")
    if record.get("target_malformed"):
        errors.append("writer target is malformed")
    started = parse_datetime(record.get("started_at"))
    finished = parse_datetime(record.get("finished_at"))
    if started is None:
        errors.append("writer start timestamp is missing or malformed")
    if record.get("status") != "running" and finished is None:
        errors.append("writer finish timestamp is missing or malformed")
    if started is not None and finished is not None and started > finished:
        errors.append("writer start timestamp is after its finish timestamp")
    if started is not None and finished is not None and finished >= started:
        wall_seconds = (finished - started).total_seconds()
        if wall_seconds > MAX_RUNNING_SECONDS:
            errors.append("writer wall-clock duration exceeds the six-hour safety limit")
    if now is not None and (
        started is not None
        and started > now
        or finished is not None
        and finished > now
    ):
        errors.append("writer timestamp is in the future")
    if record.get("publish_target") != "shadow" or report.get("publish_target") != "shadow":
        errors.append("writer did not run against the shadow authority")
    if record.get("status") != "success" or report.get("status") != "success":
        errors.append("writer did not finish successfully")
        return errors
    if record.get("database_promoted") is not True or report.get("database_promoted") is not True:
        errors.append("writer did not promote its database candidate")
    site_stage = stage in {"market-close", "full", "etf"}
    if site_stage and (record.get("site_promoted") is not True or report.get("site_promoted") is not True):
        errors.append("writer did not promote its site candidate")
    if report.get("cloudflare_rollback"):
        errors.append("writer attempted a Cloudflare rollback")
    errors.extend(_resource_errors(report, policy, expected_unit=f"twn-stock@{stage}.service"))
    errors.extend(_storage_errors(report, policy))
    lock_wait = _finite_number(report.get("lock_wait_seconds"))
    elapsed = _finite_number(report.get("elapsed_seconds"))
    if lock_wait is None or lock_wait < 0 or lock_wait > float(policy["max_lock_wait_seconds"]):
        errors.append("writer lock-wait evidence failed")
    if elapsed is None or elapsed <= 0:
        errors.append("writer elapsed-time evidence failed")
    if stage == "full" and (elapsed is None or elapsed > float(policy["max_full_seconds"])):
        errors.append("full writer exceeded the runtime limit")
    target = _strict_iso_date(record.get("target"))
    if site_stage:
        if not target:
            errors.append("site writer has no strict target date")
        else:
            errors.extend(_site_errors(report, target=target, stage=stage, policy=policy))
            if stage == "full":
                errors.extend(_full_manifest_errors(report, target))
    if stage in {"market-close", "mainforce", "etf"}:
        stage_report = _as_dict(report.get("stage_report"))
        stage_target = _strict_iso_date(stage_report.get("target_date"))
        if not target or stage_target != target:
            errors.append("writer stage-report target does not match its pipeline target")
        if (
            stage in {"market-close", "mainforce"}
            and _as_dict(stage_report.get("validation")).get("ok") is not True
        ):
            errors.append("writer stage data validation did not pass")
        if stage == "etf":
            if (
                report.get("etf_persistence") != "publishable"
                or stage_report.get("persistence_class") != "publishable"
            ):
                errors.append("ETF writer was not fully publishable")
            if stage_report.get("status") != "success":
                errors.append("ETF writer refresh report is not successful")
    return errors


def audit_writer_health(
    runs: list[dict[str, Any]],
    *,
    sessions: list[str],
    observation_start: str,
    now: datetime,
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Map bad attempts to their in-window target, or the recent start session."""

    session_dates = [date.fromisoformat(value) for value in sessions]
    first_observed = date.fromisoformat(observation_start)
    errors_by_session: dict[str, list[str]] = {}
    global_errors: list[str] = []
    clean_maintenance: dict[str, list[dict[str, Any]]] = {stage: [] for stage in MAINTENANCE_STAGES}
    events: list[dict[str, Any]] = []
    for record in runs:
        stage = str(record.get("stage") or "")
        if stage not in WRITER_STAGES:
            continue
        started = parse_datetime(record.get("started_at"))
        finished = parse_datetime(record.get("finished_at"))
        strict_target = _strict_iso_date(record.get("target"))
        target_session = (
            strict_target
            if strict_target in sessions and date.fromisoformat(strict_target) >= first_observed
            else None
        )
        if started is None or started > now:
            reference = finished
            target_is_old = bool(
                strict_target and date.fromisoformat(strict_target) < first_observed
            )
            reference_is_old = bool(
                reference is not None
                and reference <= now
                and reference.astimezone(TAIPEI).date() < first_observed
            )
            # Only a truly historical row with a missing (not future) start and
            # no in-window/future finish may be discarded.  A future start or
            # current/future finish is itself current audit evidence.
            if started is None and (
                target_is_old
                and (reference is None or reference_is_old)
                or strict_target is None
                and reference_is_old
            ):
                continue
            timestamp_error = "writer start timestamp is missing or in the future"
            message = f"{stage} {record.get('run_id')}: {timestamp_error}"
            reset_session = target_session
            if reset_session is None and reference is not None and reference <= now:
                position = bisect.bisect_right(
                    session_dates,
                    reference.astimezone(TAIPEI).date(),
                ) - 1
                candidate = sessions[position] if position >= 0 else None
                if candidate is not None and date.fromisoformat(candidate) >= first_observed:
                    reset_session = candidate
            if reset_session is not None:
                errors_by_session.setdefault(reset_session, []).append(message)
            else:
                global_errors.append(message)
            events.append(
                {
                    "run_id": record.get("run_id"),
                    "stage": stage,
                    "started_at": record.get("started_at"),
                    "reset_session": reset_session,
                    "errors": [timestamp_error],
                }
            )
            continue
        local_started = started.astimezone(TAIPEI)
        # A corrupt old start must not hide an attempt that explicitly names a
        # session inside the acceptance window.  Prefer that target, then
        # require the start timestamp to imply the same official session.
        reference = started
        if local_started.date() < first_observed and target_session is None:
            if (
                finished is None
                or finished <= now
                and finished.astimezone(TAIPEI).date() < first_observed
            ):
                continue
            reference = finished
        position = (
            bisect.bisect_right(session_dates, reference.astimezone(TAIPEI).date()) - 1
            if reference is not None and reference <= now
            else -1
        )
        started_session = sessions[position] if position >= 0 else None
        mapped_session = target_session or started_session
        run_errors = _writer_run_errors(record, policy=policy, now=now)
        if target_session is not None and started_session != target_session:
            run_errors.append(
                "writer target contradicts the session implied by its start timestamp"
            )
        if record.get("status") == "running":
            run_errors.append("writer was left in running state after the acceptance lock was acquired")
        if mapped_session is None:
            if run_errors:
                labels = [
                    f"{stage} {record.get('run_id')}: {error}"
                    for error in sorted(set(run_errors))
                ]
                global_errors.extend(labels)
                events.append(
                    {
                        "run_id": record.get("run_id"),
                        "stage": stage,
                        "started_at": record.get("started_at"),
                        "reset_session": None,
                        "errors": sorted(set(run_errors)),
                    }
                )
            continue
        if run_errors:
            labels = [f"{stage} {record.get('run_id')}: {error}" for error in sorted(set(run_errors))]
            errors_by_session.setdefault(mapped_session, []).extend(labels)
            events.append(
                {
                    "run_id": record.get("run_id"),
                    "stage": stage,
                    "started_at": record.get("started_at"),
                    "reset_session": mapped_session,
                    "errors": sorted(set(run_errors)),
                }
            )
        elif stage in MAINTENANCE_STAGES:
            clean_maintenance[stage].append(_compact_run(record))
    return {
        "errors_by_session": errors_by_session,
        "global_errors": sorted(set(global_errors)),
        "events": events,
        "clean_maintenance": clean_maintenance,
    }


def _site_lineage_at(
    runs: list[dict[str, Any]],
    *,
    target: str,
    verified_at: datetime,
    policy: dict[str, Any],
) -> tuple[str | None, list[str]]:
    eligible: list[tuple[datetime, str]] = []
    errors: list[str] = []
    for record in runs:
        stage = str(record.get("stage") or "")
        if stage not in {"market-close", "full", "etf"} or record.get("target") != target:
            continue
        finished = parse_datetime(record.get("finished_at"))
        if not finished or finished > verified_at:
            continue
        report = _as_dict(record.get("report"))
        if (
            record.get("status") != "success"
            or record.get("publish_target") != "shadow"
            or not record.get("database_promoted")
            or not record.get("site_promoted")
            or record.get("malformed")
            or record.get("column_mismatches")
        ):
            continue
        candidate_errors = [
            *_site_errors(report, target=target, stage=stage, policy=policy),
            *_resource_errors(report, policy, expected_unit=f"twn-stock@{stage}.service"),
            *_storage_errors(report, policy),
        ]
        if stage == "full":
            candidate_errors.extend(_full_manifest_errors(report, target))
        if candidate_errors:
            errors.extend(f"{stage} lineage: {value}" for value in candidate_errors)
            continue
        candidate_hash = str(report.get("candidate_manifest_sha256") or "")
        if SHA256_RE.fullmatch(candidate_hash):
            eligible.append((finished, candidate_hash))
    if not eligible:
        return None, errors or ["no validated site deployment precedes the backup"]
    return max(eligible, key=lambda item: item[0])[1], errors


def _valid_backup(
    evidence: dict[str, Any],
    *,
    root: Path,
    target: str,
    after: datetime,
    minimum_stock_count: int,
    runs: list[dict[str, Any]],
    policy: dict[str, Any],
    now: datetime,
) -> list[str]:
    errors: list[str] = []
    verified = parse_datetime(evidence.get("verified_at"))
    evidence_committed = parse_datetime(evidence.get("evidence_committed_at"))
    restore_verified = parse_datetime(evidence.get("restore_verified_at"))
    next_midnight = datetime.combine(date.fromisoformat(target) + timedelta(days=1), time(0, 0), TAIPEI)
    grace_deadline = datetime.combine(date.fromisoformat(target) + timedelta(days=1), time(12, 0), TAIPEI)
    if (
        evidence.get("status") != "success"
        or restore_verified is None
        or restore_verified <= after
    ):
        errors.append("backup was not restore-verified after the session ETF run")
    if verified is None or restore_verified is None or verified < restore_verified:
        errors.append("backup final evidence does not postdate its isolated restore drill")
    if (
        evidence.get("evidence_commit_state") != "committed"
        or evidence_committed is None
        or verified is None
        or evidence_committed != verified
    ):
        errors.append("backup final evidence has no completed durable commit")
    if verified is not None and verified > now or restore_verified is not None and restore_verified > now:
        errors.append("backup verification timestamp is in the future")
    if restore_verified is not None and not (
        next_midnight <= restore_verified.astimezone(TAIPEI) <= grace_deadline
    ):
        errors.append("backup was not restore-verified during the next-morning grace window")
    if verified is not None and not (next_midnight <= verified.astimezone(TAIPEI) <= grace_deadline):
        errors.append("backup final evidence was not sealed during the next-morning grace window")
    if evidence.get("authority_target_date") != target:
        errors.append("backup authority target does not match the session")
    for key in (
        "database_sha256",
        "site_manifest_sha256",
        "authority_database_sha256",
        "authority_site_manifest_sha256",
    ):
        if not SHA256_RE.fullmatch(str(evidence.get(key) or "")):
            errors.append(f"backup {key} is missing or invalid")
    if evidence.get("authority_site_manifest_sha256") != evidence.get("site_manifest_sha256"):
        errors.append("backup restored site differs from the snapshotted site authority")
    for key in ("authority_database_release", "authority_site_release"):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", str(evidence.get(key) or "")):
            errors.append(f"backup {key} is missing or invalid")
    if verified is not None:
        expected_hash, lineage_errors = _site_lineage_at(
            runs,
            target=target,
            verified_at=verified,
            policy=policy,
        )
        if expected_hash is None:
            errors.extend(lineage_errors)
        elif evidence.get("site_manifest_sha256") != expected_hash:
            errors.append("backup site manifest does not match its final validated deployment lineage")
    site_contract = evidence.get("site_contract")
    exported_stock_count = _strict_nonneg_int(
        site_contract.get("exported_stock_count") if isinstance(site_contract, dict) else None
    )
    if exported_stock_count is None or exported_stock_count < minimum_stock_count:
        errors.append("backup restored site contract is incomplete")
    target_kline_stocks = _strict_nonneg_int(evidence.get("target_kline_stocks"))
    if target_kline_stocks is None or target_kline_stocks < int(policy["minimum_session_stocks"]):
        errors.append("backup restored database target K-line coverage is incomplete")
    required_stock_kline_count = _strict_nonneg_int(evidence.get("required_stock_kline_count"))
    if (
        evidence.get("required_stock_id") != "8358"
        or required_stock_kline_count is None
        or required_stock_kline_count < 1
    ):
        errors.append("backup restored database has no positive 8358 target K-line")
    elapsed = _finite_number(evidence.get("elapsed_seconds"))
    if elapsed is None or elapsed <= 0 or elapsed > float(policy["max_backup_seconds"]):
        errors.append("backup elapsed-time evidence is missing")
    errors.extend(
        f"backup resource: {value}"
        for value in _resource_errors(
            evidence,
            policy,
            expected_unit="twn-stock-backup.service",
        )
    )
    release_raw = str(evidence.get("backup_release") or "")
    try:
        backup_root_path = root / "backup"
        if backup_root_path.is_symlink():
            raise RuntimeError("backup root may not be a symlink")
        backup_root = backup_root_path.resolve(strict=True)
        release_path = Path(release_raw)
        evidence_file = str(evidence.get("_evidence_file") or "")
        if evidence_file and evidence_file != f"{release_path.name}.json":
            raise RuntimeError("backup evidence filename does not match its release")
        if release_path.is_symlink():
            raise RuntimeError("backup release may not be a symlink")
        release = release_path.resolve(strict=False)
        if release.parent != backup_root:
            raise RuntimeError("unsafe backup release")
    except (OSError, RuntimeError):
        errors.append("backup release is missing or outside the backup root")
    return errors


def _latest_backup_errors(
    evidence: dict[str, Any] | None,
    *,
    root: Path,
    current: dict[str, Any],
    now: datetime,
    policy: dict[str, Any],
    backups: list[dict[str, Any]] | None = None,
) -> tuple[list[str], bool]:
    """Check the newest restore drill against the authority currently served.

    ``pending`` is true only while a newly promoted healthy authority is still
    inside its next-morning backup grace period.  Historical session evidence
    is deliberately separate, so later duplicate backups cannot invalidate an
    already-observed trading session.
    """

    errors: list[str] = []
    if current.get("status") != "success":
        return ["current authority inspection did not succeed"], False
    authority_times = [
        parse_datetime(current.get("database_finished_at")),
        parse_datetime(current.get("site_finished_at")),
    ]
    if any(value is None for value in authority_times):
        return ["current authority lineage has no completion timestamp"], False
    authority_finished = max(value for value in authority_times if value is not None)
    local_finished = authority_finished.astimezone(TAIPEI)
    window_start = datetime.combine(local_finished.date() + timedelta(days=1), time(0, 0), TAIPEI)
    deadline = datetime.combine(local_finished.date() + timedelta(days=1), time(12, 0), TAIPEI)

    if evidence is None:
        return (["current authority has no restore-verified backup"], now.astimezone(TAIPEI) <= deadline)
    verified = parse_datetime(evidence.get("verified_at"))
    evidence_committed = parse_datetime(evidence.get("evidence_committed_at"))
    restore_verified = parse_datetime(evidence.get("restore_verified_at"))
    if evidence.get("status") != "success":
        errors.append("latest restore drill did not succeed")
    if (
        evidence.get("evidence_commit_state") != "committed"
        or evidence_committed is None
        or verified is None
        or evidence_committed != verified
    ):
        errors.append("latest restore drill has no completed durable evidence commit")
    if verified is None:
        errors.append("latest restore drill timestamp is missing or invalid")
    elif verified > now:
        errors.append("latest restore drill timestamp is in the future")
    if restore_verified is None:
        errors.append("latest isolated restore timestamp is missing or invalid")
    elif restore_verified > now:
        errors.append("latest isolated restore timestamp is in the future")
    if verified is not None and restore_verified is not None and verified < restore_verified:
        errors.append("latest final evidence predates its isolated restore drill")
    timing_errors: list[str] = []
    if restore_verified is not None and verified is not None:
        restore_local = restore_verified.astimezone(TAIPEI)
        verified_local = verified.astimezone(TAIPEI)
        restore_morning_start = datetime.combine(restore_local.date(), time(0, 0), TAIPEI)
        restore_morning_end = datetime.combine(restore_local.date(), time(12, 0), TAIPEI)
        if not (
            restore_morning_start <= restore_local <= restore_morning_end
            and restore_morning_start <= verified_local <= restore_morning_end
        ):
            timing_errors.append("latest restore drill was not completed in one scheduled morning window")
    if evidence.get("authority_target_date") != current.get("site_target_date"):
        errors.append("latest restore drill target does not match the current site authority")
    for key in (
        "database_sha256",
        "site_manifest_sha256",
        "authority_database_sha256",
        "authority_site_manifest_sha256",
    ):
        if not SHA256_RE.fullmatch(str(evidence.get(key) or "")):
            errors.append(f"latest restore drill {key} is missing or invalid")
    if evidence.get("authority_site_manifest_sha256") != evidence.get("site_manifest_sha256"):
        errors.append("latest restored site differs from its snapshotted source authority")
    for key in ("authority_database_release", "authority_site_release"):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", str(evidence.get(key) or "")):
            errors.append(f"latest restore drill {key} is missing or invalid")
    latest_site_contract = evidence.get("site_contract")
    latest_exported_stock_count = _strict_nonneg_int(
        latest_site_contract.get("exported_stock_count")
        if isinstance(latest_site_contract, dict)
        else None
    )
    if latest_exported_stock_count is None or latest_exported_stock_count < int(
        policy["minimum_stock_count"]
    ):
        errors.append("latest restored site contract is incomplete")
    latest_target_kline_stocks = _strict_nonneg_int(evidence.get("target_kline_stocks"))
    if latest_target_kline_stocks is None or latest_target_kline_stocks < int(
        policy["minimum_session_stocks"]
    ):
        errors.append("latest restored database target K-line coverage is incomplete")
    latest_req_kline_count = _strict_nonneg_int(evidence.get("required_stock_kline_count"))
    if (
        evidence.get("required_stock_id") != "8358"
        or latest_req_kline_count is None
        or latest_req_kline_count < 1
    ):
        errors.append("latest restored database has no positive 8358 target K-line")
    elapsed = _finite_number(evidence.get("elapsed_seconds"))
    if elapsed is None or elapsed <= 0 or elapsed > float(policy["max_backup_seconds"]):
        errors.append("latest restore drill elapsed-time evidence is missing")
    errors.extend(
        f"latest backup resource: {value}"
        for value in _resource_errors(
            evidence,
            policy,
            expected_unit="twn-stock-backup.service",
        )
    )
    if errors:
        return sorted(set(errors)), False

    hashes_match = (
        evidence.get("authority_database_sha256") == current.get("database_sha256")
        and evidence.get("authority_site_manifest_sha256") == current.get("site_manifest_sha256")
        and evidence.get("site_manifest_sha256") == current.get("site_manifest_sha256")
        and evidence.get("authority_database_release") == current.get("database_release")
        and evidence.get("authority_site_release") == current.get("site_release")
    )
    proof_candidates = list(backups or [])
    if evidence not in proof_candidates:
        proof_candidates.append(evidence)

    def is_first_morning_proof(candidate: dict[str, Any]) -> bool:
        candidate_verified = parse_datetime(candidate.get("verified_at"))
        candidate_committed = parse_datetime(candidate.get("evidence_committed_at"))
        candidate_restore = parse_datetime(candidate.get("restore_verified_at"))
        candidate_elapsed = _finite_number(candidate.get("elapsed_seconds"))
        candidate_hashes_match = (
            candidate.get("authority_database_sha256") == current.get("database_sha256")
            and candidate.get("authority_site_manifest_sha256") == current.get("site_manifest_sha256")
            and candidate.get("site_manifest_sha256") == current.get("site_manifest_sha256")
            and candidate.get("authority_database_release") == current.get("database_release")
            and candidate.get("authority_site_release") == current.get("site_release")
        )
        cand_site_contract = candidate.get("site_contract")
        cand_exported_stocks = _strict_nonneg_int(
            cand_site_contract.get("exported_stock_count")
            if isinstance(cand_site_contract, dict)
            else None
        )
        cand_target_kline_stocks = _strict_nonneg_int(candidate.get("target_kline_stocks"))
        cand_req_kline_count = _strict_nonneg_int(candidate.get("required_stock_kline_count"))
        return bool(
            candidate.get("status") == "success"
            and candidate.get("evidence_commit_state") == "committed"
            and candidate_verified is not None
            and candidate_committed == candidate_verified
            and candidate_restore is not None
            and authority_finished < candidate_restore <= candidate_verified <= now
            and window_start <= candidate_restore.astimezone(TAIPEI) <= deadline
            and window_start <= candidate_verified.astimezone(TAIPEI) <= deadline
            and candidate_hashes_match
            and candidate.get("authority_target_date") == current.get("site_target_date")
            and cand_exported_stocks is not None
            and cand_exported_stocks >= int(policy["minimum_stock_count"])
            and cand_target_kline_stocks is not None
            and cand_target_kline_stocks >= int(policy["minimum_session_stocks"])
            and candidate.get("required_stock_id") == "8358"
            and cand_req_kline_count is not None
            and cand_req_kline_count >= 1
            and candidate_elapsed is not None
            and 0 < candidate_elapsed <= float(policy["max_backup_seconds"])
            and not _resource_errors(
                candidate,
                policy,
                expected_unit="twn-stock-backup.service",
            )
        )

    has_first_morning_proof = any(is_first_morning_proof(candidate) for candidate in proof_candidates)
    if (
        verified is None
        or verified <= authority_finished
        or not hashes_match
        or timing_errors
        or not has_first_morning_proof
    ):
        if now.astimezone(TAIPEI) <= deadline:
            return ["current authority is awaiting its next-morning exact restore drill"], True
        errors.extend(timing_errors)
        if verified is None or verified <= authority_finished:
            errors.append("latest restore drill does not postdate the current authority")
        if not hashes_match:
            errors.append("latest restore drill hashes do not match the current DB/site authority")
        if not has_first_morning_proof:
            errors.append("current authority has no exact restore drill in its first next-morning window")
    try:
        backup_root_path = root / "backup"
        if backup_root_path.is_symlink() or not backup_root_path.is_dir():
            raise RuntimeError("backup root is unsafe")
        backup_root = backup_root_path.resolve(strict=True)
        release_path = Path(str(evidence.get("backup_release") or ""))
        if release_path.is_symlink():
            raise RuntimeError("latest backup release may not be a symlink")
        release = release_path.resolve(strict=True)
        if release.parent != backup_root or not release.is_dir():
            raise RuntimeError("latest backup release is unsafe")
    except (OSError, RuntimeError):
        errors.append("latest restore-tested backup release is missing or outside the backup root")
    return sorted(set(errors)), False


def evaluate_session(
    target: str,
    *,
    authority_count: int,
    runs: list[dict[str, Any]],
    backups: list[dict[str, Any]],
    root: Path,
    now: datetime,
    policy: dict[str, Any],
    external_errors: list[str] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "target_date": target,
        "authority_stock_count": authority_count,
        "stages": {},
        "core_valid": False,
        "backup_status": "missing",
        "valid": False,
        "terminal": False,
        "pending_stages": [],
        "errors": [],
    }
    errors: list[str] = list(external_errors or [])
    terminal = bool(external_errors)
    if authority_count < int(policy["minimum_session_stocks"]):
        errors.append("authority has insufficient valid four-digit K-lines for this official session")
        if now.astimezone(TAIPEI) > _deadline(target, "market-close"):
            terminal = True

    selected: dict[str, dict[str, Any]] = {}
    for stage in STAGE_POLICY:
        candidates = [row for row in runs if row.get("stage") == stage and row.get("target") == target]
        hard_failures: list[str] = []
        for row in runs:
            started = parse_datetime(row.get("started_at"))
            if (
                row.get("stage") == stage
                and row.get("publish_target") == "shadow"
                and started
                and started.astimezone(TAIPEI).date().isoformat() == target
                and row.get("target") != target
            ):
                hard_failures.append(f"{stage} attempted to publish a drifted or malformed target")
        for row in candidates:
            report = _as_dict(row.get("report"))
            row_status = row.get("status")
            if not isinstance(row_status, str) or row_status not in {"success", "running"}:
                hard_failures.append(f"{stage} recorded a non-successful writer attempt")
            if report.get("cloudflare_rollback"):
                hard_failures.append(f"{stage} attempted a Cloudflare rollback")
            resource = _as_dict(report.get("resource_usage"))
            if (_finite_number(resource.get("oom_count")) or 0) != 0 or (
                _finite_number(resource.get("oom_kill_count")) or 0
            ) != 0:
                hard_failures.append(f"{stage} recorded an OOM event")
            if row.get("status") == "success" and row.get("publish_target") == "shadow":
                for resource_error in _resource_errors(
                    report,
                    policy,
                    expected_unit=f"twn-stock@{stage}.service",
                ):
                    hard_failures.append(f"{stage} successful run resource gate: {resource_error}")
                for storage_error in _storage_errors(report, policy):
                    hard_failures.append(f"{stage} successful run storage gate: {storage_error}")
                lock_wait = _finite_number(report.get("lock_wait_seconds"))
                if lock_wait is None or lock_wait < 0 or lock_wait > float(policy["max_lock_wait_seconds"]):
                    hard_failures.append(f"{stage} successful run lock-wait evidence failed")
                elapsed = _finite_number(report.get("elapsed_seconds"))
                if elapsed is None or elapsed <= 0 or (
                    stage == "full" and elapsed > float(policy["max_full_seconds"])
                ):
                    hard_failures.append(f"{stage} successful run elapsed-time evidence failed")
            if row.get("status") == "running" and now.astimezone(TAIPEI) > _deadline(target, stage):
                hard_failures.append(f"{stage} has a stale running record after its deadline")
            if stage == "etf" and row.get("status") == "cacheable_partial":
                hard_failures.append("ETF ended with cacheable_partial after the daily attempts")
        eligible: list[tuple[datetime, dict[str, Any]]] = []
        rejection_samples: list[str] = []
        for row in candidates:
            row_errors = _stage_errors(row, target=target, policy=policy, now=now)
            if row_errors:
                rejection_samples.extend(row_errors)
                continue
            finished = parse_datetime(row.get("finished_at"))
            if finished:
                eligible.append((finished, row))
        if hard_failures:
            errors.extend(hard_failures)
            terminal = True
        if not eligible:
            errors.append(f"{stage} has no qualifying shadow run before its deadline")
            deadline_passed = now.astimezone(TAIPEI) > _deadline(target, stage)
            if deadline_passed:
                terminal = True
            else:
                result["pending_stages"].append(stage)
            result["stages"][stage] = {
                "status": "missing_or_invalid",
                "deadline_passed": deadline_passed,
                "errors": sorted(set(rejection_samples))[:12],
            }
        else:
            # The latest qualifying deployment is the authority that the
            # next-morning backup must reproduce exactly.
            _, chosen = max(eligible, key=lambda item: item[0])
            selected[stage] = chosen
            result["stages"][stage] = {"status": "valid", **_compact_run(chosen)}

    intervals = []
    for stage, row in selected.items():
        started = parse_datetime(row.get("started_at"))
        finished = parse_datetime(row.get("finished_at"))
        if started and finished:
            intervals.append((started, finished, stage))
    intervals.sort()
    for (_, previous_end, previous_stage), (current_start, _, current_stage) in zip(intervals, intervals[1:]):
        if current_start < previous_end:
            errors.append(f"selected writer intervals overlap: {previous_stage}/{current_stage}")
            terminal = True

    result["core_valid"] = not errors and len(selected) == len(STAGE_POLICY)
    if result["core_valid"]:
        etf_finished = parse_datetime(selected["etf"].get("finished_at"))
        assert etf_finished is not None
        matching = []
        backup_rejections: list[str] = []
        for evidence in backups:
            if evidence.get("authority_target_date") != target:
                continue
            backup_errors = _valid_backup(
                evidence,
                root=root,
                target=target,
                after=etf_finished,
                minimum_stock_count=int(policy["minimum_stock_count"]),
                runs=runs,
                policy=policy,
                now=now,
            )
            if backup_errors:
                backup_rejections.extend(backup_errors)
            else:
                verified = parse_datetime(evidence.get("verified_at"))
                if verified:
                    matching.append((verified, evidence))
        if matching:
            _, evidence = max(matching, key=lambda item: item[0])
            result["backup_status"] = "valid"
            result["backup"] = {
                "evidence_file": evidence.get("_evidence_file"),
                "verified_at": evidence.get("verified_at"),
                "backup_release": evidence.get("backup_release"),
                "database_sha256": evidence.get("database_sha256"),
                "site_manifest_sha256": evidence.get("site_manifest_sha256"),
            }
            result["valid"] = True
        else:
            backup_grace = datetime.combine(
                date.fromisoformat(target) + timedelta(days=1), time(12, 0), TAIPEI
            )
            if now.astimezone(TAIPEI) <= backup_grace:
                result["backup_status"] = "pending"
            else:
                result["backup_status"] = "overdue"
                errors.append("no qualifying isolated-restore backup arrived within the grace period")
                terminal = True
            if backup_rejections:
                result["backup_errors"] = sorted(set(backup_rejections))[:12]
    result["terminal"] = terminal
    result["errors"] = sorted(set(errors))
    return result


def build_report(
    *,
    root: Path,
    now: datetime,
    calendar_rows: list[dict[str, Any]],
    calendar_evidence: dict[str, Any],
    runs: list[dict[str, Any]],
    backups: list[dict[str, Any]],
    last_backup: dict[str, Any] | None,
    policy: dict[str, Any],
    current_authority: dict[str, Any] | None = None,
) -> dict[str, Any]:
    history_count = max(int(policy["required_sessions"]) + 10, 20)
    sessions = expected_market_sessions(calendar_rows, now=now, count=history_count)
    counts = load_authority_session_counts(root / "db" / "current" / "chip_strategy.db", sessions)
    latest_commit_errors = _latest_backup_commit_errors(backups, last_backup)
    observation_markers = [
        record
        for record in runs
        if record.get("stage") == "market-close"
        and record.get("publish_target") == "shadow"
    ]
    observation_candidates = sorted(
        {
            target
            for record in observation_markers
            if (target := _strict_iso_date(record.get("target"))) is not None
            and target <= sessions[-1]
        }
    )
    if not observation_markers:
        return {
            "schema_version": 1,
            "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "status": "invalid" if latest_commit_errors else "collecting",
            "expected_latest_session": sessions[-1],
            "observation_start_session": None,
            "required_sessions": sessions[-int(policy["required_sessions"]) :],
            "consecutive_valid_sessions": 0,
            "policy": {
                **policy,
                "calendar_authority": "TWSE official holiday schedule",
                "legacy_production_comparator": "non_blocking_while_github_billing_is_exhausted",
            },
            "calendar": calendar_evidence,
            "sessions": [],
            "resets": [],
            "writer_health": {
                "status": "awaiting_first_market_close_shadow_session",
                "events": [],
                "maintenance_success_counts": {stage: 0 for stage in sorted(MAINTENANCE_STAGES)},
            },
            "resource_summary": {"maximum_memory_peak_ratio": None},
            "storage_summary": {"minimum_free_gb": None},
            "backup_summary": {
                "historical_reports": len(backups),
                "latest_report_present": last_backup is not None,
            },
            "current_authority": current_authority,
            "errors": latest_commit_errors,
        }

    # Once any shadow market-close writer has existed, the observation cannot
    # silently revert to the never-started state merely because its last target
    # aged beyond the bounded session detail window.  A malformed/future-only
    # marker likewise starts a conservative window so its audit errors remain
    # visible instead of returning a successful ``collecting`` report.
    observation_start = observation_candidates[0] if observation_candidates else sessions[0]

    observed_sessions = [value for value in sessions if value >= observation_start]
    writer_health = audit_writer_health(
        runs,
        sessions=sessions,
        observation_start=observation_start,
        now=now,
        policy=policy,
    )
    evaluated = [
        evaluate_session(
            target,
            authority_count=counts.get(target, 0),
            runs=runs,
            backups=backups,
            root=root,
            now=now,
            policy=policy,
            external_errors=(writer_health["errors_by_session"].get(target) or []),
        )
        for target in observed_sessions
    ]
    latest = evaluated[-1]
    suffix = 0
    completed = evaluated[:-1] if latest.get("backup_status") == "pending" else evaluated
    for item in reversed(completed):
        if not item.get("valid"):
            break
        suffix += 1

    if latest.get("valid") and suffix >= int(policy["required_sessions"]):
        status = "ready"
    elif latest.get("backup_status") == "pending" and latest.get("core_valid"):
        status = "collecting"
    elif latest.get("valid"):
        status = "collecting"
    elif latest.get("terminal"):
        status = "invalid"
    else:
        status = "collecting"

    window = evaluated[-max(int(policy["required_sessions"]) + 2, 7) :]
    errors = list(latest.get("errors") or []) if status == "invalid" else []
    if latest_commit_errors:
        status = "invalid"
        errors.extend(latest_commit_errors)
    if writer_health["global_errors"]:
        status = "invalid"
        errors.extend(writer_health["global_errors"])
    valid_tail = completed[-suffix:] if suffix else []
    prospective_tail = valid_tail[-int(policy["required_sessions"]) :]
    tail_start = prospective_tail[0]["target_date"] if prospective_tail else latest["target_date"]
    maintenance_counts = {
        stage: sum(
            1
            for run in writer_health["clean_maintenance"].get(stage, [])
            if parse_datetime(run.get("started_at"))
            and parse_datetime(run.get("started_at")).astimezone(TAIPEI).date()
            >= date.fromisoformat(tail_start)
        )
        for stage in sorted(MAINTENANCE_STAGES)
    }
    missing_maintenance = [stage for stage, count in maintenance_counts.items() if count < 1]
    if status == "ready":
        if missing_maintenance:
            status = "collecting"
        elif current_authority is not None:
            latest_errors, current_backup_pending = _latest_backup_errors(
                last_backup,
                root=root,
                current=current_authority,
                now=now,
                policy=policy,
                backups=backups,
            )
            if current_backup_pending:
                status = "collecting"
            elif latest_errors:
                status = "invalid"
                errors.extend(latest_errors)
            elif current_authority.get("remote_verified") is not True:
                # The caller performs the exact remote check only once all
                # other gates are ready, then rebuilds this report.
                pass
            elif _as_dict(current_authority.get("remote_smoke")).get("ok") is not True:
                status = "invalid"
                errors.append("current Oracle shadow remote contract did not pass")
        elif not policy.get("require_current_authority"):
            # Pure unit/integration callers may omit the fully inspected
            # authority object, but an available current manifest still may
            # not drift from the newest restore evidence.
            current_manifest = root / "site" / "current" / "static-api" / "_manifest.json"
            if current_manifest.is_file() and last_backup is not None:
                if _sha256_file(current_manifest) != last_backup.get("site_manifest_sha256"):
                    status = "invalid"
                    errors.append("current site authority manifest drifted from restore evidence")

    if status == "ready" and current_authority is not None:
        if current_authority.get("site_manifest_sha256") != (
            _as_dict(current_authority.get("remote_smoke")).get("manifest_sha256")
            if current_authority.get("remote_verified") is True
            else current_authority.get("site_manifest_sha256")
        ):
            status = "invalid"
            errors.append("current local and remote manifest hashes differ")

    valid_window = prospective_tail
    memory_peaks = [
        float(stage.get("memory_peak_ratio") or 0)
        for item in valid_window
        for stage in item.get("stages", {}).values()
        if stage.get("status") == "valid"
    ]
    free_space = [
        float(stage.get("storage_free_gb") or 0)
        for item in valid_window
        for stage in item.get("stages", {}).values()
        if stage.get("status") == "valid"
    ]
    return {
        "schema_version": 1,
        "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
        "expected_latest_session": latest["target_date"],
        "observation_start_session": observation_start,
        "required_sessions": sessions[-int(policy["required_sessions"]) :],
        "consecutive_valid_sessions": suffix,
        "policy": {
            **policy,
            "calendar_authority": "TWSE official holiday schedule",
            "legacy_production_comparator": "non_blocking_while_github_billing_is_exhausted",
        },
        "calendar": calendar_evidence,
        "sessions": window,
        "resets": [
            {"target_date": item["target_date"], "errors": item.get("errors") or []}
            for item in evaluated
            if not item.get("valid") and item.get("backup_status") != "pending"
        ][-5:],
        "writer_health": {
            "status": (
                "ready"
                if not missing_maintenance
                and not writer_health["events"]
                and not writer_health["global_errors"]
                else "not_ready"
            ),
            "events": writer_health["events"][-20:],
            "global_errors": writer_health["global_errors"],
            "maintenance_success_counts": maintenance_counts,
            "missing_maintenance_success": missing_maintenance,
        },
        "resource_summary": {"maximum_memory_peak_ratio": max(memory_peaks, default=None)},
        "storage_summary": {"minimum_free_gb": min(free_space, default=None)},
        "backup_summary": {
            "historical_reports": len(backups),
            "latest_report_present": last_backup is not None,
        },
        "current_authority": current_authority,
        "needs_remote_verification": bool(
            status == "ready"
            and current_authority is not None
            and current_authority.get("remote_verified") is not True
        ),
        "needs_current_authority_inspection": bool(
            status == "ready"
            and current_authority is None
            and policy.get("require_current_authority")
        ),
        "errors": sorted(set(errors)),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Oracle five-session shadow acceptance gate")
    parser.add_argument("mode", nargs="?", choices=["collect", "require-ready"], default="collect")
    parser.add_argument("--root", type=Path, default=Path(os.getenv("TWN_STOCK_DATA_ROOT", "/srv/twn-stock")))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--required-sessions", type=int, default=int(os.getenv("TWN_STOCK_SHADOW_REQUIRED_SESSIONS", "5")))
    parser.add_argument("--expected-ocpus", type=int, default=int(os.getenv("TWN_STOCK_EXPECTED_OCPUS", "0")))
    parser.add_argument("--expected-memory-gb", type=float, default=float(os.getenv("TWN_STOCK_EXPECTED_MEMORY_GB", "0")))
    parser.add_argument("--now", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not 5 <= args.required_sessions <= 20:
        raise SystemExit("required sessions must be between 5 and 20")
    if (
        args.expected_ocpus <= 0
        or not math.isfinite(args.expected_memory_gb)
        or args.expected_memory_gb < 6
    ):
        raise SystemExit("root-controlled TWN_STOCK_EXPECTED_OCPUS/MEMORY_GB are required")
    minimum_free_gb = _finite_number(os.getenv("TWN_STOCK_MIN_FREE_GB", "8"))
    if minimum_free_gb is None or minimum_free_gb < 8:
        raise SystemExit("root-controlled TWN_STOCK_MIN_FREE_GB must be finite and at least 8")
    shadow_url = os.getenv(
        "CLOUDFLARE_SHADOW_URL",
        "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
    ).rstrip("/")
    try:
        parsed_shadow_url = urlsplit(shadow_url)
        shadow_port = parsed_shadow_url.port
    except ValueError as exc:
        raise SystemExit("root-controlled CLOUDFLARE_SHADOW_URL must be an HTTPS origin URL") from exc
    if (
        parsed_shadow_url.scheme != "https"
        or not parsed_shadow_url.hostname
        or parsed_shadow_url.username is not None
        or parsed_shadow_url.password is not None
        or shadow_port not in {None, 443}
        or parsed_shadow_url.path not in {"", "/"}
        or parsed_shadow_url.query
        or parsed_shadow_url.fragment
    ):
        raise SystemExit("root-controlled CLOUDFLARE_SHADOW_URL must be an HTTPS origin URL")
    now = parse_datetime(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        raise SystemExit("--now must be an ISO datetime")
    root = args.root.resolve()
    output = args.output or root / "state" / "shadow-acceptance.json"
    policy = {
        "required_sessions": args.required_sessions,
        "minimum_session_stocks": 1800,
        "minimum_stock_count": 1800,
        "minimum_free_gb": minimum_free_gb,
        "expected_ocpus": args.expected_ocpus,
        "expected_memory_gb": args.expected_memory_gb,
        "max_memory_peak_ratio": 0.90,
        "max_swap_peak_bytes": GIB,
        "max_lock_wait_seconds": 5.0,
        "max_full_seconds": 7500.0,
        "max_backup_seconds": 7200.0,
        "require_current_authority": True,
        "shadow_url": shadow_url,
        "deadlines_taipei": {
            stage: values["deadline"].isoformat(timespec="minutes")
            for stage, values in STAGE_POLICY.items()
        },
    }
    try:
        validate_data_root(root)
        validate_acceptance_layout(root)
        with exclusive_lock(root / "locks" / "pipeline.lock"):
            calendar_rows, calendar_evidence = load_official_calendar(
                root / "state" / "twse-holiday-calendar.json",
                now=now,
            )
            runs = load_pipeline_runs(
                root / "state" / "ops.db",
                since=now - timedelta(days=120),
            )
            backups, last_backup = load_backup_evidence(root)
            report = build_report(
                root=root,
                now=now,
                calendar_rows=calendar_rows,
                calendar_evidence=calendar_evidence,
                runs=runs,
                backups=backups,
                last_backup=last_backup,
                policy=policy,
            )
            expected_latest_session = _strict_iso_date(report.get("expected_latest_session"))
            if (
                report.get("needs_current_authority_inspection")
                or report.get("needs_remote_verification")
            ) and expected_latest_session is None:
                raise RuntimeError("acceptance report has no strict latest official session")
            if report.get("needs_current_authority_inspection"):
                current_authority = inspect_current_authority(
                    root,
                    runs=runs,
                    policy=policy,
                    verify_remote=False,
                    expected_latest_session=expected_latest_session,
                    now=now,
                )
                report = build_report(
                    root=root,
                    now=now,
                    calendar_rows=calendar_rows,
                    calendar_evidence=calendar_evidence,
                    runs=runs,
                    backups=backups,
                    last_backup=last_backup,
                    policy=policy,
                    current_authority=current_authority,
                )
            if report.get("needs_remote_verification"):
                current_authority = inspect_current_authority(
                    root,
                    runs=runs,
                    policy=policy,
                    verify_remote=True,
                    expected_latest_session=expected_latest_session,
                    now=now,
                )
                report = build_report(
                    root=root,
                    now=now,
                    calendar_rows=calendar_rows,
                    calendar_evidence=calendar_evidence,
                    runs=runs,
                    backups=backups,
                    last_backup=last_backup,
                    policy=policy,
                    current_authority=current_authority,
                )
            atomic_write_json(output, report)
    except Exception as exc:
        report = {
            "schema_version": 1,
            "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "status": "invalid",
            "errors": [str(exc)[:2000]],
        }
        with contextlib.suppress(OSError):
            atomic_write_json(output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.mode == "require-ready":
        return 0 if report.get("status") == "ready" else 1
    return 1 if report.get("status") == "invalid" else 0


if __name__ == "__main__":
    raise SystemExit(main())
