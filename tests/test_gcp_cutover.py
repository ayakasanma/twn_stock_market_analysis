import contextlib
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.ops.gcp_cutover import _successful_production_deployments, run_cutover
from scripts.ops.gcp_pipeline import (
    POINTER_KEY,
    PRODUCTION_CUTOVER_KEY,
    AuthorityError,
    canonical_json,
)
from scripts.ops.gcp_shadow_acceptance import CURRENT_REPORT_KEY


class CutoverStore:
    def __init__(self, pointer, report):
        self.pointer = pointer
        self.report = report
        self.writes = []
        self.cutover = None

    def read_json(self, key):
        if key == PRODUCTION_CUTOVER_KEY:
            if self.cutover is None:
                raise FileNotFoundError(key)
            return self.cutover, 11
        if key == POINTER_KEY:
            return self.pointer, 7
        raise AssertionError(key)

    def read_bytes(self, key):
        if key != CURRENT_REPORT_KEY:
            raise AssertionError(key)
        return canonical_json(self.report), 9

    def write_json(self, key, payload, *, if_generation_match=None):
        self.writes.append((key, payload, if_generation_match))
        self.cutover = payload
        return 11


def fixture(root: Path):
    manifest = b'{"schema_version":1}\n'
    manifest_sha = hashlib.sha256(manifest).hexdigest()
    pointer = {
        "schema_version": 1,
        "release_id": "20260807T020000Z-etf-1234abcd",
        "source_release_id": "20260806T100000Z-full-abcdef12",
        "updated_at": "2026-08-07T02:00:00Z",
        "expected_session": "2026-08-06",
        "stage": "etf",
        "publish_target": "shadow",
        "pipeline_status": "success",
        "site_deployment_kind": "etf",
        "manifest_sha256": manifest_sha,
        "artifacts": {
            "database": {"key": "authority/releases/db", "sha256": "a" * 64, "size": 1},
            "site": {"key": "authority/releases/site", "sha256": "b" * 64, "size": 1},
            "state": {"key": "authority/releases/state", "sha256": "c" * 64, "size": 1},
        },
    }
    pointer_sha = hashlib.sha256(canonical_json(pointer)).hexdigest()
    report = {
        "status": "ready",
        "accepted_suffix": [
            "2026-07-31",
            "2026-08-03",
            "2026-08-04",
            "2026-08-05",
            "2026-08-06",
        ],
        "authority": {
            "release_id": pointer["release_id"],
            "pointer_generation": 7,
            "pointer_sha256": pointer_sha,
            "manifest_sha256": manifest_sha,
        },
    }
    args = SimpleNamespace(
        project_id="project",
        region="us-west1",
        scheduler_job="twn-stock-dispatcher",
        cloudflare_project="production-project",
        shadow_url="https://shadow.pages.dev",
        production_url="https://production.pages.dev",
        required_sessions=5,
        root=root,
        repo=root,
    )
    return args, pointer, report, manifest


def migration_proof(pointer):
    return {
        "status": "success",
        "key": (
            "evidence/migration/full-history-v2/"
            f"{pointer['release_id']}/proof.json"
        ),
        "generation": 13,
        "sha256": "e" * 64,
        "authority_release_id": pointer["release_id"],
    }


