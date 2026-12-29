"""Tier 5 Iteration 5 Adversarial E2E Tests — Domain B Calibration & Export Gates (GAP-C5-B01..B04).

Strictly opaque-box: imports and invokes ONLY documented public interfaces and subprocess CLIs.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from backend.services.strategy_lab import MODEL_VERSION
from backend.services.strategy_optimizer import run_walk_forward_calibration
from backend.services.strategy_regression import run_full_strategy_regression
from scripts.export_static_api import EXPECTED_STRATEGY_FAMILIES, validate_strategy_lab_payload
from scripts.export_strategy_research import export_strategy_research
from tests_e2e.helpers.contracts import REPO_ROOT, assert_all_finite
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _assert_strict_json(case: unittest.TestCase, payload: object, label: str) -> None:
    assert_all_finite(case, payload, path=label)
    encoded = json.dumps(payload, allow_nan=False)
    case.assertIsInstance(encoded, str)


def _valid_strategy_lab_payload(stock_count: int = 120) -> tuple[dict, list[str]]:
    stock_ids = [f"{2000 + i:04d}" for i in range(stock_count)]
    decisions = [
        {
            "stock_id": sid,
            "decision": "wait_for_signal",
            "is_active_signal": False,
            "entry": {"range": []},
            "exit": {"stop": None, "targets": []},
            "market_view": {
                "stance": "bullish",
                "score": 25.0,
                "coverage_ratio": 0.8,
                "confidence": "medium",
                "quality_status": "normal",
            },
        }
        for sid in stock_ids
    ]
    payload = {
        "status": "ready",
        "model_version": MODEL_VERSION,
        "as_of": "2026-04-15",
        "families": [
            {"family": fam, "metrics": {"status": "ready", "sample_count": 40}}
            for fam in sorted(EXPECTED_STRATEGY_FAMILIES)
        ],
        "variants": [
            {"family": fam, "metrics": {"sample_count": 40}}
            for fam in sorted(EXPECTED_STRATEGY_FAMILIES)
        ],
        "current_count": 4,
        "evidence_policy": {"actionable_long_family_count": 2},
        "decision_count": len(decisions),
        "stock_decisions": decisions,
    }
    return payload, stock_ids


class TestTier5Iter5DomainBCalibrationExport(unittest.TestCase):
    def test_t5_c5_b01_avoid_screener_calibration_cross_sectional_ic_sign_parity(self) -> None:
        """GAP-C5-B01: run_walk_forward_calibration matches strategy_regression IC sign (+1.0) on avoid screeners while keeping directional/long positive controls."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="t5_c5_b01_avoid_ic.db")
            # 10 stocks across 45 trading days. On signal days idx in {12, 20, 28, 34}:
            # - next_day_pressure (avoid, 1d) & high_risk (avoid, 5d): higher risk score => lower forward return => IC == +1.0
            # - generate_signal (directional, 5d) & seven_factors (long, 5d): positive controls => positive IC (NOT inverted!)
            days = _trading_days(date(2025, 1, 2), 45)
            sids_10 = [f"{2300 + i:04d}" for i in range(10)]
            sig_indices = {12, 20, 28, 34}

            with closing(sqlite3.connect(db_path)) as conn:
                conn.executemany(
                    "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                    [(s, f"S{s}", "Semi", "TWSE") for s in sids_10],
                )
                k_rows = []
                i_rows = []
                tdcc_rows = []
                for rank_i, sid in enumerate(sids_10):
                    # rank_i=0: lowest risk (10.5% rise) -> +4.5% fwd; rank_i=9: highest risk (15.0% rise) -> -4.5% fwd
                    rise_mult = 1.105 + 0.005 * rank_i
                    fwd_mult = 1.045 - 0.010 * rank_i
                    sig_inst_buy = 5_000_000.0 - 400_000.0 * rank_i
                    tdcc_rows.extend(
                        [
                            (sid, days[1].isoformat(), "1", 1000, 10.0, 100_000),
                            (sid, days[1].isoformat(), "17", 2000, 100.0, 1_000_000),
                            (sid, days[5].isoformat(), "1", 1500, 15.0, 150_000),
                            (sid, days[5].isoformat(), "17", 2500 + rank_i * 50, 100.0, 1_000_000),
                        ]
                    )
                    for idx, d_obj in enumerate(days):
                        if idx in sig_indices:
                            o = 100.5
                            c = round(100.0 * rise_mult, 2)
                            h = round(c * 1.002, 2)
                            lo = 100.0
                            v = 4000
                            kd_k, kd_d = (70.0, 50.0) if rank_i < 5 else (45.0, 55.0)
                            inst_buy, inst_sell = sig_inst_buy, 100_000.0
                        elif any(1 <= idx - s <= 5 for s in sig_indices):
                            # T+1..T+5 post-signal drift: open=100.0 -> close realizes monotone 1d & 5d forward returns
                            o = 100.0
                            c = round(100.0 * fwd_mult, 2)
                            h = round(max(o, c) * 1.005, 2)
                            lo = round(min(o, c) * 0.995, 2)
                            v = 1000
                            kd_k, kd_d = 40.0, 50.0
                            inst_buy, inst_sell = 200_000.0, 150_000.0
                        else:
                            o, h, lo, c, v = 100.0, 100.5, 99.5, 100.0, 1000
                            kd_k, kd_d = 40.0, 50.0
                            inst_buy, inst_sell = 200_000.0, 150_000.0
                        k_rows.append((sid, d_obj.isoformat(), o, h, lo, c, v, kd_k, kd_d))
                        i_rows.append((sid, d_obj.isoformat(), "Foreign_Investor", inst_buy, inst_sell))
                conn.executemany(
                    "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO institutional_daily(stock_id,date,name,buy,sell) VALUES (?,?,?,?,?)",
                    i_rows,
                )
                conn.executemany(
                    "INSERT INTO custodian_shareholders(stock_id,date,holding_shares_level,people,percent,unit) VALUES (?,?,?,?,?,?)",
                    tdcc_rows,
                )
                conn.commit()

            # 1) strategy_regression ground truth for next_day_pressure on the OOS half (1d horizon)
            sr_rep = run_full_strategy_regression(
                db_path,
                start_date=days[23].isoformat(),
                end_date=days[-1].isoformat(),
                strategies=["next_day_pressure"],
                horizons=(1,),
            )
            _assert_strict_json(self, sr_rep, "t5_c5_b01_sr")
            sr_cs = sr_rep["strategies"]["next_day_pressure"]["cross_sectional"]
            self.assertIsNotNone(sr_cs)
            self.assertGreaterEqual(int(sr_cs["by_horizon"]["1d"]["ic_day_count"]), 2)
            self.assertAlmostEqual(float(sr_cs["spearman_rank_ic"]), 1.0, places=3)
            self.assertGreater(float(sr_cs["top_bottom_spread_pct"]), 5.0)

            # 2) strategy_optimizer calibration MUST match +1.0 on BOTH avoid screeners (next_day_pressure & high_risk)
            #    while preserving positive IC on directional (generate_signal) and long (seven_factors) controls!
            cal_rep = run_walk_forward_calibration(db_path, as_of=days[-1].isoformat())
            _assert_strict_json(self, cal_rep, "t5_c5_b01_cal")
            ndp = cal_rep["screener_calibration"]["next_day_pressure"]
            opt_cs = ndp["baseline_cross_sectional"]
            self.assertIsNotNone(opt_cs)
            self.assertGreaterEqual(int(opt_cs["ic_day_count"]), 1)
            self.assertAlmostEqual(float(opt_cs["spearman_rank_ic"]), 1.0, places=3)
            self.assertAlmostEqual(float(opt_cs["pearson_ic"]), float(sr_cs["pearson_ic"]), places=2)
            self.assertGreater(float(opt_cs["top_bottom_spread_pct"]), 5.0)
            cal_cs = ndp["calibrated_cross_sectional"]
            self.assertIsNotNone(cal_cs)
            self.assertAlmostEqual(float(cal_cs["spearman_rank_ic"]), 1.0, places=3)

            hr = cal_rep["screener_calibration"]["high_risk"]
            hr_cs = hr["baseline_cross_sectional"]
            self.assertIsNotNone(hr_cs)
            self.assertGreaterEqual(int(hr_cs["ic_day_count"]), 1)
            self.assertAlmostEqual(float(hr_cs["spearman_rank_ic"]), 1.0, places=3)
            self.assertGreater(float(hr_cs["top_bottom_spread_pct"]), 4.0)

            gs = cal_rep["screener_calibration"]["generate_signal"]
            gs_cs = gs["baseline_cross_sectional"]
            self.assertIsNotNone(gs_cs)
            self.assertGreaterEqual(int(gs_cs["ic_day_count"]), 1)
            self.assertGreater(float(gs_cs["spearman_rank_ic"]), 0.5)

            sf = cal_rep["screener_calibration"]["seven_factors"]
            sf_cs = sf["baseline_cross_sectional"]
            self.assertIsNotNone(sf_cs)
            self.assertGreaterEqual(int(sf_cs["ic_day_count"]), 1)
            self.assertGreater(float(sf_cs["spearman_rank_ic"]), 0.3)

    def test_t5_c5_b02_optimizer_valuation_calibration_ignores_corrupt_capital_dates(self) -> None:
        """GAP-C5-B02: run_walk_forward_calibration valuation_engine ignores '', '2020-02-30', and early zero-share stock_capital_snapshot rows."""
        with tempfile.TemporaryDirectory() as tmp:
            days = _trading_days(date(2025, 1, 2), 60)
            real_cap_start = days[20]  # 2025-01-30 -> 40 eligible trading days
            sids_6 = [f"{2300 + i:04d}" for i in range(6)]
            rev_months = [(2023, 12)] + [(2024, m) for m in range(1, 12)]

            def _make_ps_db(fname: str, *, corrupt: bool) -> Path:
                p = create_empty_schema_db(tmp, filename=fname)
                with closing(sqlite3.connect(p)) as conn:
                    conn.executemany(
                        "INSERT INTO stock_basic(stock_id,name,industry,type) VALUES (?,?,?,?)",
                        [(s, f"S{s}", "Semi", "TWSE") for s in sids_6],
                    )
                    conn.executemany(
                        "INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
                        [
                            (s, d.isoformat(), 100.0 + idx * 0.2, 101.0 + idx * 0.2, 99.0 + idx * 0.2, 100.5 + idx * 0.2, 2000)
                            for s in sids_6
                            for idx, d in enumerate(days)
                        ],
                    )
                    conn.executemany(
                        "INSERT INTO monthly_revenue(stock_id,date,revenue_year,revenue_month,revenue) VALUES (?,?,?,?,?)",
                        [(s, date(yr, mo, 28).isoformat(), yr, mo, 400_000_000.0) for s in sids_6 for yr, mo in rev_months],
                    )
                    cap_rows = [
                        (s, real_cap_start.isoformat(), 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z")
                        for s in sids_6
                    ]
                    if corrupt:
                        for s in sids_6:
                            cap_rows.append((s, "", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                            cap_rows.append((s, "2020-02-30", 100_000_000.0, 100_000_000.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                        cap_rows.append((sids_6[0], days[0].isoformat(), 0.0, None, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                        cap_rows.append((sids_6[1], days[0].isoformat(), -50.0, 0.0, "finmind", "https://example.test/cap", "2025-01-30T00:00:00Z"))
                    conn.executemany(
                        "INSERT INTO stock_capital_snapshot(stock_id,date,issued_common_shares,diluted_shares,source_name,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                        cap_rows,
                    )
                    conn.commit()
                return p

            db_clean = _make_ps_db("t5_c5_b02_clean.db", corrupt=False)
            db_corrupt = _make_ps_db("t5_c5_b02_corrupt.db", corrupt=True)
            cal_c = run_walk_forward_calibration(db_clean, as_of=days[-1].isoformat())
            cal_x = run_walk_forward_calibration(db_corrupt, as_of=days[-1].isoformat())
            _assert_strict_json(self, cal_x, "t5_c5_b02_cal")
            vc = cal_c["screener_calibration"]["valuation_engine"]
            vx = cal_x["screener_calibration"]["valuation_engine"]
            self.assertEqual(int(vc["evaluated_trading_days"]), 40)
            self.assertEqual(vx["evaluated_trading_days"], vc["evaluated_trading_days"])
            self.assertIsNone(vx.get("reason"))

    def test_t5_c5_b03_export_strategy_research_cli_strict_date_and_failure_diagnostics(self) -> None:
        """GAP-C5-B03: export_strategy_research preserves failure diagnostics on malformed payloads and CLI rejects non-YYYY-MM-DD --as-of."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = create_empty_schema_db(tmp, filename="t5_c5_b03.db")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("INSERT INTO stock_basic(stock_id,name,industry,type) VALUES ('2330','TSMC','Semi','TWSE')")
                conn.execute("INSERT INTO kline_technical(stock_id,date,open,high,low,close,volume) VALUES ('2330','2026-04-15',100,102,99,101,2000)")
                conn.commit()

            # 1) Malformed payloads must still write strategy-research-summary.json & step summary before re-raising
            malformed = [
                ("list_root", ["not-a-dict"], RuntimeError),
                ("bad_decision_item", {"status": "ready", "stock_decisions": ["bad_row"]}, RuntimeError),
                ("bad_family_item", {"status": "ready", "families": ["bad_fam"], "stock_decisions": []}, RuntimeError),
                ("bad_count", {"status": "ready", "current_count": "not_an_int", "stock_decisions": []}, RuntimeError),
                (
                    "nan_float",
                    {
                        "status": "ready",
                        "current_count": True,
                        "evidence_policy": {"metric": float("nan")},
                        "families": [{"family": "breakout", "metrics": {"avg": float("inf")}, "selections": ["bad"]}],
                        "stock_decisions": [],
                    },
                    ValueError,
                ),
            ]
            for label, bad_payload, exc_type in malformed:
                out_dir = root / f"diag_{label}"
                step_md = out_dir / "gh_summary.md"

                def _reject(_p, _n, _ids):
                    raise RuntimeError(f"rejected:{label}")

                with self.assertRaises(exc_type):
                    export_strategy_research(
                        db_path,
                        out_dir,
                        min_stock_count=1,
                        payload_builder=lambda _db, _d, p=bad_payload: p,
                        payload_validator=_reject,
                        github_step_summary=step_md,
                    )
                summary_file = out_dir / "strategy-research-summary.json"
                self.assertTrue(summary_file.is_file(), f"missing diagnostic summary for {label}")
                self.assertTrue(step_md.is_file(), f"missing step summary for {label}")
                summary_obj = json.loads(summary_file.read_text(encoding="utf-8"))
                _assert_strict_json(self, summary_obj, f"t5_c5_b03_{label}")
                self.assertEqual(summary_obj["status"], "failed")
                self.assertTrue(summary_obj["validation_error"])

            # 2) Real CLI subprocess rejects non-YYYY-MM-DD and empty --as-of formats with ValueError & zero artifacts
            for idx, bad_as_of in enumerate(("2026-W16-3", "20260415", "2026-02-30", "")):
                cli_out = root / f"cli_bad_{idx}"
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "scripts.export_strategy_research",
                        "--database",
                        str(db_path),
                        "--output-dir",
                        str(cli_out),
                        "--as-of",
                        bad_as_of,
                        "--min-stock-count",
                        "1",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(proc.returncode, 0, f"CLI accepted invalid --as-of={bad_as_of!r}")
                self.assertIn("ValueError", proc.stderr, f"CLI stderr missing ValueError for --as-of={bad_as_of!r}")
                self.assertIn("--as-of", proc.stderr, f"CLI stderr missing --as-of for --as-of={bad_as_of!r}")
                self.assertFalse((cli_out / "strategy-research-summary.json").exists())

            # Positive control: clean valid export passes via public API
            ok_dir = root / "diag_ok"
            ok_summary = export_strategy_research(
                db_path,
                ok_dir,
                min_stock_count=1,
                payload_builder=lambda _db, _d: {"status": "ready", "current_count": 2, "stock_decisions": []},
                payload_validator=lambda _p, _n, _ids: {"strategy_lab_status": "ready"},
            )
            self.assertEqual(ok_summary["status"], "passed")
            self.assertEqual(ok_summary["decisions"]["current_signal_count"], 2)

    def test_t5_c5_b04_validate_strategy_lab_payload_blocks_duplicate_shadowed_quarantine(self) -> None:
        """GAP-C5-B04: validate_strategy_lab_payload rejects duplicate stock_ids and inspects every raw row for unsafe quarantine."""
        # 1) Unsafe quarantined decision shadowed by a later normal entry for stock "2000"
        payload_shadow, stock_ids = _valid_strategy_lab_payload(120)
        payload_shadow["stock_decisions"].insert(
            0,
            {
                "stock_id": "2000",
                "decision": "buy_on_confirmation",
                "is_active_signal": True,
                "entry": {"range": [100.0, 105.0]},
                "exit": {"stop": 95.0, "targets": [112.0]},
                "research_quality": {"status": "quarantined"},
                "market_view": {
                    "stance": "bullish",
                    "score": 50.0,
                    "coverage_ratio": 0.5,
                    "confidence": "high",
                    "quality_status": "quarantined",
                },
            },
        )
        with self.assertRaises(RuntimeError) as ctx:
            validate_strategy_lab_payload(payload_shadow, 120, stock_ids)
        self.assertIn("duplicate_decisions=True", str(ctx.exception))
        self.assertIn("unsafe_quarantined=['2000']", str(ctx.exception))

        # 2) Duplicate normal stock_id with full 120/120 coverage still fails closed
        payload_dup, stock_ids_d = _valid_strategy_lab_payload(120)
        payload_dup["stock_decisions"].append(dict(payload_dup["stock_decisions"][0]))
        with self.assertRaisesRegex(RuntimeError, "duplicate_decisions=True"):
            validate_strategy_lab_payload(payload_dup, 120, stock_ids_d)

        # 2b) Whitespace-padded duplicate " 2000 " colliding with "2000" still fails closed
        payload_ws, stock_ids_ws = _valid_strategy_lab_payload(120)
        dup_ws = dict(payload_ws["stock_decisions"][0])
        dup_ws["stock_id"] = " 2000 "
        payload_ws["stock_decisions"].append(dup_ws)
        with self.assertRaisesRegex(RuntimeError, "duplicate_decisions=True"):
            validate_strategy_lab_payload(payload_ws, 120, stock_ids_ws)

        # 2c) Out-of-universe "9999" unsafe quarantined trade plan is still rejected
        payload_oou, stock_ids_oou = _valid_strategy_lab_payload(120)
        payload_oou["stock_decisions"].append(
            {
                "stock_id": "9999",
                "decision": "buy_on_confirmation",
                "is_active_signal": True,
                "entry": {"range": [100.0, 105.0]},
                "exit": {"stop": 95.0, "targets": [112.0]},
                "research_quality": {"status": "quarantined"},
                "market_view": {
                    "stance": "bullish",
                    "score": 50.0,
                    "coverage_ratio": 0.5,
                    "confidence": "high",
                    "quality_status": "quarantined",
                },
            }
        )
        with self.assertRaisesRegex(RuntimeError, r"unsafe_quarantined=\['9999'\]"):
            validate_strategy_lab_payload(payload_oou, 120, stock_ids_oou)

        # 3) Backwards-compatible coverage error on 995x duplicate stock still reports decisions=1/1000
        payload_995, _ = _valid_strategy_lab_payload(120)
        payload_995["stock_decisions"] = [
            {
                "stock_id": "2330",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.5},
            }
            for _ in range(995)
        ]
        with self.assertRaisesRegex(RuntimeError, "decisions=1/1000"):
            validate_strategy_lab_payload(payload_995, 1000)

        # 4) Positive control: clean 120-stock payload with 1 safely quarantined entry passes
        payload_ok, stock_ids_ok = _valid_strategy_lab_payload(120)
        payload_ok["stock_decisions"][0] = {
            "stock_id": "2000",
            "decision": "wait_for_signal",
            "is_active_signal": False,
            "entry": {"range": []},
            "exit": {"stop": None, "targets": []},
            "research_quality": {"status": "quarantined"},
            "market_view": {
                "stance": "bearish",
                "score": -15.0,
                "coverage_ratio": 0.0,
                "confidence": "low",
                "quality_status": "quarantined",
            },
        }
        res = validate_strategy_lab_payload(payload_ok, 120, stock_ids_ok)
        self.assertEqual(res["strategy_lab_status"], "ready")
        self.assertEqual(res["strategy_lab_decision_count"], 120)
        self.assertEqual(res["strategy_lab_quarantined_decision_count"], 1)


if __name__ == "__main__":
    unittest.main()
