"""Tier 1 E2E Feature Tests: F7 (Production Integration & 5-Way Lockstep) and F8 (Handover Docs & Verification).

10 opaque-box functional tests (F7=5, F8=5) covering live production regression guards,
5-way Python/OCI/JS lockstep parity, workflow read-only invariants, handover doc sync,
frontend & scheduler test suites, and pure-numpy/stdlib AST dependency checks.
"""
from __future__ import annotations

import inspect
import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import (
    BASELINE_STRATEGY_FAMILIES,
    CANONICAL_STATIC_API_URLS,
    REPO_ROOT,
    assert_sqlite_unchanged,
    extract_js_object_keys,
    find_forbidden_imports,
    import_contract_module,
    load_strict_json,
    require_contract_attr,
    require_repo_file,
    run_node_eval,
    run_python_cli,
    run_shell_cmd,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import (
    build_synthetic_large_strategy_lab_payload,
    create_market_fixture_db,
)


EXPECTED_SCHEDULED_WORKFLOWS = frozenset(
    {
        "backfill-kline-history.yml",
        "backfill-mainforce.yml",
        "daily-refresh-watchdog.yml",
        "deploy-cloudflare-pages.yml",
        "mirror-oci-caches.yml",
        "refresh-etf-holdings.yml",
        "refresh-mainforce-latest.yml",
        "refresh-market-close.yml",
    }
)


class TestF7ProductionLockstepAndGuards(unittest.TestCase):
    """F7: 5-way lockstep sync, immutable variants, read-only research export, static budget & workflow guards."""

    def test_f7_01_five_way_lockstep_family_ids_and_model_version(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        oci_mod = import_contract_module(self, "scripts.ops.oci_pipeline")
        shadow_mod = import_contract_module(self, "scripts.ops.oci_shadow_acceptance")

        model_version = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        strategies = require_contract_attr(self, sl_mod, "STRATEGIES")
        expected_export_fams = require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES")
        expected_oci_fams = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_FAMILY_IDS")
        expected_oci_ver = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_MODEL_VERSION")
        expected_shadow_fams = require_contract_attr(self, shadow_mod, "EXPECTED_STRATEGY_FAMILY_IDS")

        sl_families = tuple(sorted({s.family for s in strategies}))
        export_families = tuple(sorted(expected_export_fams))
        oci_families = tuple(sorted(expected_oci_fams))
        shadow_families = tuple(sorted(expected_shadow_fams))

        # 1) Model version & 4 Python/OCI layers must match exactly
        self.assertEqual(
            model_version,
            expected_oci_ver,
            f"MODEL_VERSION ({model_version}) != EXPECTED_STRATEGY_MODEL_VERSION ({expected_oci_ver})",
        )
        self.assertEqual(sl_families, export_families, "strategy_lab families != export_static_api EXPECTED_STRATEGY_FAMILIES")
        self.assertEqual(export_families, oci_families, "export_static_api families != oci_pipeline EXPECTED_STRATEGY_FAMILY_IDS")
        self.assertEqual(oci_families, shadow_families, "oci_pipeline families != oci_shadow_acceptance EXPECTED_STRATEGY_FAMILY_IDS")

        # Must preserve at least all 9 baseline families (resilient if M3 adds a family in lockstep)
        self.assertTrue(
            set(BASELINE_STRATEGY_FAMILIES).issubset(set(sl_families)),
            f"Baseline families missing from lockstep set: {set(BASELINE_STRATEGY_FAMILIES) - set(sl_families)}",
        )

        # 2) Layer 5a: Frontend strategyEvidenceModel.js public API (strategyFamilyLabel + buildStrategyEvidence)
        #    AND non-exported FAMILY_NAMES / HYPOTHESES exact key parity
        js_model_path = require_repo_file(self, "frontend/src/models/strategyEvidenceModel.js")
        js_src = js_model_path.read_text(encoding="utf-8")
        family_name_keys = tuple(sorted(extract_js_object_keys(js_src, r"const\s+FAMILY_NAMES\s*=\s*\{")))
        hypothesis_keys = tuple(sorted(extract_js_object_keys(js_src, r"const\s+HYPOTHESES\s*=\s*\{")))
        self.assertEqual(
            family_name_keys,
            sl_families,
            "frontend strategyEvidenceModel.js FAMILY_NAMES keys drifted from backend lockstep",
        )
        self.assertEqual(
            hypothesis_keys,
            sl_families,
            "frontend strategyEvidenceModel.js HYPOTHESES keys drifted from backend lockstep",
        )

        # Public ESM execution via Node 22 confirming runtime labels & hypotheses
        fams_json = json.dumps(list(sl_families))
        node_code = f"""
import {{ strategyFamilyLabel, buildStrategyEvidence }} from './frontend/src/models/strategyEvidenceModel.js';
const families = {fams_json};
const payload = {{
  status: 'ready',
  as_of: '2026-06-30',
  families: families.map((f) => ({{
    family: f,
    direction: f === 'distribution_warning' ? 'avoid' : 'long',
    status: 'ready',
    metrics: {{ sample_count: 50, avg_return_pct: 1.0, profit_factor: 1.25, win_rate_pct: 55.0 }},
  }})),
  evidence_policy: {{
    family_gates: Object.fromEntries(families.map((f) => [f, {{ actionable: true, reason_codes: [] }}])),
  }},
}};
const built = buildStrategyEvidence(payload, {{ evidenceOnly: false }});
const allRows = [...(built.long || []), ...(built.avoid || [])];
const out = {{
  labels: Object.fromEntries(families.map((f) => [f, strategyFamilyLabel(f)])),
  built: allRows.map((row) => ({{ family: row.family, label: row.label, hypothesis: row.hypothesis }})),
  excludedUnknownDirectionCount: built.excludedUnknownDirectionCount,
}};
console.log(JSON.stringify(out));
"""
        proc = run_node_eval(node_code)
        self.assertEqual(proc.returncode, 0, f"Node ESM probe failed:\n{proc.stderr}")
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["excludedUnknownDirectionCount"], 0)
        for fid in sl_families:
            lbl = parsed["labels"].get(fid)
            self.assertTrue(lbl and lbl != fid, f"strategyFamilyLabel('{fid}') fell back to raw ID: {lbl!r}")
        built_map = {r["family"]: r for r in parsed["built"]}
        self.assertEqual(tuple(sorted(built_map.keys())), sl_families)
        for fid, row in built_map.items():
            self.assertTrue(row.get("label") and row["label"] != fid, f"buildStrategyEvidence missing label for {fid}")
            self.assertTrue(str(row.get("hypothesis") or "").strip(), f"buildStrategyEvidence missing hypothesis for {fid}")

        # 3) Layer 5b: ChartAnalysis.vue independent inline strategyFamilyLabel map lockstep
        chart_vue_path = require_repo_file(self, "frontend/src/views/ChartAnalysis.vue")
        chart_src = chart_vue_path.read_text(encoding="utf-8")
        chart_keys = tuple(
            sorted(
                extract_js_object_keys(
                    chart_src,
                    r"function\s+strategyFamilyLabel\s*\([^)]*\)\s*\{\s*return\s*\(\s*\{",
                )
            )
        )
        self.assertEqual(
            chart_keys,
            sl_families,
            "ChartAnalysis.vue inline strategyFamilyLabel map drifted from 5-way lockstep",
        )

    def test_f7_02_base_and_extension_variants_remain_immutable(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        se_mod = import_contract_module(self, "backend.services.screening_engine")

        strategies = require_contract_attr(self, sl_mod, "STRATEGIES")
        high_risk_fn = require_contract_attr(self, se_mod, "screening_high_risk")

        by_id = {s.id: s for s in strategies}
        by_family_base = {s.family: s for s in strategies if not s.optimized}
        for fam in BASELINE_STRATEGY_FAMILIES:
            self.assertIn(fam, by_family_base, f"Baseline family '{fam}' missing immutable unoptimized base variant")
            self.assertIs(by_family_base[fam].optimized, False)

        # Pinned extension variants from test_strategy_research_extensions.py contract
        expected_pinned = {
            "trend_filtered_reversion_base": ("trend_filtered_reversion", False, 10, 8.0, 0.0, 10, "time_or_emergency_stop"),
            "trend_filtered_reversion_deep": ("trend_filtered_reversion", True, 10, 8.0, 0.0, 10, "time_or_emergency_stop"),
            "annual_high_proximity_base": ("annual_high_proximity", False, 20, 12.0, 0.0, 20, "time_or_emergency_stop"),
            "annual_high_proximity_tight": ("annual_high_proximity", True, 20, 12.0, 0.0, 20, "time_or_emergency_stop"),
        }
        for vid, expected_tuple in expected_pinned.items():
            self.assertIn(vid, by_id, f"Pinned Strategy Lab variant '{vid}' was removed")
            s = by_id[vid]
            actual_tuple = (
                s.family,
                s.optimized,
                s.primary_horizon,
                float(s.stop_pct),
                float(s.target_pct),
                s.cooldown_days,
                s.exit_policy,
            )
            self.assertEqual(actual_tuple, expected_tuple, f"Pinned contract mutated on '{vid}'")

        # screening_high_risk must preserve fixed required=3 contract
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            eng = create_engine(f"sqlite:///{fx.db_path}", connect_args={"check_same_thread": False})
            db = sessionmaker(bind=eng)()
            try:
                hr_rows = high_risk_fn(db, date.fromisoformat(fx.as_of))
            finally:
                db.close()
                eng.dispose()
            self.assertGreater(len(hr_rows), 0, "Expected high_risk signal on synthetic fixture")
            for row in hr_rows:
                self.assertEqual(row["required"], 3, "high_risk required threshold must remain fixed at 3")
                self.assertGreaterEqual(row["score"], 3)

    def test_f7_03_export_strategy_research_cli_readonly_on_synthetic_db(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        model_version = require_contract_attr(self, sl_mod, "MODEL_VERSION")
        require_repo_file(self, "scripts/export_strategy_research.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, leave_active_wal=False)
            before = snapshot_sqlite_hashes(fx.db_path)
            self.assertIsNone(before["wal"])
            self.assertIsNone(before["shm"])

            out_dir = Path(td) / "strategy_research_out"
            proc = run_python_cli(
                "scripts/export_strategy_research.py",
                [
                    "--database", str(fx.db_path),
                    "--output-dir", str(out_dir),
                    "--min-stock-count", "0",
                ],
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"export_strategy_research.py failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            assert_sqlite_unchanged(self, before, fx.db_path, context="export_strategy_research.py")

            summary_path = out_dir / "strategy-research-summary.json"
            full_path = out_dir / "strategy-research-full.json"
            self.assertTrue(summary_path.is_file())
            self.assertTrue(full_path.is_file())

            summary = load_strict_json(summary_path)
            full_payload = load_strict_json(full_path)
            self.assertEqual(summary["status"], "passed")
            self.assertIs(summary["database"]["unchanged"], True)
            self.assertEqual(summary["database"]["sha256"], before["db"])
            self.assertEqual(summary["payload"]["model_version"], model_version)
            self.assertEqual(full_payload["model_version"], model_version)
            self.assertEqual(full_payload["status"], "ready")

    def test_f7_04_static_export_budget_and_serial_workers_default(self) -> None:
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        export_fn = require_contract_attr(self, exp_mod, "export_static_api")
        slug_strict_fn = require_contract_attr(self, exp_mod, "api_slug_strict")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        expected_fams = require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES")

        # 1) Default --stock-workers == 1 in Python function signature AND CLI --help
        sig = inspect.signature(export_fn)
        self.assertIn("stock_workers", sig.parameters)
        self.assertEqual(
            sig.parameters["stock_workers"].default,
            1,
            "export_static_api stock_workers default must remain 1 (OCI 1 OCPU / 6 GB RAM budget)",
        )
        help_proc = run_python_cli("scripts/export_static_api.py", ["--help"], timeout=60)
        self.assertEqual(help_proc.returncode, 0, f"export_static_api.py --help failed:\n{help_proc.stderr}")
        self.assertIn("--stock-workers", help_proc.stdout)
        self.assertRegex(help_proc.stdout, r"default:\s*1")

        # 2) api_slug_strict parity with frontend/src/stores/apiCache.js staticApiSlug across all 11 canonical URLs
        urls_json = json.dumps(list(CANONICAL_STATIC_API_URLS))
        node_code = f"""
import {{ staticApiSlug }} from './frontend/src/stores/apiCache.js';
const urls = {urls_json};
console.log(JSON.stringify(Object.fromEntries(urls.map((u) => [u, staticApiSlug(u)]))));
"""
        node_proc = run_node_eval(node_code)
        self.assertEqual(node_proc.returncode, 0, f"apiCache.js Node probe failed:\n{node_proc.stderr}")
        js_slugs = json.loads(node_proc.stdout)
        for url in CANONICAL_STATIC_API_URLS:
            self.assertEqual(
                slug_strict_fn(url),
                js_slugs[url],
                f"Slug mismatch for canonical static URL '{url}'",
            )

        # 3) validate_strategy_lab_payload full-market gate (stock_count >= 100)
        large_payload = build_synthetic_large_strategy_lab_payload(
            stock_count=200,
            family_ids=sorted(expected_fams),
            actionable_long_count=2,
            include_quarantined=True,
            unsafe_quarantined=False,
        )
        quality = validate_fn(large_payload, 200)
        self.assertEqual(quality["strategy_lab_status"], "ready")
        self.assertGreaterEqual(quality["strategy_lab_actionable_long_family_count"], 1)
        self.assertEqual(quality["strategy_lab_family_ids"], sorted(expected_fams))
        self.assertEqual(quality["strategy_lab_quarantined_decision_count"], 1)

    def test_f7_05_validate_strategy_research_workflow_remains_strictly_readonly(self) -> None:
        wf_path = require_repo_file(self, ".github/workflows/validate-strategy-research.yml")
        wf_text = wf_path.read_text(encoding="utf-8")
        wf = yaml.safe_load(wf_text)
        self.assertIsInstance(wf, dict)

        # Strictly read-only permissions
        self.assertEqual(
            wf.get("permissions"),
            {"contents": "read", "actions": "read"},
            "validate-strategy-research.yml must restrict permissions to contents:read & actions:read",
        )

        # No schedule trigger
        on_block = wf.get("on") if "on" in wf else wf.get(True)
        self.assertIsInstance(on_block, dict)
        self.assertNotIn("schedule", on_block, "validate-strategy-research.yml must not define a schedule trigger")

        # Concurrency must NOT share market-database-writer
        conc = wf.get("concurrency") or {}
        conc_group = str(conc.get("group") if isinstance(conc, dict) else conc)
        self.assertNotIn("market-database-writer", conc_group)

        # Inspect steps: restore-only SQLite cache, no cache/save, no wrangler/deploy
        jobs = wf.get("jobs") or {}
        self.assertGreater(len(jobs), 0)
        found_sqlite_restore = False
        for job in jobs.values():
            for step in job.get("steps") or []:
                uses = str(step.get("uses") or "")
                run_cmd = str(step.get("run") or "")
                with_path = str((step.get("with") or {}).get("path") or "")
                self.assertNotIn("actions/cache/save", uses, "validate-strategy-research.yml must never save caches")
                if "chip_strategy.db" in with_path:
                    self.assertTrue(
                        uses.startswith("actions/cache/restore@"),
                        f"SQLite cache step must use actions/cache/restore, got uses={uses!r}",
                    )
                    found_sqlite_restore = True
                self.assertNotIn("wrangler", run_cmd.lower(), "Research workflow must not invoke Wrangler")
        self.assertTrue(found_sqlite_restore, "Expected restore-only SQLite cache step in validate-strategy-research.yml")

        # Exact 8 scheduled workflows remain unchanged across .github/workflows/*.yml
        workflows_dir = REPO_ROOT / ".github" / "workflows"
        actual_scheduled: set[str] = set()
        for path in sorted(workflows_dir.glob("*.yml")):
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
            ob = parsed.get("on") if "on" in parsed else parsed.get(True)
            if isinstance(ob, dict) and ob.get("schedule"):
                actual_scheduled.add(path.name)
        self.assertEqual(
            actual_scheduled,
            EXPECTED_SCHEDULED_WORKFLOWS,
            "Scheduled GitHub Actions workflow set drifted from the 8-workflow contract",
        )


class TestF8HandoverDocsAndVerification(unittest.TestCase):
    """F8: Handover documentation synchronization, frontend/scheduler suites, and dependency guardrails."""

    def test_f8_01_strategy_backtest_doc_fixes_trailing_stop_drift(self) -> None:
        sb_doc = require_repo_file(self, "docs/strategy-backtest.md")
        bm_doc = require_repo_file(self, "docs/backend-maintenance.md")

        sb_text = sb_doc.read_text(encoding="utf-8")
        bm_text = bm_doc.read_text(encoding="utf-8")

        stale_pattern = re.compile(r"達\s*5%\s*浮盈|5%\s*浮盈後的\s*7%\s*peak\s*trailing")
        self.assertIsNone(
            stale_pattern.search(sb_text),
            "docs/strategy-backtest.md still contains stale '5% 浮盈' trailing-stop drift (code uses +8% MFE)",
        )
        self.assertIsNone(
            stale_pattern.search(bm_text),
            "docs/backend-maintenance.md still contains stale '5% 浮盈' trailing-stop drift (code uses +8% MFE)",
        )
        self.assertRegex(
            sb_text,
            r"(\+?8%\s*(MFE|浮盈)|MFE[^。\n]*8%)",
            "docs/strategy-backtest.md must document the actual +8% MFE trailing-stop trigger",
        )
        for cost_tok in ("0.1425%", "0.3%", "10 bps"):
            self.assertIn(cost_tok, sb_text, f"docs/strategy-backtest.md missing cost constant '{cost_tok}'")

    def test_f8_02_handover_docs_mention_new_regression_and_calibration_clis(self) -> None:
        doc_paths = (
            "docs/strategy-backtest.md",
            "docs/backend-maintenance.md",
            "README.md",
            "AGENTS.md",
            "docs/deployment.md",
        )
        doc_texts: dict[str, str] = {}
        for rel in doc_paths:
            p = require_repo_file(self, rel)
            doc_texts[rel] = p.read_text(encoding="utf-8")
        combined = "\n".join(doc_texts.values())

        required_refs = (
            "run_strategy_regression.py",
            "run_strategy_calibration.py",
            "docs/reports/strategy_regression_analysis.md",
        )
        for required_ref in required_refs:
            self.assertTrue(
                required_ref in combined,
                f"Handover documentation is missing synchronized reference to '{required_ref}'",
            )

        core_docs_combined = (
            doc_texts["docs/strategy-backtest.md"] + "\n" + doc_texts["docs/backend-maintenance.md"]
        )
        self.assertTrue(
            any(ref in core_docs_combined for ref in required_refs),
            "At least one core maintenance/backtest doc (docs/strategy-backtest.md or "
            "docs/backend-maintenance.md) must reference the new regression/calibration CLI or report",
        )

    def test_f8_03_frontend_strategy_evidence_unit_tests_pass(self) -> None:
        proc = run_shell_cmd(["npm", "test", "--prefix", "frontend"], timeout=120)
        self.assertEqual(
            proc.returncode,
            0,
            f"Frontend unit tests failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        combined = proc.stdout + "\n" + proc.stderr
        self.assertIn("hasExecutableTradePlan strictly enforces evidence_gate.actionable === true", combined)
        self.assertIn("shortlist requires the authoritative family gate", combined)
        self.assertRegex(combined, r"# fail 0\b")
        self.assertRegex(combined, r"# pass [1-9]\d*\b")

    def test_f8_04_cloudflare_scheduler_unit_tests_pass(self) -> None:
        require_repo_file(self, "ops/cloudflare-scheduler/test/scheduler.test.js")
        proc = run_shell_cmd(
            ["node", "--test", "ops/cloudflare-scheduler/test/scheduler.test.js"],
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Cloudflare scheduler unit tests failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_f8_05_no_forbidden_third_party_ml_stat_imports_in_research_modules(self) -> None:
        contract_modules = (
            "backend/services/strategy_regression.py",
            "backend/services/strategy_optimizer.py",
            "scripts/run_strategy_regression.py",
            "scripts/run_strategy_calibration.py",
            "scripts/fetch_research_dataset.py",
        )
        for rel in contract_modules:
            path = require_repo_file(self, rel)
            forbidden = find_forbidden_imports(path)
            self.assertEqual(
                forbidden,
                [],
                f"Module '{rel}' violates pure numpy/pandas/stdlib guardrail by importing {forbidden}",
            )


if __name__ == "__main__":
    unittest.main()
