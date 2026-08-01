import copy
import hashlib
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
    canonical_json,
    parse_checkpoint_generations,
    prune_release_objects,
    reconcile_hosted_authority,
    require_production_cutover,
    seed_preloaded_authority,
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

    def delete(self, key, *, if_generation_match=None):
        current = self.objects.get(key)
        if current is None:
            return
        if if_generation_match is not None and current[1] != if_generation_match:
            raise GenerationConflict(key)
        del self.objects[key]

    def list_objects(self, prefix):
        return [(key, generation) for key, (_, generation) in self.objects.items() if key.startswith(prefix)]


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

        key = write_writer_attempt(store, record)

        self.assertEqual(key, "evidence/writer-attempts/20260730T010203-full-42.json")
        self.assertEqual(store.objects[key][0]["record"], record)
        with self.assertRaises(GenerationConflict):
            write_writer_attempt(store, record)

    def test_nonterminal_or_unsafe_attempt_is_rejected(self):
        store = FakeStore()
        with self.assertRaises(AuthorityError):
            write_writer_attempt(store, {"run_id": "../bad", "stage": "full", "status": "running"})


class HostedReconciliationJobTests(unittest.TestCase):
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
