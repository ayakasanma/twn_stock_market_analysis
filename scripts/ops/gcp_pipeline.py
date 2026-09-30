#!/usr/bin/env python3
"""Run the stock authority pipeline as a transactional Cloud Run Job.

Cloud Storage is the durable authority.  A job reconstructs the exact current
DB/site/state release on its dedicated ephemeral ext4 disk, acquires a
generation-matched global lease, runs the already-hardened local candidate
pipeline, uploads immutable artifacts, and advances ``authority/current.json``
with compare-and-swap.  Failed candidates never advance the pointer.

This wrapper is intentionally separate from the OCI CLI.  The persistent-host
entry point therefore continues to require the UUID-bound ext4 mount sentinel.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Protocol

from scripts.ops import audit_full_history_migration, oci_pipeline, reconcile_history
from scripts.ops.mainforce_window import (
    MainforceWindowError,
    is_mainforce_window_child,
    mainforce_lease_expiry_utc,
    supervise_mainforce,
)
from scripts.ops.restore_authority_bundle import (
    BundleError,
    MAX_DATABASE_BYTES,
    MAX_SITE_BYTES,
    MAX_SITE_FILES,
    MAX_SITE_TAR_BYTES,
    decompress_zstd,
    restore_bundle,
    run_zstd_test,
    safe_extract_site,
    sha256_file,
    validate_bundle,
    validate_database as validate_bootstrap_database,
    validate_site_skeleton,
)


POINTER_KEY = "authority/current.json"
LEASE_KEY = "authority/writer-lease.json"
PRODUCTION_CUTOVER_KEY = "evidence/cutover/production.json"
FULL_HISTORY_EVIDENCE_PREFIX = "evidence/migration/full-history-v2/"
WRITER_ATTEMPT_PREFIX = "evidence/writer-attempts"
PIPELINE_IMAGE_RE = re.compile(r"^\S+@sha256:[0-9a-f]{64}$")
WRITER_SCHEDULE_POLICY = "gcp-shadow-writer-slots"
WRITER_SCHEDULE_POLICY_VERSION = 2
WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION = "2026-08-12"
PRELOADED_PREFIX = "bootstrap/preloaded"
HOSTED_CHECKPOINT_PREFIX_RE = re.compile(
    r"^bootstrap/hosted-checkpoints/[0-9]+-[1-9][0-9]*$"
)
HOSTED_CHECKPOINT_FILES = {
    "SHA256SUMS",
    "authority.json",
    "chip_strategy.db.zst",
    "site.tar.zst",
}
RECONCILIATION_STAGE = "hosted-reconcile"
SCHEMA_VERSION = 1
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RELEASE_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{8}$")
RECONCILIATION_EVIDENCE_RE = re.compile(
    r"^evidence/reconciliation/"
    r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{8}/[0-9a-f]{64}\.json$"
)
STAGES = (
    "market-close",
    "mainforce",
    "full",
    "etf",
    "kline-backfill",
    "mainforce-backfill",
)


class AuthorityError(RuntimeError):
    """An authority/lease/object contract was violated."""


class GenerationConflict(AuthorityError):
    """A conditional object operation observed a different generation."""


@dataclass(frozen=True)
class StoredObject:
    key: str
    sha256: str
    size: int

    def as_dict(self) -> dict[str, object]:
        return {"key": self.key, "sha256": self.sha256, "size": self.size}


class ObjectStore(Protocol):
    def download_file(self, key: str, destination: Path) -> int: ...

    def upload_file(
        self,
        key: str,
        source: Path,
        *,
        if_generation_match: int | None = None,
        content_type: str | None = None,
    ) -> int: ...

    def read_json(self, key: str) -> tuple[dict[str, Any], int]: ...

    def read_bytes(self, key: str) -> tuple[bytes, int]: ...

    def write_json(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        if_generation_match: int | None = None,
    ) -> int: ...

    def write_bytes(
        self,
        key: str,
        payload: bytes,
        *,
        if_generation_match: int | None = None,
        content_type: str | None = None,
    ) -> int: ...

    def delete(self, key: str, *, if_generation_match: int | None = None) -> None: ...

    def list_objects(self, prefix: str) -> list[tuple[str, int]]: ...


class GCSObjectStore:
    """Small generation-aware adapter around google-cloud-storage."""

    def __init__(self, bucket_name: str) -> None:
        try:
            from google.api_core.exceptions import NotFound, PreconditionFailed
            from google.cloud import storage
        except ImportError as exc:  # pragma: no cover - production image gate
            raise AuthorityError("google-cloud-storage is required") from exc
        self._not_found = NotFound
        self._precondition_failed = PreconditionFailed
        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket_name)

    def _translate(self, exc: Exception) -> None:
        if isinstance(exc, self._precondition_failed):
            raise GenerationConflict(str(exc)) from exc
        raise exc

    def download_file(self, key: str, destination: Path) -> int:
        destination.parent.mkdir(parents=True, exist_ok=True)
        blob = self._bucket.blob(key)
        try:
            blob.download_to_filename(str(destination))
        except Exception as exc:  # pragma: no cover - network adapter
            self._translate(exc)
        return int(destination.stat().st_size)

    def upload_file(
        self,
        key: str,
        source: Path,
        *,
        if_generation_match: int | None = None,
        content_type: str | None = None,
    ) -> int:
        blob = self._bucket.blob(key)
        try:
            blob.upload_from_filename(
                str(source),
                if_generation_match=if_generation_match,
                content_type=content_type,
                timeout=1800,
            )
        except Exception as exc:  # pragma: no cover - network adapter
            self._translate(exc)
        if blob.generation is None:
            blob.reload()
        return int(blob.generation)

    def read_json(self, key: str) -> tuple[dict[str, Any], int]:
        raw, generation = self.read_bytes(key)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuthorityError(f"object is not valid JSON: {key}") from exc
        if not isinstance(payload, dict):
            raise AuthorityError(f"JSON object must be a mapping: {key}")
        return payload, generation

    def read_bytes(self, key: str) -> tuple[bytes, int]:
        blob = self._bucket.blob(key)
        try:
            blob.reload()
            generation = int(blob.generation)
            raw = blob.download_as_bytes(if_generation_match=generation)
        except Exception as exc:  # pragma: no cover - network adapter
            if isinstance(exc, self._not_found):
                raise FileNotFoundError(key) from exc
            self._translate(exc)
        return raw, generation

    def write_json(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        if_generation_match: int | None = None,
    ) -> int:
        return self.write_bytes(
            key,
            canonical_json(payload),
            if_generation_match=if_generation_match,
            content_type="application/json; charset=utf-8",
        )

    def write_bytes(
        self,
        key: str,
        payload: bytes,
        *,
        if_generation_match: int | None = None,
        content_type: str | None = None,
    ) -> int:
        blob = self._bucket.blob(key)
        try:
            blob.upload_from_string(
                payload,
                content_type=content_type,
                if_generation_match=if_generation_match,
            )
        except Exception as exc:  # pragma: no cover - network adapter
            self._translate(exc)
        if blob.generation is None:
            blob.reload()
        return int(blob.generation)

    def delete(self, key: str, *, if_generation_match: int | None = None) -> None:
        try:
            self._bucket.blob(key).delete(if_generation_match=if_generation_match)
        except Exception as exc:  # pragma: no cover - network adapter
            if isinstance(exc, self._not_found):
                return
            self._translate(exc)

    def list_objects(self, prefix: str) -> list[tuple[str, int]]:
        rows: list[tuple[str, int]] = []
        for blob in self._client.list_blobs(self._bucket, prefix=prefix):
            if blob.generation is None:
                blob.reload()
            rows.append((str(blob.name), int(blob.generation)))
        return rows


def canonical_json(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc(value: object, *, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise AuthorityError(f"{label} is not a valid timestamp") from exc
    if parsed.tzinfo is None:
        raise AuthorityError(f"{label} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _artifact(payload: object, *, label: str) -> StoredObject:
    if not isinstance(payload, dict):
        raise AuthorityError(f"{label} artifact is missing")
    key = str(payload.get("key") or "")
    digest = str(payload.get("sha256") or "")
    try:
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise AuthorityError(f"{label} artifact size is invalid") from exc
    if not key.startswith("authority/releases/") or ".." in key or not SHA256_RE.fullmatch(digest) or size <= 0:
        raise AuthorityError(f"{label} artifact contract is invalid")
    return StoredObject(key=key, sha256=digest, size=size)


def _validate_history_sources(payload: object) -> dict[str, Any] | None:
    if payload is None:
        return None
    if not isinstance(payload, dict) or set(payload) != {"hosted_checkpoints"}:
        raise AuthorityError("authority history_sources contract is invalid")
    checkpoints = payload.get("hosted_checkpoints")
    if not isinstance(checkpoints, list) or not checkpoints:
        raise AuthorityError("authority hosted checkpoint history is empty")
    prefixes: set[str] = set()
    for checkpoint in checkpoints:
        if not isinstance(checkpoint, dict) or set(checkpoint) != {
            "prefix",
            "source_database_sha256",
            "objects",
            "reconciliation_evidence",
        }:
            raise AuthorityError("authority hosted checkpoint binding is malformed")
        prefix = str(checkpoint.get("prefix") or "")
        if not HOSTED_CHECKPOINT_PREFIX_RE.fullmatch(prefix) or prefix in prefixes:
            raise AuthorityError("authority hosted checkpoint prefix is invalid or duplicated")
        prefixes.add(prefix)
        if not SHA256_RE.fullmatch(str(checkpoint.get("source_database_sha256") or "")):
            raise AuthorityError("authority hosted checkpoint database hash is invalid")
        objects = checkpoint.get("objects")
        if not isinstance(objects, list) or len(objects) != len(HOSTED_CHECKPOINT_FILES):
            raise AuthorityError("authority hosted checkpoint object binding is incomplete")
        observed: set[str] = set()
        for row in objects:
            if not isinstance(row, dict) or set(row) != {
                "key",
                "generation",
                "sha256",
                "size",
            }:
                raise AuthorityError("authority hosted checkpoint object is malformed")
            key = str(row.get("key") or "")
            name = key.rsplit("/", 1)[-1]
            observed.add(name)
            if (
                key != f"{prefix}/{name}"
                or name not in HOSTED_CHECKPOINT_FILES
                or not isinstance(row.get("generation"), int)
                or int(row["generation"]) <= 0
                or not SHA256_RE.fullmatch(str(row.get("sha256") or ""))
                or not isinstance(row.get("size"), int)
                or int(row["size"]) <= 0
            ):
                raise AuthorityError("authority hosted checkpoint object contract is invalid")
        if observed != HOSTED_CHECKPOINT_FILES:
            raise AuthorityError("authority hosted checkpoint object names are incomplete")
        evidence = checkpoint.get("reconciliation_evidence")
        if not isinstance(evidence, dict) or set(evidence) != {
            "key",
            "generation",
            "sha256",
        }:
            raise AuthorityError("authority reconciliation evidence binding is malformed")
        if (
            not RECONCILIATION_EVIDENCE_RE.fullmatch(str(evidence.get("key") or ""))
            or not isinstance(evidence.get("generation"), int)
            or int(evidence["generation"]) <= 0
            or not SHA256_RE.fullmatch(str(evidence.get("sha256") or ""))
        ):
            raise AuthorityError("authority reconciliation evidence contract is invalid")
    return payload


def validate_pointer(payload: dict[str, Any]) -> dict[str, Any]:
    if set(payload) - {
        "schema_version",
        "updated_at",
        "release_id",
        "source_release_id",
        "stage",
        "publish_target",
        "expected_session",
        "site_deployment_kind",
        "artifacts",
        "manifest_sha256",
        "pipeline_status",
        "bootstrap_provenance",
        "history_sources",
    }:
        raise AuthorityError("authority pointer contains unknown top-level fields")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise AuthorityError("authority pointer schema version is unsupported")
    release_id = str(payload.get("release_id") or "")
    if not RELEASE_RE.fullmatch(release_id):
        raise AuthorityError("authority pointer release ID is invalid")
    parse_utc(payload.get("updated_at"), label="authority updated_at")
    stage = str(payload.get("stage") or "")
    if stage not in {*STAGES, "bootstrap", RECONCILIATION_STAGE}:
        raise AuthorityError("authority pointer stage is invalid")
    if payload.get("publish_target") not in {"none", "shadow", "production"}:
        raise AuthorityError("authority pointer publish target is invalid")
    kind = str(payload.get("site_deployment_kind") or "")
    if kind not in {"bootstrap", "full", "kline", "etf"}:
        raise AuthorityError("authority pointer site deployment kind is invalid")
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) - {"database", "site", "state"}:
        raise AuthorityError("authority pointer artifact set is invalid")
    _artifact(artifacts.get("database"), label="database")
    _artifact(artifacts.get("site"), label="site")
    if artifacts.get("state") is not None:
        _artifact(artifacts.get("state"), label="state")
    _validate_history_sources(payload.get("history_sources"))
    expected = payload.get("expected_session")
    if expected is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(expected)):
        raise AuthorityError("authority pointer expected session is invalid")
    digest = str(payload.get("manifest_sha256") or "")
    if not SHA256_RE.fullmatch(digest):
        raise AuthorityError("authority pointer manifest hash is invalid")
    return payload


def _download_checked(store: ObjectStore, artifact: StoredObject, destination: Path) -> None:
    size = store.download_file(artifact.key, destination)
    if size != artifact.size:
        destination.unlink(missing_ok=True)
        raise AuthorityError(f"downloaded size mismatch for {artifact.key}")
    if sha256_file(destination) != artifact.sha256:
        destination.unlink(missing_ok=True)
        raise AuthorityError(f"downloaded SHA-256 mismatch for {artifact.key}")


def validate_ephemeral_root(root: Path) -> dict[str, Any]:
    """Validate the dedicated Cloud Run work volume without weakening OCI."""
    expected = Path(os.getenv("TWN_STOCK_GCP_WORK_ROOT", "/workspace")).resolve()
    resolved = root.resolve(strict=True)
    if root.is_symlink() or not root.is_dir() or resolved != expected:
        raise AuthorityError(f"ephemeral work root must be the real configured directory: {expected}")
    usage = shutil.disk_usage(resolved)
    free_gb = usage.free / (1024**3)
    minimum = float(os.getenv("TWN_STOCK_GCP_MIN_FREE_GB", "1"))
    if not (minimum >= 1 and minimum < 1000) or free_gb < minimum:
        raise AuthorityError(f"ephemeral work volume has only {free_gb:.2f} GiB free")
    return {
        "mode": "cloud-run-ephemeral-ext4",
        "root": str(resolved),
        "free_gb": round(free_gb, 3),
        "total_gb": round(usage.total / (1024**3), 3),
    }


def materialize_authority(store: ObjectStore, pointer: dict[str, Any], root: Path) -> None:
    validate_pointer(pointer)
    if root.exists() and any(entry.name != "lost+found" for entry in root.iterdir()):
        raise AuthorityError("ephemeral work root is not empty before authority restore")
    root.mkdir(parents=True, exist_ok=True)
    base = str(pointer["release_id"])
    download = root / ".restore"
    download.mkdir(mode=0o700)
    artifacts = pointer["artifacts"]
    database_ref = _artifact(artifacts["database"], label="database")
    site_ref = _artifact(artifacts["site"], label="site")
    database_zst = download / "chip_strategy.db.zst"
    site_zst = download / "site.tar.zst"
    _download_checked(store, database_ref, database_zst)
    _download_checked(store, site_ref, site_zst)
    run_zstd_test(database_zst)
    run_zstd_test(site_zst)

    database = root / "db" / "releases" / base / "chip_strategy.db"
    site = root / "site" / "releases" / base / "dist"
    database.parent.mkdir(parents=True)
    site.parent.mkdir(parents=True)
    temporary_tar = download / "site.tar"
    decompress_zstd(database_zst, database, max_bytes=MAX_DATABASE_BYTES)
    decompress_zstd(site_zst, temporary_tar, max_bytes=MAX_SITE_TAR_BYTES)
    validate_bootstrap_database(database)
    safe_extract_site(temporary_tar, site)
    validate_site_skeleton(site)
    contract = oci_pipeline.validate_site_directory(
        site,
        expected_session=pointer.get("expected_session"),
        deployment_kind=str(pointer["site_deployment_kind"]),
        # This is the generation/hash-pinned prior authority, not a new full
        # publication. Restore its precise legacy signature so the first v9
        # full can run; new candidate promotion remains on the strict gate.
        allow_legacy_strategy_families=True,
    )
    manifest = site / "static-api" / "_manifest.json"
    if sha256_file(manifest) != pointer["manifest_sha256"]:
        raise AuthorityError("restored site manifest does not match the authority pointer")
    if int(contract.get("local_asset_file_count") or 0) <= 0:
        raise AuthorityError("restored site full contract returned no local assets")

    state_ref_payload = artifacts.get("state")
    if state_ref_payload is not None:
        state_ref = _artifact(state_ref_payload, label="state")
        state_zst = download / "ops.db.zst"
        _download_checked(store, state_ref, state_zst)
        run_zstd_test(state_zst)
        state_db = root / "state" / "ops.db"
        state_db.parent.mkdir(parents=True)
        decompress_zstd(state_zst, state_db, max_bytes=256 * 1024 * 1024)
        with contextlib.closing(sqlite3.connect(state_db)) as connection:
            result = connection.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise AuthorityError("restored pipeline state quick_check failed")

    oci_pipeline.atomic_symlink(database.parent, root / "db" / "current")
    oci_pipeline.atomic_symlink(site, root / "site" / "current")
    locks = root / "locks"
    locks.mkdir(mode=0o750)
    lock = locks / "pipeline.lock"
    lock.touch(mode=0o660, exist_ok=False)
    shutil.rmtree(download)


def _zstd(source: Path, destination: Path) -> StoredObject:
    subprocess.run(
        ["zstd", "-q", "-T1", "-6", "-f", str(source), "-o", str(destination)],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return StoredObject(key="", sha256=sha256_file(destination), size=destination.stat().st_size)


def _site_tar(site: Path, destination: Path) -> tuple[int, int]:
    count = 0
    total = 0
    with tarfile.open(destination, "x:") as archive:
        for path in sorted(site.rglob("*"), key=lambda item: item.relative_to(site).as_posix()):
            if path.is_symlink():
                raise AuthorityError(f"site snapshot contains a symlink: {path}")
            relative = path.relative_to(site).as_posix()
            if path.is_dir():
                info = archive.gettarinfo(str(path), arcname=relative)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                archive.addfile(info)
                continue
            if not path.is_file():
                raise AuthorityError(f"site snapshot contains a special file: {path}")
            count += 1
            total += path.stat().st_size
            if count > MAX_SITE_FILES or total > MAX_SITE_BYTES:
                raise AuthorityError("site snapshot exceeds the closed Pages artifact budget")
            info = archive.gettarinfo(str(path), arcname=relative)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            with path.open("rb") as source:
                archive.addfile(info, source)
    if count <= 0:
        raise AuthorityError("site snapshot contains no regular files")
    return count, total


def _upload_immutable(
    store: ObjectStore,
    key: str,
    path: Path,
    *,
    content_type: str,
) -> StoredObject:
    artifact = StoredObject(key=key, sha256=sha256_file(path), size=path.stat().st_size)
    store.upload_file(key, path, if_generation_match=0, content_type=content_type)
    return artifact


def _latest_pipeline_record(root: Path) -> dict[str, Any]:
    with contextlib.closing(sqlite3.connect(root / "state" / "ops.db")) as connection:
        row = connection.execute(
            "SELECT report_json FROM pipeline_runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    if not row:
        raise AuthorityError("pipeline produced no durable run record")
    payload = json.loads(row[0])
    if not isinstance(payload, dict):
        raise AuthorityError("pipeline run record is malformed")
    return payload


def write_writer_attempt(store: ObjectStore, record: dict[str, Any]) -> str:
    """Persist one immutable Cloud Run writer outcome outside the movable pointer.

    Failed candidates never advance ``authority/current.json`` and therefore
    cannot rely on that pointer's ops.db to preserve their audit record.  The
    five-session gate reads this append-only namespace in addition to the
    current state database so a failed/OOM writer cannot disappear on the next
    successful restore.
    """
    run_id = str(record.get("run_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", run_id):
        raise AuthorityError("pipeline attempt has an invalid run ID")
    if record.get("stage") not in STAGES or record.get("status") not in {
        "success",
        "failed",
        "cacheable_partial",
    }:
        raise AuthorityError("pipeline attempt has an invalid stage or terminal status")
    pipeline_image = str(os.getenv("TWN_STOCK_PIPELINE_IMAGE") or "").strip()
    if not PIPELINE_IMAGE_RE.fullmatch(pipeline_image):
        raise AuthorityError(
            "writer attempt requires the immutable pipeline image digest"
        )
    key = f"{WRITER_ATTEMPT_PREFIX}/{run_id}.json"
    payload = {
        "schema_version": 1,
        "recorded_at": utc_now(),
        "cloud_run_execution": os.getenv("CLOUD_RUN_EXECUTION", "local")[:200],
        "schedule_policy": WRITER_SCHEDULE_POLICY,
        "schedule_policy_version": WRITER_SCHEDULE_POLICY_VERSION,
        "schedule_policy_effective_official_session": (
            WRITER_SCHEDULE_POLICY_EFFECTIVE_OFFICIAL_SESSION
        ),
        "pipeline_image": pipeline_image,
        "record": record,
    }
    store.write_json(key, payload, if_generation_match=0)
    return key


def _refresh_mainforce_resource_usage(record: dict[str, Any]) -> None:
    """Linearize mainforce RSS evidence immediately before its journal write.

    ``oci_pipeline.run_pipeline`` records an initial sample before GCP release
    packaging and pointer work.  The mainforce supervisor is still alive while
    those steps run, so resample at the append-only writer-attempt boundary to
    include the coordinator's later self high-water mark and the supervisor's
    then-current kernel VmHWM.  Failure to resample is evidence-unavailable and
    must never hide the writer's underlying outcome.
    """

    if record.get("stage") != "mainforce":
        return
    try:
        record["resource_usage"] = oci_pipeline.capture_resource_usage(
            terminal_success=record.get("status") == "success"
        )
    except Exception as exc:
        record["resource_usage"] = {
            "checked_at": utc_now(),
            "available": False,
            "scope": "unavailable",
            "error": str(exc)[:1000],
        }


def _bind_maintenance_expected_session(
    record: dict[str, Any], previous: dict[str, Any]
) -> None:
    """Pin a maintenance journal to the authority session it actually opened.

    Backfill CLIs do not emit a stage report because they can touch many
    historical rows.  Falling back to the writer's wall-clock completion date
    is unsafe: the 02:30 job runs before that day's close and the 23:30 job may
    finish after Taipei midnight.  The generation-pinned pointer restored at
    the start of this transaction is the exact session whose authority the
    maintenance writer extends, so preserve that date in the immutable writer
    journal.  Existing append-only journals remain unchanged and therefore
    cannot be retroactively credited by this producer-side fix.
    """

    if record.get("stage") not in {"kline-backfill", "mainforce-backfill"}:
        return
    expected_session = str(previous.get("expected_session") or "")
    try:
        expected_session = date.fromisoformat(expected_session).isoformat()
    except ValueError as exc:
        raise AuthorityError(
            "maintenance writer requires a valid restored authority session"
        ) from exc
    declared = record.get("expected_session")
    if declared is not None and str(declared) != expected_session:
        raise AuthorityError(
            "maintenance writer target differs from the restored authority session"
        )
    record["expected_session"] = expected_session


def package_release(
    store: ObjectStore,
    root: Path,
    previous: dict[str, Any],
    record: dict[str, Any],
    *,
    release_id: str,
) -> dict[str, Any]:
    output = root / ".package"
    output.mkdir(mode=0o700)
    database = root / "db" / "current" / "chip_strategy.db"
    state_db = root / "state" / "ops.db"
    site = root / "site" / "current"
    oci_pipeline.validate_database(database)
    manifest = site / "static-api" / "_manifest.json"
    deployment_kind = str(record.get("site_contract", {}).get("deployment_kind") or "")
    site_changed = bool(record.get("site_promoted"))
    expected_session = str(record.get("expected_session") or "")[:10] or previous.get("expected_session")
    if site_changed:
        if deployment_kind not in {"full", "kline", "etf"}:
            raise AuthorityError("promoted site has no valid deployment kind")
        oci_pipeline.validate_site_directory(
            site,
            expected_session=expected_session,
            deployment_kind=deployment_kind,
        )
    else:
        deployment_kind = str(previous["site_deployment_kind"])
        if sha256_file(manifest) != previous["manifest_sha256"]:
            raise AuthorityError("non-site stage changed the site authority")

    db_zst = output / "chip_strategy.db.zst"
    state_zst = output / "ops.db.zst"
    _zstd(database, db_zst)
    _zstd(state_db, state_zst)
    prefix = f"authority/releases/{release_id}"
    database_object = _upload_immutable(
        store, f"{prefix}/chip_strategy.db.zst", db_zst, content_type="application/zstd"
    )
    state_object = _upload_immutable(store, f"{prefix}/ops.db.zst", state_zst, content_type="application/zstd")

    if site_changed:
        site_tar = output / "site.tar"
        site_zst = output / "site.tar.zst"
        _site_tar(site, site_tar)
        _zstd(site_tar, site_zst)
        site_object = _upload_immutable(store, f"{prefix}/site.tar.zst", site_zst, content_type="application/zstd")
    else:
        site_object = _artifact(previous["artifacts"]["site"], label="site")

    manifest_sha = sha256_file(manifest)
    pointer = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": utc_now(),
        "release_id": release_id,
        "source_release_id": previous["release_id"],
        "stage": record["stage"],
        "publish_target": record.get("publish_target", "none"),
        "expected_session": expected_session,
        "site_deployment_kind": deployment_kind,
        "manifest_sha256": manifest_sha,
        "pipeline_status": record["status"],
        "artifacts": {
            "database": database_object.as_dict(),
            "site": site_object.as_dict(),
            "state": state_object.as_dict(),
        },
    }
    history_sources = record.get("history_sources", previous.get("history_sources"))
    if history_sources is not None:
        pointer["history_sources"] = history_sources
    validate_pointer(pointer)
    store.write_json(f"{prefix}/authority.json", pointer, if_generation_match=0)
    return pointer


def prune_release_objects(
    store: ObjectStore,
    current: dict[str, Any],
    previous: dict[str, Any],
    *,
    keep_releases: int = 8,
) -> dict[str, Any]:
    """Bound GCS below its 5 GB free tier without deleting referenced bytes."""
    if keep_releases < 2:
        raise AuthorityError("at least two operational releases must be retained")
    rows = store.list_objects("authority/releases/")
    by_release: dict[str, list[tuple[str, int]]] = {}
    for key, generation in rows:
        parts = key.split("/")
        if len(parts) != 4 or parts[:2] != ["authority", "releases"] or not RELEASE_RE.fullmatch(parts[2]):
            raise AuthorityError(f"unexpected object in authority release namespace: {key}")
        by_release.setdefault(parts[2], []).append((key, generation))
    protected = {str(current["release_id"]), str(previous["release_id"])}
    for pointer in (current, previous):
        for artifact in (pointer.get("artifacts") or {}).values():
            if artifact is None:
                continue
            reference = _artifact(artifact, label="protected")
            protected.add(reference.key.split("/")[2])
    retained = set(sorted(by_release, reverse=True)[:keep_releases]) | protected
    removed: list[str] = []
    for release_id, objects in by_release.items():
        if release_id in retained:
            continue
        for key, generation in objects:
            store.delete(key, if_generation_match=generation)
            removed.append(key)
    return {
        "retained_releases": sorted(retained),
        "removed_object_count": len(removed),
    }


@contextlib.contextmanager
def writer_lease(
    store: ObjectStore,
    *,
    owner: str,
    ttl_seconds: int,
    expires_at: datetime | None = None,
) -> Iterator[int]:
    now = datetime.now(timezone.utc)
    if expires_at is None:
        if ttl_seconds < 3600 or ttl_seconds > 21600:
            raise AuthorityError("writer lease TTL must be between one and six hours")
        deadline = now + timedelta(seconds=ttl_seconds)
    else:
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise AuthorityError("explicit writer lease expiry must be timezone-aware")
        deadline = expires_at.astimezone(timezone.utc)
        remaining = (deadline - now).total_seconds()
        if remaining <= 0 or remaining > 21600:
            raise AuthorityError(
                "explicit writer lease expiry must be in the future and within six hours"
            )
    payload = {
        "schema_version": 1,
        "owner": owner,
        "acquired_at": utc_now(),
        "expires_at": deadline.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    try:
        generation = store.write_json(LEASE_KEY, payload, if_generation_match=0)
    except GenerationConflict:
        existing, existing_generation = store.read_json(LEASE_KEY)
        expires = parse_utc(existing.get("expires_at"), label="writer lease expires_at")
        if expires >= datetime.now(timezone.utc):
            raise AuthorityError(f"another writer holds the authority lease: {existing.get('owner')}")
        store.delete(LEASE_KEY, if_generation_match=existing_generation)
        generation = store.write_json(LEASE_KEY, payload, if_generation_match=0)
    try:
        yield generation
    finally:
        try:
            store.delete(LEASE_KEY, if_generation_match=generation)
        except GenerationConflict:
            print("warning: writer lease generation changed before release", file=sys.stderr)


def _release_id(stage: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{stage}-{uuid.uuid4().hex[:8]}"


def _pipeline_args(args: argparse.Namespace, root: Path) -> argparse.Namespace:
    return argparse.Namespace(
        command="run",
        root=root,
        repo=args.repo.resolve(),
        python=args.python.resolve(),
        stage=args.stage,
        publish=args.publish,
        refresh_mode=args.refresh_mode,
        cloudflare_project=args.cloudflare_project,
        shadow_branch=args.shadow_branch,
        shadow_url=args.shadow_url,
        production_url=args.production_url,
        _lock_wait_seconds=float(getattr(args, "_lease_wait_seconds", 0.0)),
    )


def rollback_remote_site(args: argparse.Namespace, previous_site: Path, previous: dict[str, Any], root: Path) -> None:
    branch = "main" if args.publish == "production" else args.shadow_branch
    base_url = args.production_url if args.publish == "production" else args.shadow_url
    env, deploy_env = oci_pipeline.build_runtime_environments(root / "db" / "current" / "chip_strategy.db")
    rollback_log = root / "runs" / "gcp-pointer-rollback.log"
    oci_pipeline.deploy_pages(
        previous_site,
        project=args.cloudflare_project,
        branch=branch,
        repo=args.repo,
        env=deploy_env,
        log_path=rollback_log,
    )
    smoke = oci_pipeline.smoke_pages(
        base_url,
        expected_session=previous.get("expected_session"),
        expected_manifest_sha256=previous["manifest_sha256"],
        deployment_kind=previous["site_deployment_kind"],
    )
    oci_pipeline.browser_smoke_pages(base_url, process_env=env)
    if smoke.get("manifest_sha256") != previous["manifest_sha256"]:
        raise AuthorityError("Cloudflare rollback did not restore the previous manifest")


def require_production_cutover(args: argparse.Namespace, store: ObjectStore) -> dict[str, Any]:
    """Require the immutable cutover marker before any recurring production writer."""
    if args.publish != "production":
        return {}
    try:
        evidence, generation = store.read_json(PRODUCTION_CUTOVER_KEY)
    except FileNotFoundError as exc:
        raise AuthorityError("production writer requires committed cutover evidence") from exc
    accepted_suffix = evidence.get("accepted_suffix")
    migration = evidence.get("full_history_migration")
    if (
        generation <= 0
        or evidence.get("schema_version") != 2
        or evidence.get("status") != "success"
        or evidence.get("platform") != "gcp-cloud-run"
        or evidence.get("cloudflare_project") != args.cloudflare_project
        or str(evidence.get("production_url") or "").rstrip("/")
        != str(args.production_url).rstrip("/")
        or not SHA256_RE.fullmatch(str(evidence.get("manifest_sha256") or ""))
        or not isinstance(accepted_suffix, list)
        or len(accepted_suffix) < 5
        or not evidence.get("production_deployment_id")
        or not evidence.get("committed_at")
        or not isinstance(migration, dict)
        or migration.get("status") != "success"
        or migration.get("authority_release_id") != evidence.get("authority_release_id")
        or not str(migration.get("key") or "").startswith(FULL_HISTORY_EVIDENCE_PREFIX)
        or not isinstance(migration.get("generation"), int)
        or migration["generation"] <= 0
        or not SHA256_RE.fullmatch(str(migration.get("sha256") or ""))
    ):
        raise AuthorityError("production cutover evidence is malformed or targets another site")
    migration_raw, migration_generation = store.read_bytes(str(migration["key"]))
    if (
        migration_generation != migration["generation"]
        or hashlib.sha256(migration_raw).hexdigest() != migration["sha256"]
    ):
        raise AuthorityError("production cutover full-history evidence is unavailable or changed")
    try:
        migration_report = json.loads(migration_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthorityError("production cutover full-history evidence is malformed") from exc
    if not isinstance(migration_report, dict):
        raise AuthorityError("production cutover full-history evidence is malformed")
    source_archive = migration_report.get("source_archive")
    archive_objects = source_archive.get("objects") if isinstance(source_archive, dict) else None
    expected_archive: dict[str, int] = {}
    if isinstance(archive_objects, list):
        for row in archive_objects:
            if not isinstance(row, dict):
                continue
            key = str(row.get("key") or "")
            generation_value = row.get("generation")
            if (
                key.startswith(f"{PRELOADED_PREFIX}/")
                and isinstance(generation_value, int)
                and generation_value > 0
            ):
                expected_archive[key] = generation_value
    if (
        migration_report.get("schema_version") != 2
        or migration_report.get("status") != "success"
        or (migration_report.get("authority") or {}).get("release_id")
        != evidence.get("authority_release_id")
        or not isinstance(source_archive, dict)
        or source_archive.get("status") != "verified"
        or source_archive.get("source_database_sha256")
        != migration.get("source_database_sha256")
        or set(expected_archive)
        != {
            f"{PRELOADED_PREFIX}/SHA256SUMS",
            f"{PRELOADED_PREFIX}/authority.json",
            f"{PRELOADED_PREFIX}/chip_strategy.db.zst",
            f"{PRELOADED_PREFIX}/site.tar.zst",
        }
        or dict(store.list_objects(f"{PRELOADED_PREFIX}/")) != expected_archive
    ):
        raise AuthorityError(
            "production cutover source-history authority is unavailable or changed"
        )
    hosted_audits = migration_report.get("hosted_checkpoint_audits")
    hosted_summary = migration.get("hosted_checkpoints")
    if (
        not isinstance(hosted_audits, list)
        or not hosted_audits
        or not isinstance(hosted_summary, list)
        or len(hosted_summary) != len(hosted_audits)
    ):
        raise AuthorityError("production cutover hosted-history evidence is missing")
    for audit_row, summary_row in zip(hosted_audits, hosted_summary, strict=True):
        if not isinstance(audit_row, dict) or not isinstance(summary_row, dict):
            raise AuthorityError("production cutover hosted-history evidence is malformed")
        binding = {
            "prefix": audit_row.get("prefix"),
            "source_database_sha256": audit_row.get("source_database_sha256"),
            "objects": audit_row.get("objects"),
            "reconciliation_evidence": audit_row.get("reconciliation_evidence"),
        }
        _validate_history_sources({"hosted_checkpoints": [binding]})
        prefix = str(binding["prefix"])
        expected_objects = {
            str(row["key"]): int(row["generation"])
            for row in binding["objects"]
        }
        evidence_binding = binding["reconciliation_evidence"]
        reconciliation_raw, reconciliation_generation = store.read_bytes(
            str(evidence_binding["key"])
        )
        if (
            dict(store.list_objects(f"{prefix}/")) != expected_objects
            or reconciliation_generation != evidence_binding["generation"]
            or hashlib.sha256(reconciliation_raw).hexdigest()
            != evidence_binding["sha256"]
            or summary_row.get("prefix") != prefix
            or summary_row.get("source_database_sha256")
            != binding["source_database_sha256"]
            or summary_row.get("reconciliation_evidence") != evidence_binding
        ):
            raise AuthorityError(
                "production cutover hosted source-history authority changed"
            )
        try:
            reconciliation_payload = json.loads(reconciliation_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuthorityError(
                "production cutover hosted reconciliation evidence is malformed"
            ) from exc
        reconciliation = (
            reconciliation_payload.get("reconciliation")
            if isinstance(reconciliation_payload, dict)
            else None
        )
        checkpoint = (
            reconciliation_payload.get("checkpoint")
            if isinstance(reconciliation_payload, dict)
            else None
        )
        audit_report = audit_row.get("report")
        if (
            not isinstance(reconciliation_payload, dict)
            or reconciliation_payload.get("status") != "success"
            or not isinstance(reconciliation, dict)
            or reconciliation.get("historical_missing_after") != 0
            or reconciliation.get("historical_rows_inserted")
            != reconciliation.get("historical_missing_before")
            or not isinstance(checkpoint, dict)
            or checkpoint.get("prefix") != prefix
            or checkpoint.get("source_database_sha256")
            != binding["source_database_sha256"]
            or not isinstance(audit_report, dict)
            or audit_report.get("status") != "success"
            or (audit_report.get("database") or {}).get("errors")
            or (audit_report.get("site") or {}).get("missing_source_stock_data_urls")
        ):
            raise AuthorityError(
                "production cutover hosted-history proof did not reach zero loss"
            )
    return evidence


def run_cloud_job(args: argparse.Namespace, store: ObjectStore) -> int:
    require_production_cutover(args, store)
    owner = os.getenv("CLOUD_RUN_EXECUTION", "local") + ":" + uuid.uuid4().hex
    lease_started = time.monotonic()
    lease_expiry = mainforce_lease_expiry_utc() if args.stage == "mainforce" else None
    with writer_lease(
        store,
        owner=owner,
        ttl_seconds=args.lease_ttl_seconds,
        expires_at=lease_expiry,
    ):
        args._lease_wait_seconds = time.monotonic() - lease_started
        previous, pointer_generation = store.read_json(POINTER_KEY)
        validate_pointer(previous)
        root = args.root.resolve()
        if root.exists():
            if root.is_symlink():
                raise AuthorityError("Cloud Run work root may not be a symlink")
            for child in root.iterdir():
                if child.name == "lost+found":
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
        else:
            root.mkdir(parents=True)
        previous_site_path: Path | None = None
        record: dict[str, Any] | None = None
        attempt_written = False
        try:
            materialize_authority(store, previous, root)
            previous_site_path = (root / "site" / "current").resolve(strict=True)
            validate_ephemeral_root(root)
            local_args = _pipeline_args(args, root)
            with oci_pipeline.exclusive_lock(root / "locks" / "pipeline.lock"):
                code = oci_pipeline.run_pipeline(local_args, storage_validator=validate_ephemeral_root)
            record = _latest_pipeline_record(root)
            _bind_maintenance_expected_session(record, previous)
            if code or record.get("status") not in {"success", "cacheable_partial"}:
                record["authority_commit_status"] = "rejected"
                _refresh_mainforce_resource_usage(record)
                write_writer_attempt(store, record)
                attempt_written = True
                raise AuthorityError(f"local candidate pipeline failed: {record.get('error') or code}")
            release_id = _release_id(args.stage)
            new_pointer = package_release(store, root, previous, record, release_id=release_id)
            try:
                store.write_json(POINTER_KEY, new_pointer, if_generation_match=pointer_generation)
            except Exception:
                if record.get("site_promoted") and previous_site_path is not None:
                    rollback_remote_site(args, previous_site_path, previous, root)
                raise
            record["authority_commit_status"] = "committed"
            record["authority_release_id"] = release_id
            record["authority_pointer_generation_before"] = pointer_generation
            record["authority_manifest_sha256"] = new_pointer["manifest_sha256"]
            _refresh_mainforce_resource_usage(record)
            write_writer_attempt(store, record)
            attempt_written = True
            try:
                cleanup = prune_release_objects(store, new_pointer, previous)
            except Exception as exc:
                # Cleanup can never undo a committed authority.  Alert in logs
                # and let the next run retry before the eight-release bound is
                # materially exceeded.
                cleanup = {"status": "warning", "error": str(exc)[:1000]}
                print(f"warning: authority release cleanup failed: {exc}", file=sys.stderr)
            print(
                json.dumps(
                    {"status": "committed", "release_id": release_id, "pointer": new_pointer, "cleanup": cleanup},
                    indent=2,
                )
            )
            return 0
        except Exception as exc:
            if record is not None and not attempt_written:
                failed_record = dict(record)
                failed_record["status"] = "failed"
                failed_record["authority_commit_status"] = "rejected"
                failed_record["authority_commit_error"] = str(exc)[:2000]
                _refresh_mainforce_resource_usage(failed_record)
                write_writer_attempt(store, failed_record)
            raise
        finally:
            # Cloud Run destroys the volume, but explicit cleanup avoids keeping
            # sensitive market data alive during a reused local test container.
            for child in list(root.iterdir()) if root.exists() else []:
                if child.name == "lost+found":
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)


def parse_checkpoint_generations(values: list[str]) -> dict[str, int]:
    generations: dict[str, int] = {}
    for value in values:
        name, separator, raw_generation = value.partition("=")
        if (
            not separator
            or name not in HOSTED_CHECKPOINT_FILES
            or name in generations
            or not raw_generation.isdigit()
            or int(raw_generation) <= 0
        ):
            raise AuthorityError(f"invalid hosted checkpoint generation binding: {value}")
        generations[name] = int(raw_generation)
    if set(generations) != HOSTED_CHECKPOINT_FILES:
        raise AuthorityError("hosted checkpoint must bind all four exact object generations")
    return generations


def stage_hosted_checkpoint(
    args: argparse.Namespace,
    store: ObjectStore,
) -> dict[str, Any]:
    """Validate and immutably stage a hosted Actions checkpoint in GCS.

    The capture workflow deliberately produces a short-lived private artifact
    without giving GitHub-hosted runners GCP credentials.  This local handoff
    seals and restores those bytes before it creates the permanent four-object
    prefix.  Every upload uses generation zero; if this invocation fails before
    the complete readback succeeds, it deletes only objects that it created at
    their exact generations.  A pre-existing prefix is never modified.
    """

    source_argument = Path(args.bundle)
    if source_argument.is_symlink():
        raise AuthorityError("hosted checkpoint bundle root must be a real directory")
    source = source_argument.resolve(strict=True)
    if not source.is_dir():
        raise AuthorityError("hosted checkpoint bundle root must be a real directory")
    if {entry.name for entry in source.iterdir()} != HOSTED_CHECKPOINT_FILES:
        raise AuthorityError("hosted checkpoint bundle must contain exactly four files")

    budgets = {
        "SHA256SUMS": 1024 * 1024,
        "authority.json": 1024 * 1024,
        "chip_strategy.db.zst": MAX_DATABASE_BYTES,
        "site.tar.zst": MAX_SITE_TAR_BYTES,
    }
    with tempfile.TemporaryDirectory(prefix="gcp-stage-hosted-") as temporary:
        work = Path(temporary)
        sealed = work / "bundle"
        sealed.mkdir(mode=0o700)
        for name in sorted(HOSTED_CHECKPOINT_FILES):
            origin = source / name
            metadata = os.lstat(origin)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_size <= 0
                or metadata.st_size > budgets[name]
            ):
                raise AuthorityError(
                    f"hosted checkpoint member is unsafe or exceeds its budget: {name}"
                )
            destination = sealed / name
            with origin.open("rb") as input_handle, destination.open("xb") as output_handle:
                shutil.copyfileobj(input_handle, output_handle, length=1024 * 1024)

        provenance = validate_bundle(sealed)
        try:
            authority = json.loads((sealed / "authority.json").read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise AuthorityError("hosted checkpoint authority metadata is malformed") from exc
        run_id = str(authority.get("run_id") or "") if isinstance(authority, dict) else ""
        run_attempt = (
            str(authority.get("run_attempt") or "") if isinstance(authority, dict) else ""
        )
        if (
            not isinstance(authority, dict)
            or authority.get("schema_version") != 1
            or authority.get("kind") != "hosted-production-authority-checkpoint"
            or not re.fullmatch(r"[1-9][0-9]*", run_id)
            or not re.fullmatch(r"[1-9][0-9]*", run_attempt)
            or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
                str(authority.get("database_latest_8358_kline") or ""),
            )
        ):
            raise AuthorityError("hosted checkpoint authority contract is invalid")
        prefix = f"bootstrap/hosted-checkpoints/{run_id}-{run_attempt}"
        if not HOSTED_CHECKPOINT_PREFIX_RE.fullmatch(prefix):
            raise AuthorityError("hosted checkpoint prefix is invalid")

        restored_database = work / "source.db"
        restored_site = work / "source-site"
        restore = restore_bundle(sealed, restored_database, restored_site)
        source_database_sha256 = sha256_file(restored_database)
        source_site_manifest_sha256 = sha256_file(
            restored_site / "static-api" / "_manifest.json"
        )

        if list(store.list_objects(f"{prefix}/")):
            raise AuthorityError("hosted checkpoint prefix already exists")
        content_types = {
            "SHA256SUMS": "text/plain; charset=utf-8",
            "authority.json": "application/json; charset=utf-8",
            "chip_strategy.db.zst": "application/zstd",
            "site.tar.zst": "application/zstd",
        }
        created: dict[str, int] = {}
        try:
            for name in sorted(HOSTED_CHECKPOINT_FILES):
                key = f"{prefix}/{name}"
                try:
                    created[key] = store.upload_file(
                        key,
                        sealed / name,
                        if_generation_match=0,
                        content_type=content_types[name],
                    )
                except Exception:
                    # A client timeout can be indeterminate: generation-zero
                    # may have committed even though upload_file raised.  Only
                    # adopt that generation when its exact bytes round-trip;
                    # adding it to ``created`` also makes later cleanup exact.
                    observed_generation = dict(
                        store.list_objects(f"{prefix}/")
                    ).get(key)
                    if observed_generation is None:
                        raise
                    created[key] = observed_generation
                    indeterminate = work / "indeterminate" / name
                    observed_size = store.download_file(key, indeterminate)
                    if (
                        observed_size != (sealed / name).stat().st_size
                        or sha256_file(indeterminate) != sha256_file(sealed / name)
                        or dict(store.list_objects(f"{prefix}/")).get(key)
                        != observed_generation
                    ):
                        raise AuthorityError(
                            f"hosted checkpoint indeterminate upload differs: {key}"
                        )
            if dict(store.list_objects(f"{prefix}/")) != created:
                raise AuthorityError("hosted checkpoint object set changed during upload")

            readback = work / "readback"
            readback.mkdir()
            objects: list[dict[str, Any]] = []
            for name in sorted(HOSTED_CHECKPOINT_FILES):
                key = f"{prefix}/{name}"
                destination = readback / name
                size = store.download_file(key, destination)
                if (
                    size != (sealed / name).stat().st_size
                    or sha256_file(destination) != sha256_file(sealed / name)
                ):
                    raise AuthorityError(f"hosted checkpoint readback differs: {key}")
                objects.append(
                    {
                        "key": key,
                        "generation": created[key],
                        "sha256": sha256_file(destination),
                        "size": size,
                    }
                )
            if dict(store.list_objects(f"{prefix}/")) != created:
                raise AuthorityError("hosted checkpoint changed during readback")
        except Exception as exc:
            cleanup_errors: list[str] = []
            for key, generation in reversed(list(created.items())):
                try:
                    store.delete(key, if_generation_match=generation)
                except Exception as cleanup_exc:  # pragma: no cover - cloud incident path
                    cleanup_errors.append(f"{key}: {cleanup_exc}")
            if cleanup_errors:
                raise AuthorityError(
                    "hosted checkpoint staging failed and partial cleanup failed: "
                    + "; ".join(cleanup_errors)
                ) from exc
            raise

        return {
            "status": "success",
            "kind": "hosted-production-authority-checkpoint",
            "prefix": prefix,
            "objects": objects,
            "source_database_sha256": source_database_sha256,
            "source_site_manifest_sha256": source_site_manifest_sha256,
            "provenance": provenance,
            "restore": restore,
            "reconcile_args": [
                f"{row['key'].rsplit('/', 1)[-1]}={row['generation']}"
                for row in objects
            ],
        }


def _clear_work_root(root: Path) -> None:
    if root.exists():
        if root.is_symlink():
            raise AuthorityError("Cloud Run work root may not be a symlink")
        for child in root.iterdir():
            if child.name == "lost+found":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    else:
        root.mkdir(parents=True)


def _download_hosted_checkpoint(
    store: ObjectStore,
    *,
    prefix: str,
    expected_generations: dict[str, int],
    root: Path,
) -> tuple[dict[str, Any], Path, Path]:
    if not HOSTED_CHECKPOINT_PREFIX_RE.fullmatch(prefix):
        raise AuthorityError("hosted checkpoint prefix is invalid")
    expected = {
        f"{prefix}/{name}": expected_generations[name]
        for name in HOSTED_CHECKPOINT_FILES
    }
    before = dict(store.list_objects(f"{prefix}/"))
    if before != expected:
        raise AuthorityError("hosted checkpoint object set or generations changed")

    checkpoint_root = root / ".hosted-checkpoint"
    bundle = checkpoint_root / "bundle"
    source_database = checkpoint_root / "source.db"
    source_site = checkpoint_root / "source-site"
    bundle.mkdir(parents=True)
    objects: list[dict[str, Any]] = []
    for key in sorted(expected):
        destination = bundle / key.rsplit("/", 1)[-1]
        size = store.download_file(key, destination)
        if size <= 0:
            raise AuthorityError(f"hosted checkpoint object is empty: {key}")
        objects.append(
            {
                "key": key,
                "generation": expected[key],
                "sha256": sha256_file(destination),
                "size": size,
            }
        )
    if dict(store.list_objects(f"{prefix}/")) != before:
        raise AuthorityError("hosted checkpoint changed during download")

    provenance = validate_bundle(bundle)
    try:
        authority = json.loads((bundle / "authority.json").read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise AuthorityError("hosted checkpoint authority metadata is malformed") from exc
    if (
        not isinstance(authority, dict)
        or authority.get("kind") != "hosted-production-authority-checkpoint"
        or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
            str(authority.get("database_latest_8358_kline") or ""),
        )
    ):
        raise AuthorityError("hosted checkpoint provenance kind or target is invalid")
    restored = restore_bundle(bundle, source_database, source_site)
    validate_ephemeral_root(root)
    binding = {
        "status": "verified",
        "kind": "hosted-production-authority-checkpoint",
        "prefix": prefix,
        "source_database_sha256": sha256_file(source_database),
        "source_site_manifest_sha256": sha256_file(
            source_site / "static-api" / "_manifest.json"
        ),
        "objects": objects,
        "provenance": provenance,
        "checkpoint_authority": authority,
        "restore": restored,
    }
    return binding, source_database, source_site


def _existing_hosted_checkpoint_index(
    previous_checkpoints: list[dict[str, Any]],
    *,
    checkpoint_prefix: str,
    checkpoint: dict[str, Any],
) -> int | None:
    """Return an exact existing binding so a repaired candidate can be reconciled again."""
    matches = [
        index
        for index, row in enumerate(previous_checkpoints)
        if isinstance(row, dict) and row.get("prefix") == checkpoint_prefix
    ]
    if len(matches) > 1:
        raise AuthorityError("hosted checkpoint binding is duplicated")
    if not matches:
        return None
    index = matches[0]
    existing = previous_checkpoints[index]
    if (
        existing.get("source_database_sha256")
        != checkpoint.get("source_database_sha256")
        or existing.get("objects") != checkpoint.get("objects")
    ):
        raise AuthorityError("hosted checkpoint binding changed before reconciliation")
    return index


def reconcile_hosted_authority(args: argparse.Namespace, store: ObjectStore) -> int:
    """Promote a candidate that is a historical superset of a frozen hosted DB."""
    expected_generations = parse_checkpoint_generations(args.checkpoint_generation)
    owner = os.getenv("CLOUD_RUN_EXECUTION", "local-reconcile") + ":hosted-reconcile"
    with writer_lease(store, owner=owner, ttl_seconds=args.lease_ttl_seconds):
        try:
            store.read_json(PRODUCTION_CUTOVER_KEY)
        except FileNotFoundError:
            pass
        else:
            raise AuthorityError("hosted reconciliation is forbidden after production cutover")

        previous, pointer_generation = store.read_json(POINTER_KEY)
        validate_pointer(previous)
        if previous.get("publish_target") != "shadow":
            raise AuthorityError("hosted reconciliation requires a shadow authority")

        root = args.root.resolve()
        _clear_work_root(root)
        try:
            materialize_authority(store, previous, root)
            validate_ephemeral_root(root)
            checkpoint, source_database, source_site = _download_hosted_checkpoint(
                store,
                prefix=args.checkpoint_prefix,
                expected_generations=expected_generations,
                root=root,
            )
            checkpoint_target = str(
                checkpoint["checkpoint_authority"]["database_latest_8358_kline"]
            )
            authority_target = str(previous.get("expected_session") or "")
            if not authority_target or checkpoint_target > authority_target:
                raise AuthorityError(
                    "hosted checkpoint target is newer than the current shadow authority"
                )

            database = (root / "db" / "current" / "chip_strategy.db").resolve(
                strict=True
            )
            site = (root / "site" / "current").resolve(strict=True)
            reconciliation = reconcile_history.reconcile(source_database, database)
            if (
                reconciliation.get("status") != "success"
                or reconciliation.get("historical_missing_after") != 0
                or reconciliation.get("historical_rows_inserted")
                != reconciliation.get("historical_missing_before")
            ):
                raise AuthorityError("hosted history reconciliation did not reach a zero gap")
            migration_audit = audit_full_history_migration.audit(
                source_database,
                database,
                source_site,
                site,
                source_archive=checkpoint,
            )
            if migration_audit.get("status") != "success":
                raise AuthorityError(
                    "reconciled authority failed the hosted full-history audit: "
                    + "; ".join(str(error) for error in migration_audit.get("errors") or [])[:2000]
                )
            oci_pipeline.validate_database(database)
            validate_ephemeral_root(root)

            release_id = _release_id(RECONCILIATION_STAGE)
            record = {
                "run_id": release_id,
                "stage": RECONCILIATION_STAGE,
                "status": "success",
                "publish_target": "shadow",
                "expected_session": previous.get("expected_session"),
                "database_promoted": True,
                "site_promoted": False,
                "checkpoint_prefix": args.checkpoint_prefix,
                "historical_rows_inserted": reconciliation["historical_rows_inserted"],
            }
            evidence = {
                "schema_version": 1,
                "status": "success",
                "platform": "gcp-cloud-run",
                "prepared_at": utc_now(),
                "release_id": release_id,
                "pointer_generation_before": pointer_generation,
                "previous_release_id": previous["release_id"],
                "checkpoint": checkpoint,
                "reconciliation": reconciliation,
                "migration_audit": migration_audit,
            }
            previous_history = previous.get("history_sources") or {
                "hosted_checkpoints": []
            }
            previous_checkpoints = list(previous_history.get("hosted_checkpoints") or [])
            existing_checkpoint_index = _existing_hosted_checkpoint_index(
                previous_checkpoints,
                checkpoint_prefix=args.checkpoint_prefix,
                checkpoint=checkpoint,
            )
            evidence["checkpoint_binding_mode"] = (
                "refreshed" if existing_checkpoint_index is not None else "added"
            )
            evidence_raw = canonical_json(evidence)
            evidence_sha256 = hashlib.sha256(evidence_raw).hexdigest()
            evidence_key = (
                f"evidence/reconciliation/{release_id}/{evidence_sha256}.json"
            )
            evidence_generation = store.write_bytes(
                evidence_key,
                evidence_raw,
                if_generation_match=0,
                content_type="application/json; charset=utf-8",
            )
            checkpoint_binding = {
                "prefix": args.checkpoint_prefix,
                "source_database_sha256": checkpoint["source_database_sha256"],
                "objects": checkpoint["objects"],
                "reconciliation_evidence": {
                    "key": evidence_key,
                    "generation": evidence_generation,
                    "sha256": evidence_sha256,
                },
            }
            if existing_checkpoint_index is None:
                previous_checkpoints.append(checkpoint_binding)
            else:
                previous_checkpoints[existing_checkpoint_index] = checkpoint_binding
            record["history_sources"] = {
                "hosted_checkpoints": previous_checkpoints
            }
            new_pointer = package_release(
                store,
                root,
                previous,
                record,
                release_id=release_id,
            )
            if dict(store.list_objects(f"{args.checkpoint_prefix}/")) != {
                f"{args.checkpoint_prefix}/{name}": generation
                for name, generation in expected_generations.items()
            }:
                raise AuthorityError("hosted checkpoint changed before pointer commit")
            store.write_json(
                POINTER_KEY,
                new_pointer,
                if_generation_match=pointer_generation,
            )
            cleanup = prune_release_objects(store, new_pointer, previous)
            print(
                json.dumps(
                    {
                        "status": "committed",
                        "release_id": release_id,
                        "pointer": new_pointer,
                        "evidence": {
                            "key": evidence_key,
                            "generation": evidence_generation,
                            "sha256": evidence_sha256,
                        },
                        "historical_rows_inserted": reconciliation[
                            "historical_rows_inserted"
                        ],
                        "cleanup": cleanup,
                    },
                    indent=2,
                )
            )
            return 0
        finally:
            for child in list(root.iterdir()) if root.exists() else []:
                if child.name == "lost+found":
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)


def seed_authority(args: argparse.Namespace, store: ObjectStore) -> int:
    bundle = args.bundle.resolve(strict=True)
    provenance = validate_bundle(bundle)
    with tempfile.TemporaryDirectory(prefix="gcp-authority-seed-") as temporary:
        temporary_path = Path(temporary)
        database = temporary_path / "chip_strategy.db"
        site = temporary_path / "dist"
        restored = restore_bundle(bundle, database, site)
        manifest = site / "static-api" / "_manifest.json"
        manifest_payload = json.loads(manifest.read_text(encoding="utf-8"))
        expected = str(
            ((manifest_payload.get("incremental_updates") or {}).get("etf") or {}).get("as_of")
            or ((manifest_payload.get("incremental_updates") or {}).get("kline") or {}).get("as_of")
            or (manifest_payload.get("production_freshness") or {}).get("target_date")
            or manifest_payload.get("as_of")
            or ""
        )[:10] or None
        kind = "etf" if ((manifest_payload.get("incremental_updates") or {}).get("etf")) else (
            "kline" if ((manifest_payload.get("incremental_updates") or {}).get("kline")) else "full"
        )
        oci_pipeline.validate_site_directory(site, expected_session=expected, deployment_kind=kind)
        release_id = _release_id("bootstrap")
        prefix = f"authority/releases/{release_id}"
        database_object = _upload_immutable(
            store,
            f"{prefix}/chip_strategy.db.zst",
            bundle / "chip_strategy.db.zst",
            content_type="application/zstd",
        )
        site_object = _upload_immutable(
            store, f"{prefix}/site.tar.zst", bundle / "site.tar.zst", content_type="application/zstd"
        )
        pointer = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": utc_now(),
            "release_id": release_id,
            "source_release_id": release_id,
            "stage": "bootstrap",
            "publish_target": "shadow",
            "expected_session": expected,
            "site_deployment_kind": kind,
            "manifest_sha256": sha256_file(manifest),
            "pipeline_status": "bootstrap",
            "bootstrap_provenance": provenance,
            "artifacts": {
                "database": database_object.as_dict(),
                "site": site_object.as_dict(),
                "state": None,
            },
        }
        validate_pointer(pointer)
        store.write_json(f"{prefix}/authority.json", pointer, if_generation_match=0)
        store.write_json(POINTER_KEY, pointer, if_generation_match=0)
        print(json.dumps({"status": "seeded", "restore": restored, "pointer": pointer}, indent=2))
    return 0


def seed_preloaded_authority(args: argparse.Namespace, store: ObjectStore) -> int:
    """Restore the closed four-file portable bundle already uploaded to GCS.

    The bootstrap upload is intentionally separate from the container image so
    a 1+ GiB SQLite source never bloats Artifact Registry or Cloud Build.  The
    same validator used by the OCI preloaded-bundle path still proves the
    production cache provenance before any authority pointer can be created.
    """

    expected = {
        "SHA256SUMS",
        "authority.json",
        "chip_strategy.db.zst",
        "site.tar.zst",
    }
    observed = {
        key.removeprefix(f"{PRELOADED_PREFIX}/")
        for key, _ in store.list_objects(f"{PRELOADED_PREFIX}/")
    }
    if observed != expected:
        raise AuthorityError(
            "preloaded bootstrap object set is not the exact portable four-file bundle: "
            f"expected={sorted(expected)} observed={sorted(observed)}"
        )
    with tempfile.TemporaryDirectory(prefix="gcp-preloaded-seed-") as temporary:
        bundle = Path(temporary)
        for name in sorted(expected):
            size = store.download_file(f"{PRELOADED_PREFIX}/{name}", bundle / name)
            if size <= 0:
                raise AuthorityError(f"preloaded bootstrap object is empty: {name}")
        local_args = argparse.Namespace(bundle=bundle)
        return seed_authority(local_args, store)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Transactional Google Cloud Run authority pipeline")
    parser.add_argument("--bucket", default=os.getenv("TWN_STOCK_GCS_BUCKET"), required=not os.getenv("TWN_STOCK_GCS_BUCKET"))
    parser.add_argument("--root", type=Path, default=Path(os.getenv("TWN_STOCK_GCP_WORK_ROOT", "/workspace")))
    parser.add_argument("--repo", type=Path, default=Path(os.getenv("TWN_STOCK_REPO", "/app")))
    parser.add_argument("--python", type=Path, default=Path(os.getenv("TWN_STOCK_PYTHON", sys.executable)))
    subparsers = parser.add_subparsers(dest="command", required=True)
    seed = subparsers.add_parser("seed")
    seed.add_argument("--bundle", type=Path, required=True)
    subparsers.add_parser("seed-preloaded")
    stage_hosted = subparsers.add_parser("stage-hosted-checkpoint")
    stage_hosted.add_argument("--bundle", type=Path, required=True)
    reconcile = subparsers.add_parser("reconcile-hosted")
    reconcile.add_argument("--checkpoint-prefix", required=True)
    reconcile.add_argument(
        "--checkpoint-generation",
        action="append",
        default=[],
        metavar="NAME=GENERATION",
    )
    reconcile.add_argument("--lease-ttl-seconds", type=int, default=10800)
    run = subparsers.add_parser("run")
    run.add_argument("stage", choices=STAGES)
    run.add_argument("--publish", choices=["none", "shadow", "production"], default=os.getenv("TWN_STOCK_PUBLISH", "shadow"))
    run.add_argument("--refresh-mode", choices=["daily", "full", "bootstrap", "warm"], default="daily")
    run.add_argument("--cloudflare-project", default=os.getenv("CLOUDFLARE_PAGES_PROJECT", "twn-stock-market-analysis"))
    run.add_argument("--shadow-branch", default=os.getenv("CLOUDFLARE_SHADOW_BRANCH", "gcp-shadow"))
    run.add_argument("--shadow-url", default=os.getenv("CLOUDFLARE_SHADOW_URL", "https://gcp-shadow.twn-stock-market-analysis.pages.dev"))
    run.add_argument("--production-url", default=os.getenv("CLOUDFLARE_PRODUCTION_URL", "https://twn-stock-market-analysis.pages.dev"))
    run.add_argument("--lease-ttl-seconds", type=int, default=10800)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    if (
        args.command == "run"
        and getattr(args, "stage", None) == "mainforce"
        and not is_mainforce_window_child()
    ):
        try:
            return supervise_mainforce(
                [sys.executable, "-m", "scripts.ops.gcp_pipeline", *raw_argv]
            )
        except MainforceWindowError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    store = GCSObjectStore(args.bucket)
    try:
        if args.command == "seed":
            return seed_authority(args, store)
        if args.command == "seed-preloaded":
            return seed_preloaded_authority(args, store)
        if args.command == "stage-hosted-checkpoint":
            report = stage_hosted_checkpoint(args, store)
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command == "reconcile-hosted":
            return reconcile_hosted_authority(args, store)
        return run_cloud_job(args, store)
    except (
        AuthorityError,
        BundleError,
        GenerationConflict,
        MainforceWindowError,
        OSError,
        reconcile_history.ReconciliationError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
