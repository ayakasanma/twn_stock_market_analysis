#!/usr/bin/env python3
"""Create and round-trip-verify a Cloud Run authority backup.

The operational GCS authority is already immutable, but cutover additionally
requires a logically independent SQLite snapshot. This job restores the
generation-pinned current authority, creates a SQLite online backup plus a
closed site archive, validates a local isolated restore, uploads the four-file
release to a separate GCS backup namespace, downloads it again, repeats the
full restore contract, and only then commits immutable evidence in GCS. An R2
third copy is optional and is never required for acceptance.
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
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.ops import oci_pipeline
from scripts.ops.gcp_pipeline import (
    POINTER_KEY,
    AuthorityError,
    GCSObjectStore,
    GenerationConflict,
    ObjectStore,
    _site_tar,
    canonical_json,
    materialize_authority,
    parse_utc,
    sha256_file,
    utc_now,
    validate_ephemeral_root,
    validate_pointer,
    writer_lease,
)
from scripts.ops.oci_bootstrap_contract import validate_bootstrap_authority
from scripts.ops.restore_authority_bundle import (
    MAX_DATABASE_BYTES,
    MAX_SITE_TAR_BYTES,
    decompress_zstd,
    run_zstd_test,
    safe_extract_site,
)


EVIDENCE_PREFIX = "evidence/backups"
LATEST_EVIDENCE_KEY = "evidence/latest-backup.json"
COMMIT_PREFIX = "evidence/backup-commits"
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
BACKUP_FILES = frozenset(
    {"SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst"}
)


def _format_precise_utc(value: datetime) -> str:
    """Serialize one UTC instant with an explicit six-digit fraction."""

    if value.tzinfo is None:
        raise ValueError("backup timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    path.write_bytes(raw)


def _sqlite_online_backup(source: Path, destination: Path) -> None:
    uri = f"file:{source.resolve().as_posix()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as src, contextlib.closing(
        sqlite3.connect(destination)
    ) as dst:
        src.execute("PRAGMA query_only=ON")
        src.backup(dst, pages=4096, sleep=0.05)
        row = dst.execute("PRAGMA quick_check").fetchone()
        if not row or row[0] != "ok":
            raise AuthorityError("logical SQLite backup quick_check failed")


def _zstd(source: Path, destination: Path) -> None:
    subprocess.run(
        ["zstd", "-q", "-T1", "-6", "-f", str(source), "-o", str(destination)],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    run_zstd_test(destination)


def _write_sums(release: Path) -> None:
    names = ("authority.json", "chip_strategy.db.zst", "site.tar.zst")
    rows = [f"{sha256_file(release / name)}  {name}" for name in names]
    (release / "SHA256SUMS").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _parse_sums(path: Path) -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)", line)
        if not match or match.group(2) in rows:
            raise AuthorityError("backup SHA256SUMS is malformed")
        rows[match.group(2)] = match.group(1)
    if set(rows) != BACKUP_FILES - {"SHA256SUMS"}:
        raise AuthorityError("backup SHA256SUMS has an unexpected file set")
    return rows


def verify_backup_release(release: Path) -> dict[str, Any]:
    observed = {path.name for path in release.iterdir() if path.is_file() and not path.is_symlink()}
    if observed != BACKUP_FILES or any(path.is_symlink() for path in release.iterdir()):
        raise AuthorityError("backup release is not the exact closed four-file set")
    sums = _parse_sums(release / "SHA256SUMS")
    for name, digest in sums.items():
        if sha256_file(release / name) != digest:
            raise AuthorityError(f"backup SHA-256 mismatch: {name}")
    metadata = json.loads((release / "authority.json").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or metadata.get("schema_version") != 1:
        raise AuthorityError("backup authority metadata is invalid")
    run_zstd_test(release / "chip_strategy.db.zst")
    run_zstd_test(release / "site.tar.zst")
    # Cloud Run's default /tmp is charged to container memory.  Keep the
    # expanded database, tar and isolated site on the release's verified
    # dedicated ext4 workspace, not on that memory-backed filesystem.
    with tempfile.TemporaryDirectory(
        prefix="gcp-backup-restore-", dir=str(release.parent)
    ) as temporary:
        root = Path(temporary)
        database = root / "chip_strategy.db"
        site_tar = root / "site.tar"
        site = root / "site"
        decompress_zstd(
            release / "chip_strategy.db.zst", database, max_bytes=MAX_DATABASE_BYTES
        )
        decompress_zstd(release / "site.tar.zst", site_tar, max_bytes=MAX_SITE_TAR_BYTES)
        safe_extract_site(site_tar, site)
        contract = validate_bootstrap_authority(database, site)
        baseline = contract["site"]["baseline"]
        manifest = site / "static-api" / "_manifest.json"
        if sha256_file(manifest) != metadata.get("site_manifest_sha256"):
            raise AuthorityError("restored backup site manifest differs from sealed authority")
        if int(contract["database"].get("target_kline_stock_count") or 0) < 1800:
            raise AuthorityError("restored backup target K-line coverage is below 1,800")
        if contract["database"].get("required_stock_id") != "8358" or int(
            contract["database"].get("required_stock_kline_count") or 0
        ) < 1:
            raise AuthorityError("restored backup has no positive 8358 target K-line")
        return {
            "database_sha256": sha256_file(database),
            "database_bytes": database.stat().st_size,
            "site_manifest_sha256": sha256_file(manifest),
            "authority_target_date": contract["database"]["site_authority_target"],
            "target_kline_stocks": contract["database"]["target_kline_stock_count"],
            "required_stock_id": contract["database"]["required_stock_id"],
            "required_stock_kline_count": contract["database"]["required_stock_kline_count"],
            "site_contract": baseline,
            "authority_contract": contract,
        }


class R2Store:
    def __init__(self, *, endpoint: str, bucket: str, access_key: str, secret_key: str) -> None:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover - production image gate
            raise AuthorityError("boto3 is required for R2 backup") from exc
        if not endpoint.startswith("https://") or not bucket:
            raise AuthorityError("R2 endpoint/bucket are invalid")
        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="auto",
            config=Config(
                connect_timeout=20,
                read_timeout=120,
                retries={"max_attempts": 3, "mode": "standard"},
                signature_version="s3v4",
            ),
        )

    def upload_release(self, release: Path, prefix: str) -> list[str]:
        uploaded: list[str] = []
        try:
            for name in sorted(BACKUP_FILES):
                path = release / name
                key = f"{prefix}/{name}"
                digest = sha256_file(path)
                self.client.upload_file(
                    str(path),
                    self.bucket,
                    key,
                    ExtraArgs={"Metadata": {"sha256": digest}},
                )
                head = self.client.head_object(Bucket=self.bucket, Key=key)
                if int(head.get("ContentLength") or -1) != path.stat().st_size or (
                    head.get("Metadata") or {}
                ).get("sha256") != digest:
                    raise AuthorityError(f"R2 object identity mismatch after upload: {key}")
                uploaded.append(key)
            return uploaded
        except Exception:
            self.purge(uploaded)
            raise

    def download_release(self, prefix: str, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=False)
        for name in sorted(BACKUP_FILES):
            self.client.download_file(self.bucket, f"{prefix}/{name}", str(destination / name))

    def purge(self, keys: list[str]) -> None:
        if not keys:
            return
        with contextlib.suppress(Exception):
            self.client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
            )


def _r2_from_env() -> R2Store | None:
    endpoint = os.getenv("TWN_STOCK_R2_ENDPOINT", "")
    bucket = os.getenv("TWN_STOCK_R2_BUCKET", "")
    access_key = os.getenv("TWN_STOCK_R2_ACCESS_KEY_ID", "")
    secret_key = os.getenv("TWN_STOCK_R2_SECRET_ACCESS_KEY", "")
    configured = tuple(bool(value) for value in (endpoint, bucket, access_key, secret_key))
    if not any(configured):
        return None
    if not all(configured):
        raise AuthorityError("R2 backup configuration is incomplete")
    return R2Store(
        endpoint=endpoint,
        bucket=bucket,
        access_key=access_key,
        secret_key=secret_key,
    )


def _read_latest(store: ObjectStore) -> tuple[bytes | None, int]:
    try:
        return store.read_bytes(LATEST_EVIDENCE_KEY)
    except FileNotFoundError:
        return None, 0


def _restore_latest(
    store: ObjectStore,
    *,
    previous: bytes | None,
    current_generation: int | None,
) -> None:
    if current_generation is None:
        return
    if previous is None:
        store.delete(LATEST_EVIDENCE_KEY, if_generation_match=current_generation)
    else:
        store.write_bytes(
            LATEST_EVIDENCE_KEY,
            previous,
            if_generation_match=current_generation,
            content_type="application/json; charset=utf-8",
        )


def _prune_gcs_backups(
    store: ObjectStore,
    *,
    current_stamp: str,
    keep_target_dates: int = 8,
) -> dict[str, Any]:
    """Retain one restorable backup for each of the newest target dates.

    Repeated manual backups for one unchanged authority must not consume the
    storage budget or evict a distinct trading-session proof. Only evidence
    with an independent committed marker participates in retention.
    """

    committed: set[str] = set()
    for key, listed_generation in store.list_objects(f"{COMMIT_PREFIX}/"):
        match = re.fullmatch(r"evidence/backup-commits/([0-9]{8}T[0-9]{6}Z)\.json", key)
        if not match:
            raise AuthorityError(f"unexpected object in backup commit namespace: {key}")
        marker, generation = store.read_json(key)
        stamp = match.group(1)
        if (
            generation != listed_generation
            or marker.get("status") != "committed"
            or marker.get("backup_release") != stamp
            or marker.get("evidence_key") != f"{EVIDENCE_PREFIX}/{stamp}.json"
        ):
            raise AuthorityError(f"backup commit marker is invalid during retention: {key}")
        committed.add(stamp)

    by_target: dict[str, list[str]] = {}
    for key, listed_generation in store.list_objects(f"{EVIDENCE_PREFIX}/"):
        match = re.fullmatch(r"evidence/backups/([0-9]{8}T[0-9]{6}Z)\.json", key)
        if not match:
            raise AuthorityError(f"unexpected object in backup evidence namespace: {key}")
        stamp = match.group(1)
        if stamp not in committed:
            continue
        evidence, generation = store.read_json(key)
        if generation != listed_generation:
            raise AuthorityError(f"backup evidence generation changed during retention: {key}")
        target = str(evidence.get("authority_target_date") or "")
        try:
            datetime.strptime(target, "%Y-%m-%d")
        except ValueError as exc:
            raise AuthorityError(f"committed backup has an invalid target date: {key}") from exc
        by_target.setdefault(target, []).append(stamp)

    retained = {current_stamp}
    for target in sorted(by_target, reverse=True)[:keep_target_dates]:
        retained.add(max(by_target[target]))

    deleted: list[str] = []
    for key, generation in store.list_objects("backups/releases/"):
        match = re.fullmatch(
            r"backups/releases/([0-9]{8}T[0-9]{6}Z)/(SHA256SUMS|authority\.json|chip_strategy\.db\.zst|site\.tar\.zst)",
            key,
        )
        if not match:
            raise AuthorityError(f"unexpected object in backup release namespace: {key}")
        if match.group(1) not in retained:
            store.delete(key, if_generation_match=generation)
            deleted.append(key)
    return {
        "status": "success",
        "retained_releases": sorted(retained),
        "deleted_object_count": len(deleted),
    }


def run_backup(args: argparse.Namespace, store: ObjectStore, r2: R2Store | None) -> int:
    started = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    owner = os.getenv("CLOUD_RUN_EXECUTION", "local-backup") + ":backup"
    uploaded: list[str] = []
    r2_prefix = ""
    evidence_key = ""
    evidence_generation: int | None = None
    latest_generation: int | None = None
    previous_latest: bytes | None = None
    commit_key = ""
    commit_generation: int | None = None
    gcs_backup_objects: list[tuple[str, int]] = []
    with writer_lease(store, owner=owner, ttl_seconds=args.lease_ttl_seconds):
        pointer, pointer_generation = store.read_json(POINTER_KEY)
        validate_pointer(pointer)
        # ``started`` is intentionally the wall-clock duration origin and may
        # precede a wait for the global writer lease.  Capture a second,
        # authority-specific timestamp only after the lease is held and the
        # exact generation-pinned pointer has been read.  Acceptance uses this
        # instant as its lineage cutoff so a writer that completed while this
        # backup was waiting for the lease is not incorrectly excluded.
        # Keep sub-second precision here. ``backup_started_at`` also retains
        # microseconds, so truncating only this lease-held instant can make a
        # correctly ordered pair appear inverted to acceptance.
        authority_snapshot_at = _format_precise_utc(datetime.now(timezone.utc))
        authority_pointer_sha256 = sha256_bytes(canonical_json(pointer))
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
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            if not STAMP_RE.fullmatch(stamp):  # pragma: no cover - defensive
                raise AuthorityError("generated backup stamp is invalid")
            release = root / "backup" / stamp
            release.mkdir(parents=True)
            source_database = root / "db" / "current" / "chip_strategy.db"
            source_site = root / "site" / "current"
            logical_database = root / ".backup-work" / "chip_strategy.db"
            logical_database.parent.mkdir(mode=0o700)
            _sqlite_online_backup(source_database, logical_database)
            _zstd(logical_database, release / "chip_strategy.db.zst")
            site_tar = root / ".backup-work" / "site.tar"
            _site_tar(source_site, site_tar)
            _zstd(site_tar, release / "site.tar.zst")
            # Compression has already passed zstd integrity checks.  These
            # scratch inputs are not recovery artifacts; release disk space
            # before creating the independently restored copy.
            logical_database.unlink()
            site_tar.unlink()
            metadata = {
                "schema_version": 1,
                "created_at": authority_snapshot_at,
                "authority_snapshot_at": authority_snapshot_at,
                "authority_pointer_generation": pointer_generation,
                "authority_release_id": pointer["release_id"],
                "authority_stage": pointer["stage"],
                "authority_target_date": pointer.get("expected_session"),
                "authority_pointer_sha256": authority_pointer_sha256,
                "source_database_sha256": sha256_file(source_database),
                "site_manifest_sha256": pointer["manifest_sha256"],
                "site_deployment_kind": pointer["site_deployment_kind"],
            }
            _atomic_json(release / "authority.json", metadata)
            _write_sums(release)
            local_restore = verify_backup_release(release)
            local_restore_verified_at = utc_now()

            gcs_prefix = f"backups/releases/{stamp}"
            for name in sorted(BACKUP_FILES):
                key = f"{gcs_prefix}/{name}"
                generation = store.upload_file(
                    key,
                    release / name,
                    if_generation_match=0,
                    content_type="application/octet-stream",
                )
                gcs_backup_objects.append((key, generation))
            gcs_restore_dir = root / "restore-drills" / f"gcs-{stamp}"
            gcs_restore_dir.mkdir(parents=True)
            for name in sorted(BACKUP_FILES):
                store.download_file(f"{gcs_prefix}/{name}", gcs_restore_dir / name)
            gcs_restore = verify_backup_release(gcs_restore_dir)
            restore_verified_at = utc_now()
            if gcs_restore != local_restore:
                raise AuthorityError("GCS backup round-trip differs from the local isolated restore")

            r2_evidence: dict[str, Any] = {
                "provider": "disabled",
                "optional": True,
                "round_trip_verified": False,
            }
            if r2 is not None:
                r2_prefix = f"daily/{stamp}"
                uploaded = r2.upload_release(release, r2_prefix)
                offsite = root / "restore-drills" / f"r2-{stamp}"
                r2.download_release(r2_prefix, offsite)
                offsite_restore = verify_backup_release(offsite)
                if offsite_restore != local_restore:
                    raise AuthorityError("R2 round-trip restore differs from the local isolated restore")
                r2_evidence = {
                    "provider": "cloudflare-r2",
                    "bucket": r2.bucket,
                    "prefix": r2_prefix,
                    "object_count": len(uploaded),
                    "round_trip_verified": True,
                    "verified_at": utc_now(),
                }

            current_after, generation_after = store.read_json(POINTER_KEY)
            if generation_after != pointer_generation or canonical_json(current_after) != canonical_json(pointer):
                raise AuthorityError("authority pointer changed during backup")
            pending_evidence = {
                "schema_version": 1,
                "status": "success",
                "evidence_commit_state": "pending",
                "backup_release": stamp,
                "backup_started_at": started.isoformat(),
                "authority_snapshot_at": authority_snapshot_at,
                "local_restore_verified_at": local_restore_verified_at,
                "restore_verified_at": restore_verified_at,
                "elapsed_seconds": round(time.monotonic() - started_monotonic, 3),
                "authority_release_id": pointer["release_id"],
                "authority_pointer_generation": pointer_generation,
                "authority_pointer_sha256": metadata["authority_pointer_sha256"],
                "authority_target_date": local_restore["authority_target_date"],
                "authority_database_sha256": metadata["source_database_sha256"],
                "authority_site_manifest_sha256": metadata["site_manifest_sha256"],
                **local_restore,
                "backup_storage": {
                    "provider": "gcs",
                    "prefix": gcs_prefix,
                    "object_count": len(gcs_backup_objects),
                    "round_trip_verified": True,
                    "objects": [
                        {
                            "key": key,
                            "generation": generation,
                            "sha256": sha256_file(release / Path(key).name),
                            "size": (release / Path(key).name).stat().st_size,
                        }
                        for key, generation in gcs_backup_objects
                    ],
                },
                "offsite": r2_evidence,
                "resource_usage": {"available": False, "reason": "pending final guard"},
                "storage_after": validate_ephemeral_root(root),
            }
            evidence_key = f"{EVIDENCE_PREFIX}/{stamp}.json"
            previous_latest, previous_latest_generation = _read_latest(store)
            evidence_generation = store.write_json(
                evidence_key, pending_evidence, if_generation_match=0
            )
            latest_generation = store.write_json(
                LATEST_EVIDENCE_KEY,
                pending_evidence,
                if_generation_match=previous_latest_generation,
            )

            guarded_at = utc_now()
            elapsed = round(time.monotonic() - started_monotonic, 3)
            if elapsed > 7200:
                raise AuthorityError("backup exceeded the two-hour final guard")
            committed_evidence = {
                **pending_evidence,
                "evidence_commit_state": "awaiting_guard",
                "verified_at": guarded_at,
                "final_guarded_at": guarded_at,
                "elapsed_seconds": elapsed,
                "resource_usage": oci_pipeline.capture_resource_usage(terminal_success=True),
                "storage_after": validate_ephemeral_root(root),
            }
            evidence_generation = store.write_json(
                evidence_key,
                committed_evidence,
                if_generation_match=evidence_generation,
            )
            latest_generation = store.write_json(
                LATEST_EVIDENCE_KEY,
                committed_evidence,
                if_generation_match=latest_generation,
            )
            historical_raw, historical_generation = store.read_bytes(evidence_key)
            latest_raw, observed_latest_generation = store.read_bytes(LATEST_EVIDENCE_KEY)
            if (
                historical_generation != evidence_generation
                or observed_latest_generation != latest_generation
                or historical_raw != latest_raw
                or historical_raw != canonical_json(committed_evidence)
            ):
                raise AuthorityError("backup latest/historical evidence pair is not byte-identical")
            evidence_sha256 = sha256_bytes(historical_raw)
            commit_key = f"{COMMIT_PREFIX}/{stamp}.json"
            commit = {
                "schema_version": 1,
                "status": "committed",
                "backup_release": stamp,
                "evidence_key": evidence_key,
                "evidence_generation": evidence_generation,
                "latest_key": LATEST_EVIDENCE_KEY,
                "latest_generation": latest_generation,
                "evidence_sha256": evidence_sha256,
                "authority_release_id": pointer["release_id"],
                "guarded_at": guarded_at,
                "elapsed_seconds": elapsed,
                "resource_usage": committed_evidence["resource_usage"],
            }
            commit_generation = store.write_json(commit_key, commit, if_generation_match=0)
            marker, observed_commit_generation = store.read_json(commit_key)
            if observed_commit_generation != commit_generation or marker != commit:
                raise AuthorityError("backup final-guard commit marker identity failed")
            try:
                cleanup = _prune_gcs_backups(store, current_stamp=stamp)
            except Exception as exc:  # cleanup cannot invalidate a durable backup
                cleanup = {"status": "warning", "error": str(exc)[:1000]}
            print(
                json.dumps(
                    {
                        "status": "committed",
                        "evidence": committed_evidence,
                        "commit": commit,
                        "cleanup": cleanup,
                    },
                    indent=2,
                )
            )
            return 0
        except Exception:
            if commit_key and commit_generation is not None:
                with contextlib.suppress(Exception):
                    store.delete(commit_key, if_generation_match=commit_generation)
            if evidence_key and evidence_generation is not None:
                with contextlib.suppress(Exception):
                    store.delete(evidence_key, if_generation_match=evidence_generation)
            with contextlib.suppress(Exception):
                _restore_latest(
                    store,
                    previous=previous_latest,
                    current_generation=latest_generation,
                )
            if r2 is not None:
                r2.purge(uploaded)
            for key, generation in gcs_backup_objects:
                with contextlib.suppress(Exception):
                    store.delete(key, if_generation_match=generation)
            raise
        finally:
            for child in list(root.iterdir()) if root.exists() else []:
                if child.name == "lost+found":
                    continue
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() and not child.is_symlink() else child.unlink(missing_ok=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cloud Run isolated backup and GCS round-trip gate")
    parser.add_argument("--bucket", default=os.getenv("TWN_STOCK_GCS_BUCKET"), required=not os.getenv("TWN_STOCK_GCS_BUCKET"))
    parser.add_argument("--root", type=Path, default=Path(os.getenv("TWN_STOCK_GCP_WORK_ROOT", "/workspace")))
    parser.add_argument("--lease-ttl-seconds", type=int, default=7200)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run_backup(args, GCSObjectStore(args.bucket), _r2_from_env())
    except (AuthorityError, GenerationConflict, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
