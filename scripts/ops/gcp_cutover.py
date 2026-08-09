#!/usr/bin/env python3
"""Fail-closed GCP authority cutover to Cloudflare Pages production.

The operator must pause Cloud Scheduler before invoking this one-shot job.
The job proves that state through the Scheduler API, takes the global GCS
writer lease, runs a fresh five-session acceptance check under that lease,
and deploys the exact accepted site bytes.  Any indeterminate deployment or
post-deploy verification failure rolls Cloudflare Pages back to the exact
successful production deployment captured before the attempt.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit

from scripts.ops import audit_full_history_migration, gcp_shadow_acceptance, oci_pipeline
from scripts.ops.gcp_pipeline import (
    HOSTED_CHECKPOINT_FILES,
    POINTER_KEY,
    PRELOADED_PREFIX,
    PRODUCTION_CUTOVER_KEY,
    AuthorityError,
    GCSObjectStore,
    GenerationConflict,
    ObjectStore,
    canonical_json,
    materialize_authority,
    sha256_file,
    utc_now,
    validate_ephemeral_root,
    _validate_history_sources,
    validate_pointer,
    writer_lease,
)
from scripts.ops.gcp_shadow_acceptance import CURRENT_REPORT_KEY
from scripts.ops.restore_authority_bundle import restore_bundle, validate_bundle


PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,57}[a-z0-9]$")
FULL_HISTORY_EVIDENCE_PREFIX = "evidence/migration/full-history-v2"
PRELOADED_SOURCE_FILES = {
    "SHA256SUMS",
    "authority.json",
    "chip_strategy.db.zst",
    "site.tar.zst",
}


def _audit_hosted_checkpoints(
    store: ObjectStore,
    pointer: dict[str, Any],
    pointer_generation: int,
    audit_root: Path,
    candidate_database: Path,
    candidate_site: Path,
) -> list[dict[str, Any]]:
    history_sources = _validate_history_sources(pointer.get("history_sources"))
    if not history_sources:
        raise AuthorityError(
            "latest authority is not bound to a hosted production checkpoint"
        )
    results: list[dict[str, Any]] = []
    for index, checkpoint in enumerate(history_sources["hosted_checkpoints"], 1):
        prefix = str(checkpoint["prefix"])
        expected = {
            str(row["key"]): int(row["generation"])
            for row in checkpoint["objects"]
        }
        before = dict(store.list_objects(f"{prefix}/"))
        if before != expected:
            raise AuthorityError(f"hosted checkpoint changed or is incomplete: {prefix}")

        checkpoint_root = audit_root / f"hosted-{index}"
        bundle = checkpoint_root / "bundle"
        source_database = checkpoint_root / "source.db"
        source_site = checkpoint_root / "source-site"
        bundle.mkdir(parents=True)
        observed_objects: list[dict[str, Any]] = []
        expected_by_key = {
            str(row["key"]): row for row in checkpoint["objects"]
        }
        for key in sorted(expected):
            destination = bundle / key.rsplit("/", 1)[-1]
            size = store.download_file(key, destination)
            expected_row = expected_by_key[key]
            if (
                size != int(expected_row["size"])
                or sha256_file(destination) != expected_row["sha256"]
            ):
                raise AuthorityError(f"hosted checkpoint bytes differ: {key}")
            observed_objects.append(dict(expected_row))
        if (
            {path.name for path in bundle.iterdir()} != HOSTED_CHECKPOINT_FILES
            or dict(store.list_objects(f"{prefix}/")) != before
        ):
            raise AuthorityError(f"hosted checkpoint changed during restore: {prefix}")

        provenance = validate_bundle(bundle)
        try:
            authority = json.loads(
                (bundle / "authority.json").read_text(encoding="utf-8")
            )
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise AuthorityError("hosted checkpoint authority metadata is malformed") from exc
        if (
            not isinstance(authority, dict)
            or authority.get("kind") != "hosted-production-authority-checkpoint"
        ):
            raise AuthorityError("hosted checkpoint authority kind is invalid")
        restored = restore_bundle(bundle, source_database, source_site)
        if sha256_file(source_database) != checkpoint["source_database_sha256"]:
            raise AuthorityError("hosted checkpoint restored database hash differs")

        evidence_binding = checkpoint["reconciliation_evidence"]
        evidence_raw, evidence_generation = store.read_bytes(
            str(evidence_binding["key"])
        )
        if (
            evidence_generation != evidence_binding["generation"]
            or hashlib.sha256(evidence_raw).hexdigest()
            != evidence_binding["sha256"]
        ):
            raise AuthorityError("hosted reconciliation evidence changed or is unavailable")
        try:
            reconciliation_evidence = json.loads(evidence_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuthorityError("hosted reconciliation evidence is malformed") from exc
        reconciliation = (
            reconciliation_evidence.get("reconciliation")
            if isinstance(reconciliation_evidence, dict)
            else None
        )
        checkpoint_evidence = (
            reconciliation_evidence.get("checkpoint")
            if isinstance(reconciliation_evidence, dict)
            else None
        )
        if (
            not isinstance(reconciliation_evidence, dict)
            or reconciliation_evidence.get("schema_version") != 1
            or reconciliation_evidence.get("status") != "success"
            or not isinstance(reconciliation, dict)
            or reconciliation.get("historical_missing_after") != 0
            or reconciliation.get("historical_rows_inserted")
            != reconciliation.get("historical_missing_before")
            or not isinstance(checkpoint_evidence, dict)
            or checkpoint_evidence.get("prefix") != prefix
            or checkpoint_evidence.get("source_database_sha256")
            != checkpoint["source_database_sha256"]
        ):
            raise AuthorityError("hosted reconciliation evidence contract is invalid")

        source_archive = {
            "status": "verified",
            "kind": "hosted-production-authority-checkpoint",
            "prefix": prefix,
            "source_database_sha256": checkpoint["source_database_sha256"],
            "source_site_manifest_sha256": sha256_file(
                source_site / "static-api" / "_manifest.json"
            ),
            "objects": observed_objects,
            "provenance": provenance,
            "checkpoint_authority": authority,
            "restore": restored,
        }
        report = audit_full_history_migration.audit(
            source_database,
            candidate_database,
            source_site,
            candidate_site,
            source_archive=source_archive,
            authority_pointer=pointer,
            authority_pointer_generation=pointer_generation,
        )
        if report.get("status") != "success":
            raise AuthorityError(
                f"latest authority does not preserve hosted checkpoint {prefix}: "
                + "; ".join(str(error) for error in report.get("errors") or [])[:2000]
            )
        results.append(
            {
                "prefix": prefix,
                "source_database_sha256": checkpoint["source_database_sha256"],
                "objects": observed_objects,
                "reconciliation_evidence": dict(evidence_binding),
                "historical_rows_inserted": reconciliation[
                    "historical_rows_inserted"
                ],
                "report": report,
            }
        )
    return results


def _clean_root(root: Path) -> None:
    if not root.exists():
        root.mkdir(parents=True)
        return
    if root.is_symlink():
        raise AuthorityError("cutover work root may not be a symlink")
    for child in root.iterdir():
        if child.name == "lost+found":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def scheduler_state(project: str, region: str, job: str) -> str:
    try:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
    except ImportError as exc:  # pragma: no cover - production image gate
        raise AuthorityError("google-auth is required for the cutover scheduler gate") from exc
    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    session = AuthorizedSession(credentials)
    name = (
        f"projects/{urllib.parse.quote(project, safe='')}/locations/"
        f"{urllib.parse.quote(region, safe='')}/jobs/{urllib.parse.quote(job, safe='')}"
    )
    response = session.get(
        f"https://cloudscheduler.googleapis.com/v1/{name}", timeout=30
    )
    if response.status_code != 200:
        raise AuthorityError(
            f"Cloud Scheduler state query failed with HTTP {response.status_code}"
        )
    payload = response.json()
    state = str(payload.get("state") or "")
    if not state:
        raise AuthorityError("Cloud Scheduler state response is incomplete")
    return state


def _cloudflare_api(
    method: str,
    path: str,
    *,
    account_id: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    body = canonical_json(payload) if payload is not None else None
    request = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/{path.lstrip('/')}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "twn-stock-gcp-cutover/1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise AuthorityError(f"Cloudflare API {method} failed with HTTP {exc.code}") from exc
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthorityError("Cloudflare API returned invalid JSON") from exc
    if not isinstance(result, dict) or not result.get("success"):
        raise AuthorityError("Cloudflare API reported failure")
    return result.get("result")


def _successful_production_deployments(
    project: str,
    *,
    production_url: str,
    account_id: str,
    token: str,
) -> list[dict[str, Any]]:
    project_result = _cloudflare_api(
        "GET",
        f"pages/projects/{urllib.parse.quote(project, safe='')}",
        account_id=account_id,
        token=token,
    )
    expected_host = (urlsplit(production_url).hostname or "").lower()
    if (
        not isinstance(project_result, dict)
        or project_result.get("name") != project
        or project_result.get("production_branch") != "main"
        or str(project_result.get("subdomain") or "").lower() != expected_host
    ):
        raise AuthorityError(
            "Cloudflare project, production branch, or exact production URL differs"
        )
    query = urllib.parse.urlencode({"env": "production", "per_page": 20})
    result = _cloudflare_api(
        "GET",
        f"pages/projects/{urllib.parse.quote(project, safe='')}/deployments?{query}",
        account_id=account_id,
        token=token,
    )
    if not isinstance(result, list):
        raise AuthorityError("Cloudflare production deployment list is malformed")
    rows = []
    for row in result:
        if not isinstance(row, dict) or row.get("environment") != "production":
            continue
        stage = row.get("latest_stage") or {}
        deployment_id = str(row.get("id") or "")
        if deployment_id and stage.get("status") == "success" and not row.get("is_skipped"):
            rows.append(row)
    return sorted(
        rows,
        key=lambda row: str(row.get("modified_on") or row.get("created_on") or ""),
        reverse=True,
    )


def _manifest_sha256(origin: str) -> str:
    raw, _ = oci_pipeline._fetch_bytes(f"{origin.rstrip('/')}/static-api/_manifest.json")
    return hashlib.sha256(raw).hexdigest()


def _wait_for(
    probe: Callable[[], Any],
    predicate: Callable[[Any], bool],
    *,
    attempts: int = 18,
    delay_seconds: float = 10,
) -> Any:
    last: Any = None
    for attempt in range(attempts):
        try:
            last = probe()
            if predicate(last):
                return last
        except Exception as exc:  # propagation and rollback polling are bounded
            last = exc
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    raise AuthorityError(f"bounded remote state wait failed: {last}")


def _rollback(
    project: str,
    deployment_id: str,
    production_url: str,
    prior_manifest_sha256: str,
    *,
    account_id: str,
    token: str,
) -> None:
    _cloudflare_api(
        "POST",
        "pages/projects/"
        f"{urllib.parse.quote(project, safe='')}/deployments/"
        f"{urllib.parse.quote(deployment_id, safe='')}/rollback",
        account_id=account_id,
        token=token,
        payload={},
    )
    _wait_for(
        lambda: _manifest_sha256(production_url),
        lambda value: value == prior_manifest_sha256,
    )


def _acceptance_args(args: argparse.Namespace) -> argparse.Namespace:
    return SimpleNamespace(
        root=args.root,
        required_sessions=args.required_sessions,
        shadow_url=args.shadow_url,
        now=None,
    )


def _prove_full_history_migration(
    store: ObjectStore,
    pointer: dict[str, Any],
    pointer_generation: int,
    root: Path,
    candidate_database: Path,
    candidate_site: Path,
) -> dict[str, Any]:
    """Re-audit the latest candidate against the immutable portable authority."""
    audit_root = root / "full-history-audit"
    if audit_root.exists():
        shutil.rmtree(audit_root)
    bundle = audit_root / "bundle"
    source_database = audit_root / "source.db"
    source_site = audit_root / "source-site"
    bundle.mkdir(parents=True)
    try:
        before = dict(store.list_objects(f"{PRELOADED_PREFIX}/"))
        expected_keys = {
            f"{PRELOADED_PREFIX}/{name}" for name in PRELOADED_SOURCE_FILES
        }
        if set(before) != expected_keys or any(generation <= 0 for generation in before.values()):
            raise AuthorityError(
                "portable source authority object set is incomplete or ambiguous"
            )
        objects: list[dict[str, Any]] = []
        for key in sorted(expected_keys):
            destination = bundle / key.rsplit("/", 1)[-1]
            size = store.download_file(key, destination)
            if size <= 0:
                raise AuthorityError(f"portable source authority object is empty: {key}")
            objects.append(
                {
                    "key": key,
                    "generation": before[key],
                    "sha256": sha256_file(destination),
                    "size": size,
                }
            )
        after = dict(store.list_objects(f"{PRELOADED_PREFIX}/"))
        if after != before:
            raise AuthorityError("portable source authority changed during download")
        provenance = validate_bundle(bundle)
        restored = restore_bundle(bundle, source_database, source_site)
        validate_ephemeral_root(root)
        source_archive = {
            "status": "verified",
            "kind": "portable-production-authority",
            "prefix": PRELOADED_PREFIX,
            "source_database_sha256": sha256_file(source_database),
            "source_site_manifest_sha256": sha256_file(
                source_site / "static-api" / "_manifest.json"
            ),
            "objects": objects,
            "provenance": provenance,
            "restore": restored,
        }
        report = audit_full_history_migration.audit(
            source_database,
            candidate_database,
            source_site,
            candidate_site,
            source_archive=source_archive,
            authority_pointer=pointer,
            authority_pointer_generation=pointer_generation,
        )
        if report.get("status") != "success":
            raise AuthorityError(
                "latest authority does not preserve the complete source history: "
                + "; ".join(str(error) for error in report.get("errors") or [])[:2000]
            )
        hosted_checkpoint_audits = _audit_hosted_checkpoints(
            store,
            pointer,
            pointer_generation,
            audit_root,
            candidate_database,
            candidate_site,
        )
        report["hosted_checkpoint_audits"] = hosted_checkpoint_audits
        raw = canonical_json(report)
        report_sha256 = hashlib.sha256(raw).hexdigest()
        key = (
            f"{FULL_HISTORY_EVIDENCE_PREFIX}/{pointer['release_id']}/"
            f"{report_sha256}.json"
        )
        try:
            generation = store.write_bytes(
                key,
                raw,
                if_generation_match=0,
                content_type="application/json; charset=utf-8",
            )
        except Exception:
            observed, generation = store.read_bytes(key)
            if observed != raw:
                raise AuthorityError("full-history evidence commit is indeterminate")
        observed, observed_generation = store.read_bytes(key)
        if observed_generation != generation or observed != raw:
            raise AuthorityError("full-history evidence readback differs")
        return {
            "status": "success",
            "key": key,
            "generation": generation,
            "sha256": report_sha256,
            "authority_release_id": pointer["release_id"],
            "source_database_sha256": source_archive["source_database_sha256"],
            "candidate_database_sha256": report["candidate"]["database_sha256"],
            "source_table_count": report["database"]["source_table_count"],
            "candidate_table_count": report["database"]["candidate_table_count"],
            "historical_preservation_table_count": report["database"][
                "historical_preservation_table_count"
            ],
            "historical_temporal_table_count": report["database"][
                "historical_temporal_table_count"
            ],
            "historical_source_temporal_value_count": report["database"][
                "historical_source_temporal_value_count"
            ],
            "historical_missing_source_temporal_value_count": report["database"][
                "historical_missing_source_temporal_value_count"
            ],
            "source_stock_data_url_count": report["site"][
                "source_stock_data_url_count"
            ],
            "candidate_stock_data_url_count": report["site"][
                "candidate_stock_data_url_count"
            ],
            "hosted_checkpoints": [
                {
                    "prefix": row["prefix"],
                    "source_database_sha256": row["source_database_sha256"],
                    "reconciliation_evidence": row["reconciliation_evidence"],
                }
                for row in hosted_checkpoint_audits
            ],
        }
    finally:
        shutil.rmtree(audit_root, ignore_errors=True)


def run_cutover(
    args: argparse.Namespace,
    store: ObjectStore,
    *,
    scheduler_probe: Callable[[str, str, str], str] = scheduler_state,
) -> dict[str, Any]:
    if scheduler_probe(args.project_id, args.region, args.scheduler_job) != "PAUSED":
        raise AuthorityError("Cloud Scheduler must be PAUSED before production cutover")
    token = os.getenv("CLOUDFLARE_API_TOKEN", "")
    account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    if not token or not account_id:
        raise AuthorityError("Cloudflare production credentials are unavailable")

    owner = os.getenv("CLOUD_RUN_EXECUTION", "local-cutover") + ":cutover"
    with writer_lease(store, owner=owner, ttl_seconds=3600):
        try:
            store.read_json(PRODUCTION_CUTOVER_KEY)
        except FileNotFoundError:
            pass
        else:
            raise AuthorityError("production cutover evidence already exists")

        report = gcp_shadow_acceptance.collect(
            _acceptance_args(args), store, assume_lease=True
        )
        if report.get("status") != "ready":
            raise AuthorityError("fresh five-session acceptance is not ready")
        report_raw, report_generation = store.read_bytes(CURRENT_REPORT_KEY)
        if report_raw != canonical_json(report):
            raise AuthorityError("fresh acceptance bytes differ from current evidence")
        report_sha256 = hashlib.sha256(report_raw).hexdigest()

        pointer, pointer_generation = store.read_json(POINTER_KEY)
        validate_pointer(pointer)
        pointer_sha256 = hashlib.sha256(canonical_json(pointer)).hexdigest()
        authority = report.get("authority") or {}
        if (
            authority.get("release_id") != pointer.get("release_id")
            or authority.get("pointer_generation") != pointer_generation
            or authority.get("pointer_sha256") != pointer_sha256
            or authority.get("manifest_sha256") != pointer.get("manifest_sha256")
        ):
            raise AuthorityError("accepted report does not fingerprint current authority")

        _clean_root(args.root)
        materialize_authority(store, pointer, args.root)
        validate_ephemeral_root(args.root)
        site = (args.root / "site" / "current").resolve(strict=True)
        database = (args.root / "db" / "current" / "chip_strategy.db").resolve(strict=True)
        manifest = site / "static-api" / "_manifest.json"
        if sha256_file(manifest) != pointer["manifest_sha256"]:
            raise AuthorityError("cutover site bytes differ from accepted manifest")
        full_history_migration = _prove_full_history_migration(
            store,
            pointer,
            pointer_generation,
            args.root,
            database,
            site,
        )

        before = _successful_production_deployments(
            args.cloudflare_project,
            production_url=args.production_url,
            account_id=account_id,
            token=token,
        )
        if not before:
            raise AuthorityError("no successful production deployment exists for rollback")
        prior_id = str(before[0]["id"])
        prior_manifest_sha256 = _manifest_sha256(args.production_url)
        env, deploy_env = oci_pipeline.build_runtime_environments(database)
        deploy_started = False
        try:
            deploy_started = True
            oci_pipeline.deploy_pages(
                site,
                project=args.cloudflare_project,
                branch="main",
                repo=args.repo,
                env=deploy_env,
                log_path=args.root / "runs" / "gcp-production-cutover.log",
            )
            remote = oci_pipeline.smoke_pages(
                args.production_url,
                expected_session=pointer["expected_session"],
                expected_manifest_sha256=pointer["manifest_sha256"],
                deployment_kind=pointer["site_deployment_kind"],
            )
            browser = oci_pipeline.browser_smoke_pages(args.production_url, process_env=env)
            if not remote.get("ok") or remote.get("manifest_sha256") != pointer["manifest_sha256"]:
                raise AuthorityError("production HTTP/data contract failed")
            if not browser.get("ok") or int(browser.get("chart_canvas_count") or 0) < 1:
                raise AuthorityError("production Chromium contract failed")
            after = _wait_for(
                lambda: _successful_production_deployments(
                    args.cloudflare_project,
                    production_url=args.production_url,
                    account_id=account_id,
                    token=token,
                ),
                lambda rows: bool(rows) and str(rows[0].get("id") or "") != prior_id,
            )
            new_id = str(after[0]["id"])

            pointer_after, generation_after = store.read_json(POINTER_KEY)
            report_after, report_generation_after = store.read_bytes(CURRENT_REPORT_KEY)
            if (
                generation_after != pointer_generation
                or canonical_json(pointer_after) != canonical_json(pointer)
                or report_generation_after != report_generation
                or report_after != report_raw
            ):
                raise AuthorityError("authority or acceptance changed during production cutover")
            if scheduler_probe(args.project_id, args.region, args.scheduler_job) != "PAUSED":
                raise AuthorityError("Cloud Scheduler resumed during production cutover")
            evidence = {
                "schema_version": 2,
                "status": "success",
                "committed_at": utc_now(),
                "platform": "gcp-cloud-run",
                "authority_release_id": pointer["release_id"],
                "authority_pointer_generation": pointer_generation,
                "authority_pointer_sha256": pointer_sha256,
                "manifest_sha256": pointer["manifest_sha256"],
                "expected_session": pointer["expected_session"],
                "acceptance_generation": report_generation,
                "acceptance_sha256": report_sha256,
                "accepted_suffix": report.get("accepted_suffix"),
                "full_history_migration": full_history_migration,
                "cloudflare_project": args.cloudflare_project,
                "production_url": args.production_url,
                "prior_deployment_id": prior_id,
                "prior_manifest_sha256": prior_manifest_sha256,
                "production_deployment_id": new_id,
                "remote": remote,
                "browser": browser,
                "cloud_run_job": os.getenv("CLOUD_RUN_JOB"),
                "cloud_run_execution": os.getenv("CLOUD_RUN_EXECUTION"),
            }
            try:
                committed_generation = store.write_json(
                    PRODUCTION_CUTOVER_KEY, evidence, if_generation_match=0
                )
            except Exception:
                # A generation-zero upload can commit server-side even if the
                # client loses the response. Confirm the exact bytes before
                # deciding whether production must be rolled back.
                committed, committed_generation = store.read_json(
                    PRODUCTION_CUTOVER_KEY
                )
                if canonical_json(committed) != canonical_json(evidence):
                    raise AuthorityError("cutover evidence commit is indeterminate")
            committed, observed_generation = store.read_json(PRODUCTION_CUTOVER_KEY)
            if (
                observed_generation != committed_generation
                or canonical_json(committed) != canonical_json(evidence)
            ):
                raise AuthorityError("cutover evidence readback does not match")
            deploy_started = False
            return evidence
        except Exception as exc:
            if deploy_started:
                try:
                    _rollback(
                        args.cloudflare_project,
                        prior_id,
                        args.production_url,
                        prior_manifest_sha256,
                        account_id=account_id,
                        token=token,
                    )
                except Exception as rollback_error:
                    raise AuthorityError(
                        f"production cutover failed ({exc}); rollback also failed ({rollback_error})"
                    ) from rollback_error
            raise
        finally:
            with contextlib.suppress(Exception):
                _clean_root(args.root)


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise argparse.ArgumentTypeError("URL must be an HTTPS origin")
    return value.rstrip("/")


def _project(value: str) -> str:
    if not PROJECT_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("invalid Cloudflare Pages project slug")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="One-shot accepted GCP production cutover")
    parser.add_argument(
        "--bucket",
        default=os.getenv("TWN_STOCK_GCS_BUCKET"),
        required=not os.getenv("TWN_STOCK_GCS_BUCKET"),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.getenv("TWN_STOCK_GCP_WORK_ROOT", "/workspace")),
    )
    parser.add_argument(
        "--repo", type=Path, default=Path(os.getenv("TWN_STOCK_REPO", "/app"))
    )
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--scheduler-job", default="twn-stock-dispatcher")
    parser.add_argument("--cloudflare-project", type=_project, required=True)
    parser.add_argument("--shadow-url", type=_origin, required=True)
    parser.add_argument("--production-url", type=_origin, required=True)
    parser.add_argument("--required-sessions", type=int, default=5)
    args = parser.parse_args(argv)
    if not 5 <= args.required_sessions <= 20:
        parser.error("required sessions must be between 5 and 20")
    args.root = args.root.resolve()
    args.repo = args.repo.resolve()
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        evidence = run_cutover(args, GCSObjectStore(args.bucket))
    except (AuthorityError, GenerationConflict, OSError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)[:2000]}), file=sys.stderr)
        return 1
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
