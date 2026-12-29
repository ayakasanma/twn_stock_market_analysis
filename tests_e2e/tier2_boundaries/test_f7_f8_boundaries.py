"""Tier 2 E2E Boundary Tests: F7 (Production Gate & Lockstep) and F8 (Handover Docs, Precision & Builds).

11 opaque-box boundary-value and negative/error-handling tests (F7=6, F8=5)
covering validate_strategy_lab_payload large-universe thresholds (99 vs 100,
extra/missing/duplicate families, <4 ready variants, 0 actionable long families,
6 unsafe quarantined decision mutations), OCI legacy v7 7-family rollback contract,
entry_signal exact veto boundaries (setup_score 61 vs 62, 昂貴/瘋狂, exit_alert),
stale 5% trailing-stop doc drift checks, isolated dual Vite builds, float64 52-week
high precision, workflow security negative guards, and documented CLI script existence.
"""
from __future__ import annotations

import copy
import re
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    import_contract_module,
    require_contract_attr,
    require_repo_file,
    run_shell_cmd,
)
from tests_e2e.helpers.synthetic_db import (
    build_synthetic_large_strategy_lab_payload,
    finalize_sqlite_file,
    initialize_three_layer_schema,
)


def _open_session(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionMaker()


def _build_entry_veto_db(
    tmp_dir: str | Path,
    *,
    as_of: str = "2026-05-14",
    close: float = 95.0,
    ma20: float = 100.0,
    inst_net_shares: int = -100_000,
    etf_count: int = 1,
    filename: str = "entry_veto.db",
) -> Path:
    """Build a minimal 1-stock (8358) SQLite DB driving exact deterministic setup_score values."""
    db_path = Path(tmp_dir) / filename
    initialize_three_layer_schema(db_path, include_adjusted=False)

    bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range(end=as_of, periods=30)]
    prev_close = round(close / 1.01, 4)  # exact day_chg = +1.0% -> +5 technical points

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES ('8358', '金居', '電子零組件業', '2015-01-01', 'twse', '2026-05-14')"
        )
        conn.execute(
            "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES ('8358', '金居', '電子零組件業', 'AI伺服器', '[\"AI伺服器\"]', '2026-05-14 00:00:00')"
        )
        for idx, d_str in enumerate(bdates):
            if idx == len(bdates) - 1:
                c = close
            elif idx == len(bdates) - 2:
                c = prev_close
            else:
                c = ma20
            conn.execute(
                "INSERT INTO kline_technical "
                "(stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct) "
                "VALUES ('8358', ?, ?, ?, ?, ?, 1000, ?, 0.2)",
                (d_str, round(c * 0.998, 4), round(c * 1.005, 4), round(c * 0.995, 4), c, ma20),
            )

        buy_sh = max(inst_net_shares, 0)
        sell_sh = max(-inst_net_shares, 0)
        conn.execute(
            "INSERT INTO institutional_daily (stock_id, date, name, buy, sell) "
            "VALUES ('8358', ?, 'Foreign_Investor', ?, ?)",
            (as_of, buy_sh, sell_sh),
        )

        for idx in range(etf_count):
            etf_id = f"0098{idx}"
            conn.execute(
                "INSERT INTO etf_basic "
                "(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at) "
                "VALUES (?, ?, ?, '測試投信', 'equity', 1, 1, '2024-01-01', 100000000.0, ?)",
                (etf_id, f"測試ETF{idx}", f"測試主動ETF{idx}", as_of),
            )
            conn.execute(
                "INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at) "
                "VALUES (?, ?, '8358', '金居', 2.5, 500000.0, ?)",
                (as_of, etf_id, as_of),
            )

        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


