import copy
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.ops.gcp_pipeline import (
    AuthorityError,
    GenerationConflict,
    POINTER_KEY,
    PRELOADED_PREFIX,
    PRODUCTION_CUTOVER_KEY,
    RECONCILIATION_STAGE,
    StoredObject,
    _bind_maintenance_expected_session,
    canonical_json,
    _existing_hosted_checkpoint_index,
    _refresh_mainforce_resource_usage,
    parse_checkpoint_generations,
    prune_release_objects,
    reconcile_hosted_authority,
    require_production_cutover,
    seed_preloaded_authority,
    stage_hosted_checkpoint,
    validate_ephemeral_root,
    validate_pointer,
    write_writer_attempt,
    writer_lease,
)


class FakeStore:
    def __init__(self):
        self.objects = {}
        self.next_generation = 1

    def write_json(self, key, payload, *, if_generation_match=None):
        current = self.objects.get(key)
        current_generation = current[1] if current else 0
        if if_generation_match is not None and current_generation != if_generation_match:
            raise GenerationConflict(key)
        generation = self.next_generation
        self.next_generation += 1
        self.objects[key] = (copy.deepcopy(payload), generation)
        return generation

    def read_json(self, key):
        if key not in self.objects:
            raise FileNotFoundError(key)
        payload, generation = self.objects[key]
        return copy.deepcopy(payload), generation

    def write_bytes(
        self,
        key,
        payload,
        *,
        if_generation_match=None,
        content_type=None,
    ):
        current = self.objects.get(key)
        current_generation = current[1] if current else 0
        if if_generation_match is not None and current_generation != if_generation_match:
            raise GenerationConflict(key)
        generation = self.next_generation
        self.next_generation += 1
        self.objects[key] = (bytes(payload), generation)
        return generation

    def read_bytes(self, key):
        if key not in self.objects:
            raise FileNotFoundError(key)
        payload, generation = self.objects[key]
        raw = canonical_json(payload) if isinstance(payload, dict) else bytes(payload)
        return raw, generation

    def upload_file(
        self,
        key,
        source,
        *,
        if_generation_match=None,
        content_type=None,
    ):
        return self.write_bytes(
            key,
            source.read_bytes(),
            if_generation_match=if_generation_match,
            content_type=content_type,
        )

    def download_file(self, key, destination):
        payload, _ = self.read_bytes(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        return len(payload)

    def delete(self, key, *, if_generation_match=None):
        current = self.objects.get(key)
        if current is None:
            return
        if if_generation_match is not None and current[1] != if_generation_match:
            raise GenerationConflict(key)
        del self.objects[key]

    def list_objects(self, prefix):
        return [(key, generation) for key, (_, generation) in self.objects.items() if key.startswith(prefix)]


class HostedCheckpointStagingTests(unittest.TestCase):
    @staticmethod
    def create_bundle(root: Path, *, run_id: str = "30706977380", run_attempt: str = "1") -> Path:
        bundle = root / "bundle"
        bundle.mkdir()
        authority = {
            "schema_version": 1,
            "kind": "hosted-production-authority-checkpoint",
            "created_at": "2026-08-01T12:00:00+00:00",
            "git_sha": "a" * 40,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "database_cache_key": "static-market-db-30686536267-1",
            "site_cache_key": "static-pages-dist-30684548255-1",
            "database_latest_8358_kline": "2026-07-31",
        }
        payloads = {
            "authority.json": json.dumps(authority, sort_keys=True).encode(),
            "chip_strategy.db.zst": b"database-zstd",
            "site.tar.zst": b"site-zstd",
        }
        for name, payload in payloads.items():
            (bundle / name).write_bytes(payload)
        (bundle / "SHA256SUMS").write_text(
            "".join(
                f"{hashlib.sha256(payload).hexdigest()}  {name}\n"
                for name, payload in payloads.items()
            ),
            encoding="utf-8",
        )
        return bundle

    @staticmethod
    def restore(_bundle, database: Path, site: Path):
        database.write_bytes(b"restored-database")
        (site / "static-api").mkdir(parents=True)
        (site / "static-api" / "_manifest.json").write_bytes(b"{}")
        return {"status": "restored", "database": {"stock_count": 1900}}

    def test_stages_exact_generation_zero_checkpoint_and_reports_reconcile_args(self):
        with tempfile.TemporaryDirectory() as temporary:
            bundle = self.create_bundle(Path(temporary))
            store = FakeStore()
            with patch(
                "scripts.ops.gcp_pipeline.restore_bundle", side_effect=self.restore
            ):
                report = stage_hosted_checkpoint(SimpleNamespace(bundle=bundle), store)

        self.assertEqual(report["status"], "success")
        self.assertEqual(
            report["prefix"], "bootstrap/hosted-checkpoints/30706977380-1"
        )
        self.assertEqual(len(report["objects"]), 4)
        self.assertEqual(len(report["reconcile_args"]), 4)
        self.assertEqual(
            dict(store.list_objects(report["prefix"] + "/")),
            {row["key"]: row["generation"] for row in report["objects"]},
        )

    def test_refuses_to_modify_an_existing_checkpoint_prefix(self):
        with tempfile.TemporaryDirectory() as temporary:
            bundle = self.create_bundle(Path(temporary))
            store = FakeStore()
            prefix = "bootstrap/hosted-checkpoints/30706977380-1"
            store.write_bytes(f"{prefix}/existing", b"keep", if_generation_match=0)
            with patch(
                "scripts.ops.gcp_pipeline.restore_bundle", side_effect=self.restore
            ), self.assertRaisesRegex(AuthorityError, "already exists"):
                stage_hosted_checkpoint(SimpleNamespace(bundle=bundle), store)

        self.assertEqual(len(store.list_objects(prefix + "/")), 1)

    def test_recovers_an_indeterminate_upload_only_after_exact_readback(self):
        class IndeterminateUploadStore(FakeStore):
            def __init__(self):
                super().__init__()
                self.injected = False

            def upload_file(self, *args, **kwargs):
                generation = super().upload_file(*args, **kwargs)
                if not self.injected:
                    self.injected = True
                    raise OSError("injected timeout after commit")
                return generation

        with tempfile.TemporaryDirectory() as temporary:
            bundle = self.create_bundle(Path(temporary))
            store = IndeterminateUploadStore()
            with patch(
                "scripts.ops.gcp_pipeline.restore_bundle", side_effect=self.restore
            ):
                report = stage_hosted_checkpoint(SimpleNamespace(bundle=bundle), store)

        self.assertEqual(report["status"], "success")
        self.assertEqual(len(report["objects"]), 4)
        self.assertEqual(
            dict(store.list_objects(report["prefix"] + "/")),
            {row["key"]: row["generation"] for row in report["objects"]},
        )

    def test_partial_upload_failure_removes_only_this_attempt_objects(self):
        class FailingUploadStore(FakeStore):
            def __init__(self):
                super().__init__()
                self.uploads = 0

            def upload_file(self, *args, **kwargs):
                self.uploads += 1
                if self.uploads == 3:
                    raise OSError("injected upload failure")
                return super().upload_file(*args, **kwargs)

        with tempfile.TemporaryDirectory() as temporary:
            bundle = self.create_bundle(Path(temporary))
            store = FailingUploadStore()
            with patch(
                "scripts.ops.gcp_pipeline.restore_bundle", side_effect=self.restore
            ), self.assertRaisesRegex(OSError, "injected upload failure"):
                stage_hosted_checkpoint(SimpleNamespace(bundle=bundle), store)

        self.assertEqual(
            store.list_objects("bootstrap/hosted-checkpoints/30706977380-1/"), []
        )


def valid_pointer():
    digest = "a" * 64
    return {
        "schema_version": 1,
        "updated_at": "2026-07-28T12:00:00Z",
        "release_id": "20260728T120000Z-bootstrap-deadbeef",
        "source_release_id": "20260728T120000Z-bootstrap-deadbeef",
        "stage": "bootstrap",
        "publish_target": "shadow",
        "expected_session": "2026-07-28",
        "site_deployment_kind": "full",
        "manifest_sha256": digest,
        "pipeline_status": "bootstrap",
        "artifacts": {
            "database": StoredObject(
                "authority/releases/20260728T120000Z-bootstrap-deadbeef/chip_strategy.db.zst",
                digest,
                123,
            ).as_dict(),
            "site": StoredObject(
                "authority/releases/20260728T120000Z-bootstrap-deadbeef/site.tar.zst",
                digest,
                456,
            ).as_dict(),
            "state": None,
        },
    }


class PointerContractTests(unittest.TestCase):
    def test_valid_pointer_is_accepted(self):
        self.assertEqual(validate_pointer(valid_pointer())["stage"], "bootstrap")

    def test_reconciliation_pointer_stage_is_accepted(self):
        pointer = valid_pointer()
        pointer["release_id"] = "20260801T120000Z-hosted-reconcile-deadbeef"
        pointer["stage"] = RECONCILIATION_STAGE
        self.assertEqual(validate_pointer(pointer)["stage"], RECONCILIATION_STAGE)

    def test_unknown_fields_fail_closed(self):
        pointer = valid_pointer()
        pointer["unsafe"] = True
        with self.assertRaisesRegex(AuthorityError, "unknown"):
            validate_pointer(pointer)

    def test_non_release_artifact_key_is_rejected(self):
        pointer = valid_pointer()
        pointer["artifacts"]["database"]["key"] = "authority/current.json"
        with self.assertRaisesRegex(AuthorityError, "database artifact"):
            validate_pointer(pointer)

    def test_pruning_retains_current_previous_and_shared_site_release(self):
        store = FakeStore()
        release_ids = [f"202607{i:02d}T120000Z-full-{i:08x}" for i in range(10, 20)]
        for release_id in release_ids:
            store.write_json(f"authority/releases/{release_id}/authority.json", {"release": release_id}, if_generation_match=0)
        previous = valid_pointer()
        previous["release_id"] = release_ids[-2]
        previous["artifacts"]["database"]["key"] = (
            f"authority/releases/{release_ids[-2]}/chip_strategy.db.zst"
        )
        previous["artifacts"]["site"]["key"] = f"authority/releases/{release_ids[1]}/site.tar.zst"
        current = copy.deepcopy(previous)
        current["release_id"] = release_ids[-1]
        current["artifacts"]["database"]["key"] = (
            f"authority/releases/{release_ids[-1]}/chip_strategy.db.zst"
        )
        result = prune_release_objects(store, current, previous, keep_releases=2)
        self.assertIn(release_ids[1], result["retained_releases"])
        self.assertIn(f"authority/releases/{release_ids[1]}/authority.json", store.objects)
        self.assertNotIn(f"authority/releases/{release_ids[0]}/authority.json", store.objects)

    def test_preloaded_seed_rejects_any_non_closed_object_set(self):
        store = FakeStore()
        store.write_json(f"{PRELOADED_PREFIX}/authority.json", {}, if_generation_match=0)
        with self.assertRaisesRegex(AuthorityError, "exact portable four-file"):
            seed_preloaded_authority(object(), store)

    def test_hosted_checkpoint_requires_all_exact_generation_bindings(self):
        values = [
            "SHA256SUMS=11",
            "authority.json=12",
            "chip_strategy.db.zst=13",
            "site.tar.zst=14",
        ]
        self.assertEqual(
            parse_checkpoint_generations(values)["chip_strategy.db.zst"],
            13,
        )
        with self.assertRaises(AuthorityError):
            parse_checkpoint_generations(values[:-1])
        with self.assertRaises(AuthorityError):
            parse_checkpoint_generations(values + ["site.tar.zst=15"])


class LeaseTests(unittest.TestCase):
    def test_lease_is_created_and_generation_deleted(self):
        store = FakeStore()
        with writer_lease(store, owner="one", ttl_seconds=3600):
            self.assertIn("authority/writer-lease.json", store.objects)
        self.assertNotIn("authority/writer-lease.json", store.objects)

    def test_explicit_mainforce_expiry_can_be_shorter_than_one_hour(self):
        store = FakeStore()
        expiry = datetime.now(timezone.utc) + timedelta(minutes=20)
        with writer_lease(
            store,
            owner="mainforce",
            ttl_seconds=10800,
            expires_at=expiry,
        ):
            payload, _ = store.read_json("authority/writer-lease.json")
            self.assertEqual(
                payload["expires_at"],
                expiry.isoformat(timespec="seconds").replace("+00:00", "Z"),
            )

    def test_live_lease_refuses_second_writer(self):
        store = FakeStore()
        live = {
            "schema_version": 1,
            "owner": "first",
            "acquired_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        store.write_json("authority/writer-lease.json", live, if_generation_match=0)
        with self.assertRaisesRegex(AuthorityError, "another writer"):
            with writer_lease(store, owner="second", ttl_seconds=3600):
                pass

    def test_stale_lease_is_generation_replaced(self):
        store = FakeStore()
        stale = {
            "schema_version": 1,
            "owner": "dead",
            "acquired_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
            "expires_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        }
        store.write_json("authority/writer-lease.json", stale, if_generation_match=0)
        with writer_lease(store, owner="new", ttl_seconds=3600):
            payload, _ = store.read_json("authority/writer-lease.json")
            self.assertEqual(payload["owner"], "new")


class WriterAttemptTests(unittest.TestCase):
    def test_maintenance_attempt_pins_the_restored_authority_session(self):
        previous = {"expected_session": "2026-08-17"}
        for stage in ("kline-backfill", "mainforce-backfill"):
            with self.subTest(stage=stage):
                record = {"stage": stage, "status": "success"}
                _bind_maintenance_expected_session(record, previous)
                self.assertEqual(record["expected_session"], "2026-08-17")

        with self.assertRaisesRegex(AuthorityError, "differs from the restored"):
            _bind_maintenance_expected_session(
                {
                    "stage": "kline-backfill",
                    "expected_session": "2026-08-18",
                },
                previous,
            )
        with self.assertRaisesRegex(AuthorityError, "valid restored authority"):
            _bind_maintenance_expected_session(
                {"stage": "mainforce-backfill"}, {"expected_session": "2026-02-30"}
            )

    def test_nonmaintenance_attempt_does_not_invent_a_target(self):
        record = {"stage": "mainforce", "status": "success"}
        _bind_maintenance_expected_session(
            record, {"expected_session": "2026-08-17"}
        )
        self.assertNotIn("expected_session", record)

    def test_mainforce_resource_is_resampled_at_writer_journal_boundary(self):
        record = {"stage": "mainforce", "status": "success"}
        evidence = {"available": True, "memory_peak_bytes": 123}
        with patch(
            "scripts.ops.gcp_pipeline.oci_pipeline.capture_resource_usage",
            return_value=evidence,
        ) as capture:
            _refresh_mainforce_resource_usage(record)

        capture.assert_called_once_with(terminal_success=True)
        self.assertEqual(record["resource_usage"], evidence)

        failed = {"stage": "mainforce", "status": "failed"}
        with patch(
            "scripts.ops.gcp_pipeline.oci_pipeline.capture_resource_usage",
            side_effect=RuntimeError("missing supervisor"),
        ):
            _refresh_mainforce_resource_usage(failed)
        self.assertFalse(failed["resource_usage"]["available"])
        self.assertEqual(failed["resource_usage"]["scope"], "unavailable")

    def test_failed_candidate_is_written_once_to_immutable_journal(self):
        store = FakeStore()
        record = {
            "run_id": "20260730T010203-full-42",
            "stage": "full",
            "status": "failed",
            "started_at": "2026-07-29T17:02:03Z",
            "finished_at": "2026-07-29T17:03:03Z",
            "publish_target": "shadow",
            "database_promoted": False,
            "site_promoted": False,
        }

        image = "us-west1-docker.pkg.dev/test/twn-stock/pipeline@sha256:" + "a" * 64
        with patch.dict(os.environ, {"TWN_STOCK_PIPELINE_IMAGE": image}):
            key = write_writer_attempt(store, record)

        self.assertEqual(key, "evidence/writer-attempts/20260730T010203-full-42.json")
        self.assertEqual(store.objects[key][0]["record"], record)
        self.assertEqual(store.objects[key][0]["pipeline_image"], image)
        self.assertEqual(store.objects[key][0]["schedule_policy_version"], 2)
        with (
            patch.dict(os.environ, {"TWN_STOCK_PIPELINE_IMAGE": image}),
            self.assertRaises(GenerationConflict),
        ):
            write_writer_attempt(store, record)

    def test_nonterminal_or_unsafe_attempt_is_rejected(self):
        store = FakeStore()
        with self.assertRaises(AuthorityError):
            write_writer_attempt(store, {"run_id": "../bad", "stage": "full", "status": "running"})

    def test_writer_attempt_requires_immutable_image_digest(self):
        store = FakeStore()
        record = {
            "run_id": "20260812T010203-full-42",
            "stage": "full",
            "status": "failed",
        }
        for image in ("", "example/pipeline:latest", "example@sha256:bad"):
            with self.subTest(image=image), patch.dict(
                os.environ, {"TWN_STOCK_PIPELINE_IMAGE": image}, clear=False
            ), self.assertRaisesRegex(AuthorityError, "immutable pipeline image"):
                write_writer_attempt(store, record)


class HostedReconciliationJobTests(unittest.TestCase):
    def test_exact_existing_checkpoint_can_refresh_reconciliation_evidence(self):
        prefix = "bootstrap/hosted-checkpoints/30706977380-1"
        objects = [
            {
                "key": f"{prefix}/SHA256SUMS",
                "generation": 11,
                "sha256": "a" * 64,
                "size": 247,
            }
        ]
        checkpoint = {"source_database_sha256": "b" * 64, "objects": objects}
        previous = [
            {
                "prefix": prefix,
                "source_database_sha256": "b" * 64,
                "objects": copy.deepcopy(objects),
                "reconciliation_evidence": {
                    "key": "evidence/reconciliation/old/old.json",
                    "generation": 1,
                    "sha256": "c" * 64,
                },
            }
        ]

        self.assertEqual(
            _existing_hosted_checkpoint_index(
                previous,
                checkpoint_prefix=prefix,
                checkpoint=checkpoint,
            ),
            0,
        )

    def test_existing_checkpoint_refresh_rejects_source_drift(self):
        prefix = "bootstrap/hosted-checkpoints/30706977380-1"
        checkpoint = {"source_database_sha256": "b" * 64, "objects": []}
        previous = [
            {
                "prefix": prefix,
                "source_database_sha256": "d" * 64,
                "objects": [],
                "reconciliation_evidence": {},
            }
        ]

        with self.assertRaisesRegex(AuthorityError, "binding changed"):
            _existing_hosted_checkpoint_index(
                previous,
                checkpoint_prefix=prefix,
                checkpoint=checkpoint,
            )

    def test_commits_reconciled_pointer_and_immutable_evidence(self):
        store = FakeStore()
        previous = valid_pointer()
        pointer_generation = store.write_json(
            POINTER_KEY,
            previous,
            if_generation_match=0,
        )
        prefix = "bootstrap/hosted-checkpoints/30706977380-1"
        generations = {
            "SHA256SUMS": 11,
            "authority.json": 12,
            "chip_strategy.db.zst": 13,
            "site.tar.zst": 14,
        }
        for name, generation in generations.items():
            store.objects[f"{prefix}/{name}"] = (b"checkpoint", generation)
        checkpoint = {
            "source_database_sha256": "b" * 64,
            "objects": [
                {
                    "key": f"{prefix}/{name}",
                    "generation": generation,
                    "sha256": f"{generation:064x}",
                    "size": generation,
                }
                for name, generation in generations.items()
            ],
            "checkpoint_authority": {
                "database_latest_8358_kline": "2026-07-28"
            }
        }
        reconciliation = {
            "status": "success",
            "historical_missing_before": 3,
            "historical_rows_inserted": 3,
            "historical_missing_after": 0,
        }
        migration_audit = {"status": "success", "errors": []}
        new_pointer = copy.deepcopy(previous)
        new_pointer["release_id"] = "20260801T120000Z-hosted-reconcile-deadbeef"
        new_pointer["source_release_id"] = previous["release_id"]
        new_pointer["stage"] = RECONCILIATION_STAGE
        args = SimpleNamespace(
            checkpoint_prefix=prefix,
            checkpoint_generation=[
                f"{name}={generation}" for name, generation in generations.items()
            ],
            lease_ttl_seconds=3600,
            root=Path(tempfile.gettempdir()) / "gcp-reconcile-unit-test",
        )

        def materialize(_store, _pointer, root):
            (root / "db" / "current").mkdir(parents=True)
            (root / "db" / "current" / "chip_strategy.db").write_bytes(b"db")
            (root / "site" / "current").mkdir(parents=True)

        def package(_store, _root, _previous, record, *, release_id):
            self.assertEqual(release_id, new_pointer["release_id"])
            pointer = copy.deepcopy(new_pointer)
            pointer["history_sources"] = record["history_sources"]
            return pointer

        with (
            patch("scripts.ops.gcp_pipeline.materialize_authority", side_effect=materialize),
            patch(
                "scripts.ops.gcp_pipeline._download_hosted_checkpoint",
                return_value=(checkpoint, Path("source.db"), Path("source-site")),
            ),
            patch(
                "scripts.ops.gcp_pipeline.reconcile_history.reconcile",
                return_value=reconciliation,
            ),
            patch(
                "scripts.ops.gcp_pipeline.audit_full_history_migration.audit",
                return_value=migration_audit,
            ),
            patch("scripts.ops.gcp_pipeline.oci_pipeline.validate_database"),
            patch("scripts.ops.gcp_pipeline.validate_ephemeral_root", return_value={}),
            patch("scripts.ops.gcp_pipeline._release_id", return_value=new_pointer["release_id"]),
            patch("scripts.ops.gcp_pipeline.package_release", side_effect=package),
            patch("scripts.ops.gcp_pipeline.prune_release_objects", return_value={}),
        ):
            result = reconcile_hosted_authority(args, store)

        committed, committed_generation = store.read_json(POINTER_KEY)
        self.assertEqual(result, 0)
        self.assertEqual(committed["stage"], RECONCILIATION_STAGE)
        self.assertEqual(
            committed["history_sources"]["hosted_checkpoints"][0]["prefix"],
            prefix,
        )
        self.assertGreater(committed_generation, pointer_generation)
        evidence_keys = [
            key for key in store.objects if key.startswith("evidence/reconciliation/")
        ]
        self.assertEqual(len(evidence_keys), 1)


class ProductionCutoverGateTests(unittest.TestCase):
    def args(self, publish="production"):
        return SimpleNamespace(
            publish=publish,
            cloudflare_project="production-project",
            production_url="https://production.pages.dev",
        )

    def evidence(self):
        return {
            "schema_version": 2,
            "status": "success",
            "platform": "gcp-cloud-run",
            "committed_at": "2026-08-07T03:00:00Z",
            "authority_release_id": "20260807T020000Z-etf-1234abcd",
            "manifest_sha256": "a" * 64,
            "accepted_suffix": [
                "2026-07-31",
                "2026-08-03",
                "2026-08-04",
                "2026-08-05",
                "2026-08-06",
            ],
            "cloudflare_project": "production-project",
            "production_url": "https://production.pages.dev",
            "production_deployment_id": "deployment-id",
        }

    def commit_evidence(self, store, evidence=None):
        payload = evidence or self.evidence()
        objects = []
        for index, name in enumerate(
            ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
        ):
            key = f"{PRELOADED_PREFIX}/{name}"
            generation = index + 21
            store.objects[key] = (b"archive", generation)
            objects.append(
                {
                    "key": key,
                    "generation": generation,
                    "sha256": f"{index + 1:064x}",
                    "size": index + 1,
                }
            )
        source_database_sha256 = "f" * 64
        hosted_prefix = "bootstrap/hosted-checkpoints/30706977380-1"
        hosted_objects = []
        for index, name in enumerate(
            ("SHA256SUMS", "authority.json", "chip_strategy.db.zst", "site.tar.zst")
        ):
            key = f"{hosted_prefix}/{name}"
            generation = index + 31
            store.objects[key] = (b"hosted", generation)
            hosted_objects.append(
                {
                    "key": key,
                    "generation": generation,
                    "sha256": f"{index + 11:064x}",
                    "size": index + 11,
                }
            )
        hosted_database_sha256 = "d" * 64
        reconciliation_raw = canonical_json(
            {
                "schema_version": 1,
                "status": "success",
                "checkpoint": {
                    "prefix": hosted_prefix,
                    "source_database_sha256": hosted_database_sha256,
                },
                "reconciliation": {
                    "historical_missing_before": 3,
                    "historical_rows_inserted": 3,
                    "historical_missing_after": 0,
                },
            }
        )
        reconciliation_key = (
            "evidence/reconciliation/20260801T120000Z-hosted-reconcile-deadbeef/"
            + "9" * 64
            + ".json"
        )
        reconciliation_generation = store.write_bytes(
            reconciliation_key,
            reconciliation_raw,
            if_generation_match=0,
        )
        reconciliation_binding = {
            "key": reconciliation_key,
            "generation": reconciliation_generation,
            "sha256": hashlib.sha256(reconciliation_raw).hexdigest(),
        }
        migration_raw = canonical_json(
            {
                "schema_version": 2,
                "status": "success",
                "authority": {"release_id": payload["authority_release_id"]},
                "source_archive": {
                    "status": "verified",
                    "source_database_sha256": source_database_sha256,
                    "objects": objects,
                },
                "hosted_checkpoint_audits": [
                    {
                        "prefix": hosted_prefix,
                        "source_database_sha256": hosted_database_sha256,
                        "objects": hosted_objects,
                        "reconciliation_evidence": reconciliation_binding,
                        "report": {
                            "status": "success",
                            "database": {"errors": []},
                            "site": {"missing_source_stock_data_urls": []},
                        },
                    }
                ],
            }
        )
        key = (
            "evidence/migration/full-history-v2/"
            f"{payload['authority_release_id']}/proof.json"
        )
        generation = store.write_bytes(key, migration_raw, if_generation_match=0)
        payload["full_history_migration"] = {
            "status": "success",
            "authority_release_id": payload["authority_release_id"],
            "key": key,
            "generation": generation,
            "sha256": hashlib.sha256(migration_raw).hexdigest(),
            "source_database_sha256": source_database_sha256,
            "hosted_checkpoints": [
                {
                    "prefix": hosted_prefix,
                    "source_database_sha256": hosted_database_sha256,
                    "reconciliation_evidence": reconciliation_binding,
                }
            ],
        }
        store.write_json(PRODUCTION_CUTOVER_KEY, payload, if_generation_match=0)
        return payload

    def test_shadow_writer_does_not_require_cutover_marker(self):
        self.assertEqual(require_production_cutover(self.args("shadow"), FakeStore()), {})

    def test_production_writer_rejects_missing_marker(self):
        with self.assertRaisesRegex(AuthorityError, "committed cutover"):
            require_production_cutover(self.args(), FakeStore())

    def test_production_writer_accepts_matching_committed_marker(self):
        store = FakeStore()
        self.commit_evidence(store)
        result = require_production_cutover(self.args(), store)
        self.assertEqual(result["production_deployment_id"], "deployment-id")

    def test_production_writer_rejects_marker_for_another_site(self):
        store = FakeStore()
        evidence = self.evidence()
        evidence["cloudflare_project"] = "wrong-project"
        self.commit_evidence(store, evidence)
        with self.assertRaisesRegex(AuthorityError, "another site"):
            require_production_cutover(self.args(), store)

    def test_production_writer_rejects_changed_full_history_evidence(self):
        store = FakeStore()
        evidence = self.commit_evidence(store)
        migration = evidence["full_history_migration"]
        store.objects[migration["key"]] = (b"changed\n", migration["generation"])
        with self.assertRaisesRegex(AuthorityError, "full-history evidence"):
            require_production_cutover(self.args(), store)

    def test_production_writer_rejects_changed_source_history_archive(self):
        store = FakeStore()
        self.commit_evidence(store)
        key = f"{PRELOADED_PREFIX}/chip_strategy.db.zst"
        payload, generation = store.objects[key]
        store.objects[key] = (payload, generation + 1)
        with self.assertRaisesRegex(AuthorityError, "source-history authority"):
            require_production_cutover(self.args(), store)

    def test_production_writer_rejects_changed_hosted_history_archive(self):
        store = FakeStore()
        evidence = self.commit_evidence(store)
        hosted = evidence["full_history_migration"]["hosted_checkpoints"][0]
        key = f"{hosted['prefix']}/chip_strategy.db.zst"
        payload, generation = store.objects[key]
        store.objects[key] = (payload, generation + 1)
        with self.assertRaisesRegex(AuthorityError, "hosted source-history authority"):
            require_production_cutover(self.args(), store)

    def test_production_writer_rejects_changed_hosted_reconciliation_evidence(self):
        store = FakeStore()
        evidence = self.commit_evidence(store)
        hosted = evidence["full_history_migration"]["hosted_checkpoints"][0]
        key = hosted["reconciliation_evidence"]["key"]
        _, generation = store.objects[key]
        store.objects[key] = (b"changed\n", generation)
        with self.assertRaisesRegex(AuthorityError, "hosted source-history authority"):
            require_production_cutover(self.args(), store)


class EphemeralRootTests(unittest.TestCase):
    def test_requires_exact_real_configured_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {"TWN_STOCK_GCP_WORK_ROOT": str(root)}):
                result = validate_ephemeral_root(root)
            self.assertEqual(result["mode"], "cloud-run-ephemeral-ext4")

    def test_rejects_different_directory(self):
        with tempfile.TemporaryDirectory() as expected, tempfile.TemporaryDirectory() as actual:
            with patch.dict(os.environ, {"TWN_STOCK_GCP_WORK_ROOT": expected}):
                with self.assertRaisesRegex(AuthorityError, "configured"):
                    validate_ephemeral_root(Path(actual))


if __name__ == "__main__":
    unittest.main()