class GcpCutoverTests(unittest.TestCase):
    def test_terraform_allows_atomic_cutover_job_removal_and_production_writer_switch(self):
        terraform = Path("ops/gcp/terraform/main.tf").read_text(encoding="utf-8")
        cutover = terraform.split(
            'resource "google_cloud_run_v2_job" "cutover"', 1
        )[1].split('resource "google_cloud_run_v2_job" "writer"', 1)[0]
        writer = terraform.split(
            'resource "google_cloud_run_v2_job" "writer"', 1
        )[1].split('resource "google_cloud_run_v2_job" "bootstrap"', 1)[0]

        self.assertIn('var.publish_target == "shadow"', cutover)
        self.assertIn("deletion_protection = false", cutover)
        self.assertNotIn("var.cutover_enabled", writer)
        self.assertIn("var.cloudflare_production_project != \"\"", writer)
        self.assertIn("var.cloudflare_production_url != \"\"", writer)
        self.assertIn(
            "google_secret_manager_secret_iam_member.pipeline_production_secret_access",
            writer,
        )

        secret_access = terraform.split(
            'resource "google_secret_manager_secret_iam_member" "pipeline_secret_access"',
            1,
        )[1].split(
            'resource "google_secret_manager_secret_iam_member" "pipeline_production_secret_access"',
            1,
        )[0]
        self.assertIn(
            'var.publish_target == "shadow" ? local.required_job_secrets : {}',
            secret_access,
        )
        self.assertIn("local.optional_job_secrets", secret_access)
        self.assertIn("local.optional_r2_secrets", secret_access)

        scheduler = terraform.split(
            'resource "google_cloud_scheduler_job" "dispatcher"', 1
        )[1].split('resource "google_billing_budget" "pipeline"', 1)[0]
        self.assertIn("ignore_changes = [paused]", scheduler)

    def test_cloudflare_project_must_own_exact_main_production_origin(self):
        with patch(
            "scripts.ops.gcp_cutover._cloudflare_api",
            return_value={
                "name": "production-project",
                "production_branch": "main",
                "subdomain": "different.pages.dev",
            },
        ):
            with self.assertRaisesRegex(AuthorityError, "exact production URL"):
                _successful_production_deployments(
                    "production-project",
                    production_url="https://production.pages.dev",
                    account_id="account",
                    token="token",
                )

    def test_scheduler_must_be_paused_before_any_cutover_work(self):
        with tempfile.TemporaryDirectory() as directory:
            args, pointer, report, _ = fixture(Path(directory))
            store = CutoverStore(pointer, report)
            with self.assertRaisesRegex(AuthorityError, "must be PAUSED"):
                run_cutover(args, store, scheduler_probe=lambda *_: "ENABLED")
            self.assertEqual(store.writes, [])

    def test_fresh_acceptance_must_be_ready(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {"CLOUDFLARE_API_TOKEN": "token", "CLOUDFLARE_ACCOUNT_ID": "account"},
        ), patch(
            "scripts.ops.gcp_cutover.writer_lease", return_value=contextlib.nullcontext()
        ), patch(
            "scripts.ops.gcp_cutover.gcp_shadow_acceptance.collect",
            return_value={"status": "collecting"},
        ):
            args, pointer, report, _ = fixture(Path(directory))
            store = CutoverStore(pointer, report)
            with self.assertRaisesRegex(AuthorityError, "acceptance is not ready"):
                run_cutover(args, store, scheduler_probe=lambda *_: "PAUSED")
            self.assertEqual(store.writes, [])

    def test_success_commits_fingerprinted_cutover_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args, pointer, report, manifest = fixture(root)
            store = CutoverStore(pointer, report)

            def materialize(_store, _pointer, target):
                (target / "site" / "current" / "static-api").mkdir(parents=True)
                (target / "site" / "current" / "static-api" / "_manifest.json").write_bytes(
                    manifest
                )
                (target / "db" / "current").mkdir(parents=True)
                (target / "db" / "current" / "chip_strategy.db").write_bytes(b"db")

            before = {"id": "old", "environment": "production"}
            after = {"id": "new", "environment": "production"}
            with patch.dict(
                os.environ,
                {
                    "CLOUDFLARE_API_TOKEN": "token",
                    "CLOUDFLARE_ACCOUNT_ID": "account",
                    "CLOUD_RUN_EXECUTION": "execution",
                },
            ), patch(
                "scripts.ops.gcp_cutover.writer_lease", return_value=contextlib.nullcontext()
            ), patch(
                "scripts.ops.gcp_cutover.gcp_shadow_acceptance.collect", return_value=report
            ) as collect_mock, patch(
                "scripts.ops.gcp_cutover.materialize_authority", side_effect=materialize
            ), patch(
                "scripts.ops.gcp_cutover.validate_ephemeral_root"
            ), patch(
                "scripts.ops.gcp_cutover._prove_full_history_migration",
                return_value=migration_proof(pointer),
            ), patch(
                "scripts.ops.gcp_cutover._successful_production_deployments",
                side_effect=[[before], [after]],
            ), patch(
                "scripts.ops.gcp_cutover._manifest_sha256", return_value="d" * 64
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.build_runtime_environments",
                return_value=({}, {}),
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.deploy_pages"
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.smoke_pages",
                return_value={"ok": True, "manifest_sha256": pointer["manifest_sha256"]},
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.browser_smoke_pages",
                return_value={"ok": True, "chart_canvas_count": 3},
            ):
                evidence = run_cutover(args, store, scheduler_probe=lambda *_: "PAUSED")

            self.assertTrue(collect_mock.call_args.kwargs["assume_lease"])
            self.assertEqual(evidence["prior_deployment_id"], "old")
            self.assertEqual(evidence["production_deployment_id"], "new")
            self.assertEqual(evidence["authority_pointer_generation"], 7)
            self.assertEqual(evidence["schema_version"], 2)
            self.assertEqual(
                evidence["full_history_migration"]["authority_release_id"],
                pointer["release_id"],
            )
            self.assertEqual(store.writes[0][0], PRODUCTION_CUTOVER_KEY)
            self.assertEqual(store.writes[0][2], 0)

    def test_indeterminate_deploy_rolls_back_prior_production(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args, pointer, report, manifest = fixture(root)
            store = CutoverStore(pointer, report)

            def materialize(_store, _pointer, target):
                (target / "site" / "current" / "static-api").mkdir(parents=True)
                (target / "site" / "current" / "static-api" / "_manifest.json").write_bytes(
                    manifest
                )
                (target / "db" / "current").mkdir(parents=True)
                (target / "db" / "current" / "chip_strategy.db").write_bytes(b"db")

            rollback = MagicMock()
            with patch.dict(
                os.environ,
                {"CLOUDFLARE_API_TOKEN": "token", "CLOUDFLARE_ACCOUNT_ID": "account"},
            ), patch(
                "scripts.ops.gcp_cutover.writer_lease", return_value=contextlib.nullcontext()
            ), patch(
                "scripts.ops.gcp_cutover.gcp_shadow_acceptance.collect", return_value=report
            ), patch(
                "scripts.ops.gcp_cutover.materialize_authority", side_effect=materialize
            ), patch(
                "scripts.ops.gcp_cutover.validate_ephemeral_root"
            ), patch(
                "scripts.ops.gcp_cutover._prove_full_history_migration",
                return_value=migration_proof(pointer),
            ), patch(
                "scripts.ops.gcp_cutover._successful_production_deployments",
                return_value=[{"id": "old", "environment": "production"}],
            ), patch(
                "scripts.ops.gcp_cutover._manifest_sha256", return_value="d" * 64
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.build_runtime_environments",
                return_value=({}, {}),
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.deploy_pages",
                side_effect=RuntimeError("indeterminate"),
            ), patch("scripts.ops.gcp_cutover._rollback", rollback):
                with self.assertRaisesRegex(RuntimeError, "indeterminate"):
                    run_cutover(args, store, scheduler_probe=lambda *_: "PAUSED")

            rollback.assert_called_once()
            self.assertEqual(store.writes, [])

    def test_indeterminate_evidence_response_is_confirmed_without_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args, pointer, report, manifest = fixture(root)
            store = CutoverStore(pointer, report)

            def materialize(_store, _pointer, target):
                (target / "site" / "current" / "static-api").mkdir(parents=True)
                (target / "site" / "current" / "static-api" / "_manifest.json").write_bytes(
                    manifest
                )
                (target / "db" / "current").mkdir(parents=True)
                (target / "db" / "current" / "chip_strategy.db").write_bytes(b"db")

            original_write = store.write_json

            def indeterminate_write(key, payload, *, if_generation_match=None):
                original_write(key, payload, if_generation_match=if_generation_match)
                raise OSError("response lost after commit")

            store.write_json = indeterminate_write
            rollback = MagicMock()
            with patch.dict(
                os.environ,
                {"CLOUDFLARE_API_TOKEN": "token", "CLOUDFLARE_ACCOUNT_ID": "account"},
            ), patch(
                "scripts.ops.gcp_cutover.writer_lease", return_value=contextlib.nullcontext()
            ), patch(
                "scripts.ops.gcp_cutover.gcp_shadow_acceptance.collect", return_value=report
            ), patch(
                "scripts.ops.gcp_cutover.materialize_authority", side_effect=materialize
            ), patch(
                "scripts.ops.gcp_cutover.validate_ephemeral_root"
            ), patch(
                "scripts.ops.gcp_cutover._prove_full_history_migration",
                return_value=migration_proof(pointer),
            ), patch(
                "scripts.ops.gcp_cutover._successful_production_deployments",
                side_effect=[
                    [{"id": "old", "environment": "production"}],
                    [{"id": "new", "environment": "production"}],
                ],
            ), patch(
                "scripts.ops.gcp_cutover._manifest_sha256", return_value="d" * 64
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.build_runtime_environments",
                return_value=({}, {}),
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.deploy_pages"
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.smoke_pages",
                return_value={"ok": True, "manifest_sha256": pointer["manifest_sha256"]},
            ), patch(
                "scripts.ops.gcp_cutover.oci_pipeline.browser_smoke_pages",
                return_value={"ok": True, "chart_canvas_count": 3},
            ), patch("scripts.ops.gcp_cutover._rollback", rollback):
                evidence = run_cutover(args, store, scheduler_probe=lambda *_: "PAUSED")

            self.assertEqual(evidence["production_deployment_id"], "new")
            rollback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