class TestF7ProductionGateBoundaries(unittest.TestCase):
    """Tier 2 F7: validate_strategy_lab_payload negative gates, OCI v7 rollback & entry_signal vetoes."""

    def test_f7_b01_lockstep_rejects_extra_family_in_large_payload(self) -> None:
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        expected_fams = sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES"))

        payload = build_synthetic_large_strategy_lab_payload(
            stock_count=200,
            family_ids=expected_fams,
            actionable_long_count=2,
        )
        # Baseline valid payload passes
        ok = validate_fn(payload, 200)
        self.assertEqual(ok["strategy_lab_status"], "ready")

        # Inject undeclared family -> rejected at stock_count=200 and exact threshold stock_count=100
        mutated = copy.deepcopy(payload)
        rogue = copy.deepcopy(mutated["families"][0])
        rogue["family"] = "rogue_unapproved_family"
        mutated["families"].append(rogue)

        with self.assertRaisesRegex(RuntimeError, r"extra_families.*rogue_unapproved_family"):
            validate_fn(mutated, 200)
        with self.assertRaisesRegex(RuntimeError, r"extra_families.*rogue_unapproved_family"):
            validate_fn(mutated, 100)

        # Exact threshold contrast: stock_count=99 (<100) skips large-market gate
        res_99 = validate_fn(mutated, 99)
        self.assertEqual(res_99, {"strategy_lab_status": "ready"})

    def test_f7_b02_lockstep_rejects_missing_or_duplicate_family(self) -> None:
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        expected_fams = sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES"))

        with self.subTest("missing_family"):
            dropped = expected_fams[-1]
            payload_missing = build_synthetic_large_strategy_lab_payload(
                stock_count=200,
                family_ids=expected_fams[:-1],
                actionable_long_count=2,
            )
            with self.assertRaisesRegex(RuntimeError, rf"missing_families.*{re.escape(dropped)}"):
                validate_fn(payload_missing, 200)

        with self.subTest("duplicate_family"):
            payload_dup = build_synthetic_large_strategy_lab_payload(
                stock_count=200,
                family_ids=expected_fams,
                actionable_long_count=2,
            )
            payload_dup["families"].append(copy.deepcopy(payload_dup["families"][0]))
            with self.assertRaisesRegex(RuntimeError, r"duplicate_families=True"):
                validate_fn(payload_dup, 200)

        with self.subTest("ready_variants_below_4"):
            payload_low_var = build_synthetic_large_strategy_lab_payload(
                stock_count=200,
                family_ids=expected_fams,
                actionable_long_count=2,
            )
            for idx, variant in enumerate(payload_low_var["variants"]):
                if idx >= 3:
                    variant["metrics"]["sample_count"] = 29
            with self.assertRaisesRegex(RuntimeError, r"ready_variants=3"):
                validate_fn(payload_low_var, 200)

    def test_f7_b03_large_payload_rejects_zero_actionable_long_families(self) -> None:
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        expected_fams = sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES"))

        payload_zero = build_synthetic_large_strategy_lab_payload(
            stock_count=200,
            family_ids=expected_fams,
            actionable_long_count=0,
        )
        with self.assertRaisesRegex(RuntimeError, r"actionable_long_families=0"):
            validate_fn(payload_zero, 200)

        payload_one = build_synthetic_large_strategy_lab_payload(
            stock_count=200,
            family_ids=expected_fams,
            actionable_long_count=1,
        )
        ok = validate_fn(payload_one, 200)
        self.assertEqual(int(ok["strategy_lab_actionable_long_family_count"]), 1)

    def test_f7_b04_large_payload_rejects_unsafe_quarantined_decision(self) -> None:
        exp_mod = import_contract_module(self, "scripts.export_static_api")
        validate_fn = require_contract_attr(self, exp_mod, "validate_strategy_lab_payload")
        expected_fams = sorted(require_contract_attr(self, exp_mod, "EXPECTED_STRATEGY_FAMILIES"))

        base_payload = build_synthetic_large_strategy_lab_payload(
            stock_count=200,
            family_ids=expected_fams,
            actionable_long_count=2,
            include_quarantined=True,
            unsafe_quarantined=False,
        )
        baseline_ok = validate_fn(base_payload, 200)
        self.assertEqual(int(baseline_ok["strategy_lab_quarantined_decision_count"]), 1)

        mutations = (
            ("non_empty_entry_range", lambda d: d["entry"].__setitem__("range", [100.0, 102.0])),
            ("non_null_exit_stop", lambda d: d["exit"].__setitem__("stop", 95.0)),
            ("non_empty_exit_targets", lambda d: d["exit"].__setitem__("targets", [110.0])),
            ("non_wait_decision", lambda d: d.__setitem__("decision", "buy_on_confirmation")),
            ("active_signal_true", lambda d: d.__setitem__("is_active_signal", True)),
            ("high_confidence", lambda d: d["market_view"].__setitem__("confidence", "high")),
        )
        for label, mutator in mutations:
            with self.subTest(mutation=label):
                bad = copy.deepcopy(base_payload)
                quarantined_dec = bad["stock_decisions"][-1]
                self.assertEqual(quarantined_dec["market_view"]["quality_status"], "quarantined")
                mutator(quarantined_dec)
                with self.assertRaisesRegex(RuntimeError, r"unsafe_quarantined"):
                    validate_fn(bad, 200)

    def test_f7_b05_oci_legacy_v7_rollback_compatibility_preserved(self) -> None:
        oci_mod = import_contract_module(self, "scripts.ops.oci_pipeline")
        legacy_ver = require_contract_attr(self, oci_mod, "LEGACY_STRATEGY_MODEL_VERSION")
        legacy_fams = require_contract_attr(self, oci_mod, "LEGACY_STRATEGY_FAMILY_IDS")
        expected_ver = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_MODEL_VERSION")
        expected_fams = require_contract_attr(self, oci_mod, "EXPECTED_STRATEGY_FAMILY_IDS")

        expected_legacy_7 = (
            "boll_squeeze",
            "breakout",
            "distribution_warning",
            "floor_reversal",
            "ma20_pullback",
            "persistent_momentum",
            "signed_volume_continuation",
        )
        self.assertEqual(legacy_ver, "warrant-brother-open-data-v7")
        self.assertEqual(len(legacy_fams), 7, f"Legacy v7 tuple must stay exactly 7 families; got {legacy_fams}")
        self.assertEqual(tuple(sorted(legacy_fams)), expected_legacy_7)
        self.assertTrue(set(legacy_fams).issubset(set(expected_fams)))
        self.assertNotEqual(expected_ver, legacy_ver)

    def test_f7_b06_entry_signal_integration_veto_boundaries(self) -> None:
        es_mod = import_contract_module(self, "backend.services.entry_signal")
        build_es = require_contract_attr(self, es_mod, "build_entry_signals")
        integrate_fn = require_contract_attr(self, es_mod, "integrate_strategy_decision")

        base_decision: dict[str, Any] = {
            "stock_id": "8358",
            "decision": "buy_on_confirmation",
            "chase": "pullback_only",
            "entry": {"range": [94.0, 96.0], "valid_bars": 3},
            "exit": {
                "stop": 89.0,
                "targets": [108.0],
                "time_stop_days": 10,
                "trailing_stop_pct": 7.0,
                "policy": "bracket_trailing",
            },
            "risk_reward": 2.0,
            "exit_alert": {"triggered": False},
        }
        as_of_dt = date(2026, 5, 14)

        def _run_case(
            td: str,
            *,
            name: str,
            close: float,
            ma20: float,
            inst_net_shares: int,
            etf_count: int,
            tier: str,
            exit_alert_triggered: bool = False,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            db_path = _build_entry_veto_db(
                td,
                as_of="2026-05-14",
                close=close,
                ma20=ma20,
                inst_net_shares=inst_net_shares,
                etf_count=etf_count,
                filename=f"{name}.db",
            )
            dec = copy.deepcopy(base_decision)
            dec["exit_alert"] = {"triggered": exit_alert_triggered}
            val_map = {"8358": {"tier": tier, "status": "ok_own_pe"}}
            eng, db = _open_session(db_path)
            try:
                payload = build_es(
                    db,
                    stock_ids=["8358"],
                    as_of=as_of_dt,
                    strategy_decisions={"8358": dec},
                    valuation_map=val_map,
                    use_nature_cache=False,
                )
            finally:
                db.close()
                eng.dispose()
            items = payload.get("items") or payload.get("signals") or []
            self.assertEqual(len(items), 1, f"Expected 1 entry signal item for {name}; got {payload}")
            item = items[0]
            merged = integrate_fn(dec, item)
            self.assertIsInstance(merged, dict)
            return item, merged

        with tempfile.TemporaryDirectory() as td:
            # 1) setup_score == 61.0 (45 + 20 + 1 - 6 + 1 = 61) -> vetoed!
            with self.subTest("setup_score_61_vetoed"):
                item, merged = _run_case(
                    td, name="s61", close=95.0, ma20=100.0, inst_net_shares=-100_000, etf_count=1, tier="偏高"
                )
                self.assertEqual(float(item["setup_score"]), 61.0)
                self.assertEqual(item["action"], "等待綜合條件確認")
                self.assertEqual(item["suggest_buy_range"], [])
                self.assertIsNone(item["suggest_stop_loss"])
                self.assertEqual(item["exit_plan"]["targets"], [])
                self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
                self.assertEqual(merged["entry"]["range"], [])
                self.assertIsNone(merged["exit"]["stop"])
                self.assertEqual(merged["exit"]["targets"], [])
                self.assertIsNone(merged["risk_reward"])

            # 2) setup_score == 62.0 (45 + 20 + 1 - 6 + 2 = 62) -> passes!
            with self.subTest("setup_score_62_passes"):
                item, merged = _run_case(
                    td, name="s62", close=95.0, ma20=100.0, inst_net_shares=-100_000, etf_count=2, tier="偏高"
                )
                self.assertEqual(float(item["setup_score"]), 62.0)
                self.assertEqual(item["action"], "確認後分批建倉")
                self.assertEqual(item["suggest_buy_range"], [94.0, 96.0])
                self.assertEqual(item["suggest_stop_loss"], 89.0)
                self.assertEqual(item["exit_plan"]["targets"], [108.0])
                self.assertEqual(merged["final_decision"], "buy_on_confirmation")
                self.assertEqual(merged["entry"]["range"], [94.0, 96.0])
                self.assertEqual(merged["exit"]["stop"], 89.0)
                self.assertEqual(merged["exit"]["targets"], [108.0])

            # 3) valuation_tier == '昂貴' vetoes even with setup_score == 74 >= 62
            with self.subTest("valuation_expensive_veto"):
                item, merged = _run_case(
                    td, name="expensive", close=100.0, ma20=100.0, inst_net_shares=200_000, etf_count=2, tier="昂貴"
                )
                self.assertGreaterEqual(float(item["setup_score"]), 62.0)
                self.assertEqual(item["action"], "等待綜合條件確認")
                self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
                self.assertEqual(merged["entry"]["range"], [])
                self.assertIsNone(merged["exit"]["stop"])
                self.assertEqual(merged["exit"]["targets"], [])

            # 4) valuation_tier == '瘋狂' vetoes even with setup_score == 68 >= 62
            with self.subTest("valuation_bubble_veto"):
                item, merged = _run_case(
                    td, name="bubble", close=100.0, ma20=100.0, inst_net_shares=200_000, etf_count=2, tier="瘋狂"
                )
                self.assertGreaterEqual(float(item["setup_score"]), 62.0)
                self.assertEqual(item["action"], "等待綜合條件確認")
                self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
                self.assertEqual(merged["entry"]["range"], [])
                self.assertIsNone(merged["exit"]["stop"])
                self.assertEqual(merged["exit"]["targets"], [])

            # 5) exit_alert.triggered == True overrides even setup_score == 100 & tier == '特價'
            with self.subTest("exit_alert_overrides_all"):
                item, merged = _run_case(
                    td,
                    name="exit_alert",
                    close=100.0,
                    ma20=100.0,
                    inst_net_shares=200_000,
                    etf_count=2,
                    tier="特價",
                    exit_alert_triggered=True,
                )
                self.assertGreaterEqual(float(item["setup_score"]), 80.0)
                self.assertEqual(item["action"], "避開／減碼")
                self.assertEqual(item["chase"], "do_not_chase")
                self.assertEqual(merged["final_decision"], "avoid_or_reduce")
                self.assertEqual(merged["entry"]["range"], [])
                self.assertIsNone(merged["exit"]["stop"])
                self.assertEqual(merged["exit"]["targets"], [])


class TestF8HandoverAndBuildBoundaries(unittest.TestCase):
    """Tier 2 F8: Trailing-stop drift, isolated dual Vite builds, float64 precision, workflow & script guards."""

    def test_f8_b01_strategy_backtest_doc_contains_zero_stale_5pct_trailing_refs(self) -> None:
        sb_path = require_repo_file(self, "docs/strategy-backtest.md")
        bm_path = require_repo_file(self, "docs/backend-maintenance.md")
        sb_text = sb_path.read_text(encoding="utf-8")
        bm_text = bm_path.read_text(encoding="utf-8")

        drift_patterns = (
            re.compile(r"達\s*(?<!\d)\+?5%\s*(?:浮盈|MFE)"),
            re.compile(r"(?<!\d)\+?5%\s*浮盈後的\s*7%\s*peak\s*trailing"),
            re.compile(r"bracket[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)[^\n。]*(?:trailing|移動停利)"),
            re.compile(r"(?:trailing|移動停利)[^\n。]*(?<!\d)\+?5%\s*(?:MFE|浮盈)"),
        )
        for doc_name, text in (("docs/strategy-backtest.md", sb_text), ("docs/backend-maintenance.md", bm_text)):
            for pat in drift_patterns:
                m = pat.search(text)
                self.assertIsNone(
                    m,
                    f"{doc_name} contains stale 5% trailing-stop drift matching {pat.pattern!r}: {m.group(0) if m else ''!r}",
                )

        # Require positive +8% MFE trailing-stop documentation in docs/strategy-backtest.md
        # (without falsely rejecting if M3 removes the redundant trailing-stop sentence from backend-maintenance.md)
        self.assertRegex(
            sb_text,
            r"(\+?8%\s*(MFE|浮盈)|MFE[^。\n]*8%)",
            "docs/strategy-backtest.md must positively document the +8% MFE trailing-stop trigger",
        )

    def test_f8_b02_dual_vite_frontend_builds_succeed(self) -> None:
        require_repo_file(self, "frontend/package.json")
        require_repo_file(self, "frontend/vite.config.js")

        with tempfile.TemporaryDirectory() as td:
            dist_dynamic = Path(td) / "dist_dynamic"
            dist_static = Path(td) / "dist_static"

            builds = (
                ("dynamic", dist_dynamic, {"VITE_STATIC_API": "false"}),
                ("static", dist_static, {"VITE_STATIC_API": "true"}),
            )
            for mode, out_dir, env_ov in builds:
                with self.subTest(build_mode=mode):
                    proc = run_shell_cmd(
                        [
                            "npm",
                            "run",
                            "build",
                            "--prefix",
                            "frontend",
                            "--",
                            "--outDir",
                            str(out_dir),
                            "--emptyOutDir",
                        ],
                        env_overrides=env_ov,
                        timeout=180,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"Vite {mode} build failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
                    )
                    index_html = out_dir / "index.html"
                    self.assertTrue(index_html.is_file() and index_html.stat().st_size > 0)
                    assets_dir = out_dir / "assets"
                    self.assertTrue(assets_dir.is_dir())
                    js_files = [p for p in assets_dir.glob("*.js") if p.stat().st_size > 0]
                    css_files = [p for p in assets_dir.glob("*.css") if p.stat().st_size > 0]
                    self.assertGreater(len(js_files), 0, f"{mode} build emitted no JS assets")
                    self.assertGreater(len(css_files), 0, f"{mode} build emitted no CSS assets")
                    js_names = [p.name for p in js_files]
                    self.assertTrue(
                        any(n.startswith("vue-vendor-") for n in js_names),
                        f"{mode} build missing vue-vendor chunk: {js_names}",
                    )
                    self.assertTrue(
                        any(n.startswith("charts-vendor-") for n in js_names),
                        f"{mode} build missing charts-vendor chunk: {js_names}",
                    )

    def test_f8_b03_float64_precision_on_exact_52w_high_boundary(self) -> None:
        sl_mod = import_contract_module(self, "backend.services.strategy_lab")
        build_feats = require_contract_attr(self, sl_mod, "build_kline_features")
        get_masks = require_contract_attr(self, sl_mod, "strategy_masks")

        # Verify our test target prices actually suffer float32 downward truncation
        targets = (("8358", 100.1), ("2330", 987.6))
        for _, p in targets:
            self.assertLess(float(np.float32(p)), float(np.float64(p)))

        bdates = [ts.strftime("%Y-%m-%d") for ts in pd.bdate_range("2025-01-02", periods=260)]
        rows: list[dict[str, Any]] = []
        for sid, target_px in targets:
            # Smoothly climb from 60% of target_px to exact target_px on bar 251 (252nd bar)
            # ensuring close > ma60 > ma120, volume=1000 (>=500), traded_value >= 20M
            start_px = target_px * 0.60
            for i, d_str in enumerate(bdates):
                if i < 251:
                    c = start_px + (target_px * 0.99 - start_px) * (i / 250.0)
                    h = c * 1.001
                    l = c * 0.998
                    o = c * 0.999
                elif i == 251:
                    c = target_px
                    h = target_px
                    l = target_px * 0.995
                    o = target_px * 0.997
                else:
                    c = target_px * (1.0 + 0.001 * (i - 251))
                    h = c * 1.001
                    l = c * 0.998
                    o = c * 0.999
                rows.append(
                    {
                        "stock_id": sid,
                        "date": d_str,
                        "open": o,
                        "high": h,
                        "low": l,
                        "close": c,
                        "volume": 1000,
                    }
                )

        feats, _ = build_feats(pd.DataFrame(rows))
        masks = get_masks(feats)

        self.assertEqual(feats["annual_high252"].dtype, np.float64)
        self.assertEqual(feats["ma120_20d_ago"].dtype, np.float64)

        for sid, target_px in targets:
            with self.subTest(stock_id=sid, price=target_px):
                sub_idx = feats.index[feats["stock_id"] == sid].tolist()
                idx_250 = sub_idx[250]  # 251st bar -> 1 bar short of 252
                idx_251 = sub_idx[251]  # 252nd bar -> exact 52w high

                self.assertTrue(pd.isna(feats.loc[idx_250, "annual_high252"]))
                self.assertFalse(bool(masks["annual_high_proximity_base"].loc[idx_250]))
                self.assertFalse(bool(masks["annual_high_proximity_tight"].loc[idx_250]))

                self.assertEqual(float(feats.loc[idx_251, "annual_high252"]), target_px)
                self.assertEqual(
                    float(feats.loc[idx_251, "close"]) / float(feats.loc[idx_251, "annual_high252"]),
                    1.0,
                )
                self.assertTrue(
                    bool(masks["annual_high_proximity_base"].loc[idx_251]),
                    f"float64 52w high boundary failed on {sid} at price {target_px}",
                )
                self.assertTrue(
                    bool(masks["annual_high_proximity_tight"].loc[idx_251]),
                    f"float64 52w high tight boundary failed on {sid} at price {target_px}",
                )

    def test_f8_b04_validate_strategy_research_workflow_negative_guards(self) -> None:
        wf_path = require_repo_file(self, ".github/workflows/validate-strategy-research.yml")
        wf_text = wf_path.read_text(encoding="utf-8")
        wf = yaml.safe_load(wf_text)
        self.assertIsInstance(wf, dict)

        # 1) Zero cache save, zero wrangler/pages deploy, zero secrets.*
        self.assertNotIn("actions/cache/save", wf_text)
        self.assertNotIn("wrangler", wf_text.lower())
        self.assertNotIn("pages deploy", wf_text.lower())
        self.assertNotIn("secrets.", wf_text)

        # 2) Zero market-database-writer concurrency & zero schedule trigger
        on_block = wf.get("on") if "on" in wf else wf.get(True)
        self.assertIsInstance(on_block, dict)
        self.assertNotIn("schedule", on_block)
        conc = wf.get("concurrency") or {}
        conc_group = str(conc.get("group") if isinstance(conc, dict) else conc)
        self.assertNotIn("market-database-writer", conc_group)

        # 3) Positive contract checks: restore-only SQLite cache, --min-stock-count 1800, sha256sum & diff -u
        found_restore = False
        for job in (wf.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                uses = str(step.get("uses") or "")
                with_path = str((step.get("with") or {}).get("path") or "")
                self.assertNotIn("actions/cache/save", uses)
                if "chip_strategy.db" in with_path:
                    self.assertTrue(uses.startswith("actions/cache/restore@"), f"Unexpected SQLite cache action: {uses}")
                    found_restore = True
        self.assertTrue(found_restore)
        self.assertIn("scripts/export_strategy_research.py", wf_text)
        self.assertRegex(wf_text, r"--min-stock-count\s+1800\b")
        self.assertIn("sha256sum", wf_text)
        self.assertIn("diff -u", wf_text)

        # 4) Zero TZ=Asia/Taipei ... date -u timezone bug across ALL GitHub Actions workflows
        tz_utc_bug = re.compile(r"TZ=Asia/Taipei[^\n]*\bdate\b[^\n]*-u\b")
        for yml_path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
            yml_text = yml_path.read_text(encoding="utf-8")
            m = tz_utc_bug.search(yml_text)
            self.assertIsNone(
                m,
                f"Workflow {yml_path.name} contains TZ=Asia/Taipei + date -u UTC bug: {m.group(0) if m else ''!r}",
            )

    def test_f8_b05_documented_cli_scripts_all_exist_on_disk(self) -> None:
        doc_rels = (
            "docs/strategy-backtest.md",
            "docs/backend-maintenance.md",
            "README.md",
            "AGENTS.md",
            "docs/deployment.md",
        )
        script_re = re.compile(r"(?<![A-Za-z0-9_./-])(scripts/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*\.py)\b")

        refs_by_script: dict[str, set[str]] = {}
        core_scripts: set[str] = set()
        for rel in doc_rels:
            doc_path = require_repo_file(self, rel)
            doc_text = doc_path.read_text(encoding="utf-8")
            for match in script_re.finditer(doc_text):
                script_rel = match.group(1)
                refs_by_script.setdefault(script_rel, set()).add(rel)
                if rel in ("docs/strategy-backtest.md", "docs/backend-maintenance.md"):
                    core_scripts.add(script_rel)

        self.assertGreaterEqual(
            len(core_scripts),
            10,
            f"Expected >= 10 concrete scripts/*.py references in core docs; extracted only {sorted(core_scripts)}",
        )

        missing = {
            script_rel: sorted(docs)
            for script_rel, docs in sorted(refs_by_script.items())
            if not (REPO_ROOT / script_rel).is_file()
        }
        self.assertEqual(
            missing,
            {},
            f"Handover docs reference non-existent CLI scripts on disk: {missing}",
        )


if __name__ == "__main__":
    unittest.main()
