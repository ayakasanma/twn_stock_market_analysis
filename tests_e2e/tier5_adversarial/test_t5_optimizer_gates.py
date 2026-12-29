"""Tier 5 Adversarial E2E Tests: Optimizer Promotion Gates, Type Safety, Segment Continuity, Ex-Div Tolerance, P/S & Aliases.

Covers C2-G1, C2-G2, C2-G3, C2-G4, C2-G5, C2-G6, C2-G7 exclusively via public interfaces.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from backend.services.strategy_lab import build_kline_features
from backend.services.strategy_optimizer import (
    build_kline_context,
    compute_equal_weight_benchmark_from_ctx,
    compute_plateau_stability,
    deflated_sharpe_probability,
    evaluate_promotion_gate,
    run_walk_forward_calibration,
    simulate_grid_trades,
    student_t_two_sided_pvalue,
)
from backend.services.strategy_regression import (
    ForwardPriceIndex,
    StockPriceSeries,
    compute_equal_weight_benchmark,
    run_full_strategy_regression,
)
from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    assert_all_finite,
    run_node_eval,
)
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _good_oos_metrics(**overrides) -> dict:
    base = {
        "status": "ready",
        "sample_count": 80,
        "years_tested": 3,
        "positive_years": 3,
        "exit_day_count": 40,
        "avg_net_return_pct": 1.8,
        "avg_return_pct": 1.8,
        "profit_factor": 1.65,
        "win_rate_pct": 62.0,
        "stress_pass": True,
        "excess_return_pct": 0.9,
        "daily_t_stat": 3.5,
    }
    base.update(overrides)
    return base


class TestTier5OptimizerGatesAdversarial(unittest.TestCase):
    def test_t5_c2_g1_single_year_252_trading_days_screener_cannot_promote(self) -> None:
        """C2-G1: A 252-day single-year screener (years_tested=1) must remain diagnostic_only with oos_years_insufficient."""
        # Direct public promotion-gate proof: even with 252 trading days and strong metrics, years_tested=1 MUST NOT promote!
        dec_1yr, reasons_1yr = evaluate_promotion_gate(
            _good_oos_metrics(years_tested=1, positive_years=1),
            baseline_metrics=_good_oos_metrics(avg_net_return_pct=0.4, avg_return_pct=0.4, years_tested=1, positive_years=1),
            fdr_q_value=0.001,
            deflated_sharpe_prob=0.95,
            plateau_stability={"is_stable_plateau": True, "neighbor_pass_ratio": 1.0},
            evaluated_trading_days=252,
            require_250_days=True,
            require_two_years=True,
        )
        self.assertEqual(dec_1yr, "diagnostic_only")
        self.assertIn("oos_years_insufficient", reasons_1yr)

        # Full end-to-end single-year (258 trading days inside 2024) calibration run never promotes any screener
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c2_g1_1yr_252d.db")
            days = _trading_days(date(2024, 1, 2), 258)
            self.assertEqual({d.year for d in days}, {2024})
            with closing(sqlite3.connect(str(db_path))) as conn:
                sids = [f"20{i:02d}" for i in range(1, 13)]
                for sid in sids:
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                k_rows = []
                i_rows = []
                for s_i, sid in enumerate(sids):
                    px = 100.0
                    is_winner = s_i < 6
                    for d_obj in days:
                        di = d_obj.isoformat()
                        if is_winner:
                            o = px * 1.001
                            c = px * 1.015
                            h = c * 1.005
                            lo = o * 0.995
                            vol = 4000
                        else:
                            o = px
                            c = px
                            h = px * 1.002
                            lo = px * 0.998
                            vol = 1500
                        k_rows.append((di, sid, round(o, 4), round(h, 4), round(lo, 4), round(c, 4), vol, round(c * 0.96, 4), 0.5, 65.0, 50.0))
                        if is_winner:
                            i_rows.append((di, sid, "Foreign_Investor", 3000000, 0))
                            i_rows.append((di, sid, "Investment_Trust", 2000000, 0))
                        px = c
                conn.executemany(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                    i_rows,
                )
                conn.commit()

            rep = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            for s_id, entry in rep["screener_calibration"].items():
                self.assertEqual(entry["evaluated_dates"], entry["evaluated_trading_days"], f"{s_id} alias mismatch")
                self.assertLess(entry["calibrated"]["years_tested"], 2, f"{s_id} single-year DB cannot have >=2 years")
                self.assertEqual(entry["promotion_decision"], "diagnostic_only", f"{s_id} promoted on 1-year DB")
                if entry["status"] != "unavailable":
                    self.assertIn("oos_years_insufficient", entry["reason_codes"], f"{s_id} missing oos_years_insufficient")

    def test_t5_c2_g2_promotion_gate_and_stat_helpers_reject_bool_strings_nan_inf(self) -> None:
        """C2-G2: evaluate_promotion_gate and stat helpers must fail closed on bool, non-numeric strings, NaN/Inf, and truthy non-bool plateau."""
        good_plateau = {"is_stable_plateau": True, "neighbor_pass_ratio": 0.75}
        base_ok = _good_oos_metrics(avg_net_return_pct=0.5, avg_return_pct=0.5)

        # Control: genuine valid inputs promote cleanly
        dec_ok, reasons_ok = evaluate_promotion_gate(
            _good_oos_metrics(),
            baseline_metrics=base_ok,
            fdr_q_value=0.02,
            deflated_sharpe_prob=0.80,
            plateau_stability=good_plateau,
            bonferroni_t_threshold_val=2.0,
            require_bonferroni_t=True,
        )
        self.assertEqual((dec_ok, reasons_ok), ("promote", []))

        hostile_cases = [
            ("excess_bool", _good_oos_metrics(excess_return_pct=True), {}, "retain_baseline", "benchmark_alpha_not_positive"),
            ("excess_str", _good_oos_metrics(excess_return_pct="bad_str"), {}, "retain_baseline", "benchmark_alpha_not_positive"),
            ("excess_nan", _good_oos_metrics(excess_return_pct=float("nan")), {}, "retain_baseline", "benchmark_alpha_not_positive"),
            ("fdr_bool", _good_oos_metrics(), {"fdr_q_value": False}, "retain_baseline", "fdr_q_value_above_alpha"),
            ("fdr_str", _good_oos_metrics(), {"fdr_q_value": "bad_str"}, "retain_baseline", "fdr_q_value_above_alpha"),
            ("dsr_bool", _good_oos_metrics(), {"deflated_sharpe_prob": True}, "retain_baseline", "deflated_sharpe_below_threshold"),
            ("dsr_inf", _good_oos_metrics(), {"deflated_sharpe_prob": float("inf")}, "retain_baseline", "deflated_sharpe_below_threshold"),
            ("t_bool", _good_oos_metrics(daily_t_stat=True), {"require_bonferroni_t": True, "bonferroni_t_threshold_val": 0.5}, "retain_baseline", "daily_t_stat_below_bonferroni_threshold"),
            ("pos_years_bool", _good_oos_metrics(years_tested=2, positive_years=True), {}, "retain_baseline", "multi_year_consistency_failed"),
            ("plateau_str", _good_oos_metrics(), {"plateau_stability": {"is_stable_plateau": "false"}}, "retain_baseline", "unstable_parameter_plateau"),
            ("sample_bool", _good_oos_metrics(sample_count=True), {}, "diagnostic_only", "oos_sample_insufficient"),
            ("years_bool", _good_oos_metrics(years_tested=True), {}, "diagnostic_only", "oos_years_insufficient"),
            ("exit_days_bool", _good_oos_metrics(exit_day_count=True), {}, "diagnostic_only", "oos_exit_days_insufficient"),
            ("eval_days_bool", _good_oos_metrics(), {"require_250_days": True, "evaluated_trading_days": True}, "diagnostic_only", "sample_depth_below_250_trading_days"),
        ]
        for label, oos_m, kw_over, exp_dec, exp_reason in hostile_cases:
            with self.subTest(case=label):
                kw = {
                    "baseline_metrics": base_ok,
                    "fdr_q_value": 0.02,
                    "deflated_sharpe_prob": 0.80,
                    "plateau_stability": good_plateau,
                    **kw_over,
                }
                dec, reasons = evaluate_promotion_gate(oos_m, **kw)
                self.assertEqual(dec, exp_dec, f"{label}: got {(dec, reasons)}")
                self.assertIn(exp_reason, reasons, f"{label}: missing {exp_reason} in {reasons}")

        # student_t_two_sided_pvalue & deflated_sharpe_probability hardening
        self.assertIsNone(student_t_two_sided_pvalue(2.5, True))
        self.assertIsNone(student_t_two_sided_pvalue(True, 30))
        dsr_bad_var = deflated_sharpe_probability([0.5, 1.0, 0.8, 1.2, 0.9], total_trials=10, sr_var_trials="bad")
        dsr_bool_var = deflated_sharpe_probability([0.5, 1.0, 0.8, 1.2, 0.9], total_trials=10, sr_var_trials=True)
        self.assertTrue(0.0 <= dsr_bad_var <= 1.0)
        self.assertTrue(0.0 <= dsr_bool_var <= 1.0)

    def test_t5_c2_g3_zero_loss_profit_factor_parity_with_js_rejects_99_99_101_and_bool(self) -> None:
        """C2-G3: Zero-loss PF=None requires exact win_rate_pct==100.0 and bool PF never falls through (exact JS parity)."""
        good_plateau = {"is_stable_plateau": True, "neighbor_pass_ratio": 1.0}
        dec_100, r_100 = evaluate_promotion_gate(
            _good_oos_metrics(profit_factor=None, win_rate_pct=100.0),
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.80,
            plateau_stability=good_plateau,
        )
        self.assertEqual((dec_100, r_100), ("promote", []))

        for label, pf_val, wr_val in (
            ("wr_99_99", None, 99.99),
            ("wr_101_0", None, 101.0),
            ("pf_false", False, 100.0),
            ("pf_true", True, 100.0),
        ):
            with self.subTest(case=label):
                dec, reasons = evaluate_promotion_gate(
                    _good_oos_metrics(profit_factor=pf_val, win_rate_pct=wr_val),
                    fdr_q_value=0.01,
                    deflated_sharpe_prob=0.80,
                    plateau_stability=good_plateau,
                )
                self.assertEqual(dec, "retain_baseline")
                self.assertIn("oos_profit_factor_not_above_one", reasons)

                # Same check via compute_plateau_stability neighbor evaluation
                grid = {
                    (0,): {"config_id": "c", "sample_count": 50, "avg_net_return_pct": 1.5, "profit_factor": 1.5, "stress_pass": True},
                    (1,): {"config_id": "n", "sample_count": 50, "avg_net_return_pct": 1.2, "profit_factor": pf_val, "win_rate_pct": wr_val, "stress_pass": True},
                }
                pl = compute_plateau_stability(grid, (0,))
                self.assertFalse(pl["is_stable_plateau"])
                self.assertFalse(pl["neighbors"][0]["passed"])

        # Cross-verify exact JS formatProfitFactor parity
        js_path = (REPO_ROOT / "frontend" / "src" / "models" / "strategyEvidenceModel.js").as_uri()
        proc = run_node_eval(
            f"import {{ formatProfitFactor }} from {json.dumps(js_path)};\n"
            "const cases = [\n"
            "  { profit_factor: null, win_rate_pct: 100, sample_count: 50 },\n"
            "  { profit_factor: null, win_rate_pct: 99.99, sample_count: 50 },\n"
            "  { profit_factor: null, win_rate_pct: 101, sample_count: 50 },\n"
            "  { profit_factor: false, win_rate_pct: 100, sample_count: 50 },\n"
            "  { profit_factor: true, win_rate_pct: 100, sample_count: 50 },\n"
            "];\n"
            "console.log(JSON.stringify(cases.map(formatProfitFactor)));\n"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip()), ["∞（無虧損）", "未知", "未知", "未知", "未知"])

    def test_t5_c2_g4_limit_up_and_exit_limit_down_segment_continuity_and_adjusted_splits(self) -> None:
        """C2-G4: Limit-up and exit-limit-down masks must respect segment boundaries (>14d gap) and adjusted split bases."""
        # Case A: >14d calendar gap with flat -12% drop -> bar_is_exit_limit_down must be False across gap
        df_gap = pd.DataFrame(
            [
                {"stock_id": "2330", "date": "2024-01-02", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
                {"stock_id": "2330", "date": "2024-01-03", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
                {"stock_id": "2330", "date": "2024-01-25", "open": 88.0, "high": 88.0, "low": 88.0, "close": 88.0, "volume": 1000},
            ]
        )
        feats_gap, _ = build_kline_features(df_gap)
        ctx_gap = build_kline_context(feats_gap, use_adjusted=False)
        self.assertEqual(ctx_gap.raw_seg.tolist(), [0, 0, 1])
        self.assertFalse(bool(ctx_gap.bar_is_exit_limit_down[2]))

        # Case B + C + D: Adjusted 2-for-1 split on exit bar, adjusted 1-for-2 reverse split on entry bar, AND genuine ex-split limit lock
        days = _trading_days(date(2024, 2, 1), 5)
        d_isos = [d.isoformat() for d in days]
        ords = np.asarray([d.toordinal() for d in days], dtype=np.int32)

        # Stock 2330: signal on bar 0, entry bar 1, exit bar 3 is clean 2-for-1 split (raw 100->50 flat, adj constant 50)
        # Stock 2603: signal on bar 0, entry bar 1 is clean 1-for-2 reverse split (raw 50->100 flat, adj constant 100)
        # Stock 2317: signal on bar 0, entry bar 1 is 1-for-2 reverse split PLUS genuine +10% limit-up (raw 50->110 flat, adj 100->110 flat)
        rows = []
        series_map: dict[str, StockPriceSeries] = {}
        specs = {
            "2330": (
                [100.0, 100.0, 100.0, 50.0, 50.0],
                [50.0, 50.0, 50.0, 50.0, 50.0],
            ),
            "2603": (
                [50.0, 100.0, 100.0, 100.0, 100.0],
                [100.0, 100.0, 100.0, 100.0, 100.0],
            ),
            "2317": (
                [50.0, 110.0, 110.0, 110.0, 110.0],
                [100.0, 110.0, 110.0, 110.0, 110.0],
            ),
        }
        for sid, (raw_px, adj_px) in specs.items():
            for i, (di, rp) in enumerate(zip(d_isos, raw_px)):
                rows.append({"stock_id": sid, "date": di, "open": rp, "high": rp, "low": rp, "close": rp, "volume": 2000})
            ra = np.asarray(raw_px, dtype=np.float64)
            aa = np.asarray(adj_px, dtype=np.float64)
            raw_disc = np.zeros(5, dtype=bool)
            raw_disc[1:] = np.abs((ra[1:] - ra[:-1]) / ra[:-1] * 100.0) > 35.0 + 1e-9
            raw_seg = np.cumsum(raw_disc.astype(np.int32), dtype=np.int32)
            eval_disc = np.zeros(5, dtype=bool)
            eval_seg = np.zeros(5, dtype=np.int32)
            series_map[sid] = StockPriceSeries(
                stock_id=sid,
                dates=d_isos,
                date_to_idx={d: idx for idx, d in enumerate(d_isos)},
                date_ordinals=ords,
                opens=ra,
                highs=ra,
                lows=ra,
                closes=ra,
                volumes=np.full(5, 2000.0),
                eval_opens=aa,
                eval_highs=aa,
                eval_lows=aa,
                eval_closes=aa,
                discontinuity=raw_disc,
                segment_id=raw_seg,
                eval_discontinuity=eval_disc,
                eval_segment_id=eval_seg,
                adjusted_applied=True,
            )

        feats_sp, _ = build_kline_features(pd.DataFrame(rows))
        pidx = ForwardPriceIndex(series_map)
        ctx_sp = build_kline_context(feats_sp, price_index=pidx, use_adjusted=True)

        # Signal on bar 0 of each stock (row indices 0, 5, 10 in sorted stock_id order: 2317, 2330, 2603)
        mask = np.zeros(ctx_sp.n_rows, dtype=bool)
        for idx_r in range(ctx_sp.n_rows):
            if ctx_sp.date_codes[idx_r] == 0:
                mask[idx_r] = True

        bundle = simulate_grid_trades(
            ctx_sp,
            mask,
            config_id="t5_split",
            coord=(0,),
            direction="long",
            primary_horizon=3,
            stop_pct=0.20,
            target_pct=0.50,
            cooldown_days=0,
            exit_policy="time_or_emergency_stop",
            use_adjusted=True,
        )
        # 2330 and 2603 execute cleanly (2 trades, 0 exit limit-down lockouts); 2317 is skipped for genuine +10% ex-split limit-up lock!
        self.assertEqual(bundle.skipped_counts["limit_locked"], 1)
        self.assertEqual(bundle.skipped_counts["exit_limit_down_locked"], 0)
        self.assertEqual(bundle.net_returns.size, 2)
        self.assertTrue(np.all(~bundle.exit_limit_down))

        # Bit-exact parity between optimizer ctx benchmark and regression benchmark on adjusted split/capital-reduction bars
        b_ctx, d_ctx = compute_equal_weight_benchmark_from_ctx(ctx_sp, horizons=(1, 3), use_adjusted=True)
        b_reg, d_reg = compute_equal_weight_benchmark(
            pidx, {"2330", "2603", "2317"}, eval_start_iso=None, eval_end_iso=None, horizons=(1, 3), use_adjusted=True
        )
        self.assertEqual(b_ctx, b_reg)
        self.assertEqual(d_ctx, d_reg)
        self.assertAlmostEqual(d_ctx[3][d_isos[0]], 0.0, places=9)

    def test_t5_c2_g5_ex_dividend_audit_exact_35pct_ieee754_boundary(self) -> None:
        """C2-G5: Exact -35.0% IEEE-754 price drop (13.0 -> 8.45) must NOT be misclassified as quarantined_by_35pct."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c2_g5_35pct.db")
            days = _trading_days(date(2025, 1, 2), 40)
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')")
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    if idx < 15:
                        c, dv, adj_c = 13.0, 0.0, 8.45
                    elif idx == 15:
                        # Exact -35.0% drop: (8.45/13.0 - 1)*100 == -35.00000000000001 in IEEE-754 float64
                        c, dv, adj_c = 8.45, 4.55, 8.45
                    elif idx < 25:
                        c, dv, adj_c = 100.0 if idx >= 20 else 8.45, 0.0, 100.0 if idx >= 20 else 8.45
                    elif idx == 25:
                        # Strictly > 35% drop (-35.01%) -> MUST be quarantined
                        c, dv, adj_c = 64.99, 35.01, 100.0
                    else:
                        c, dv, adj_c = 64.99, 0.0, 100.0
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2330',?,?,?,?,1500)",
                        (di, c, c, c, c),
                    )
                    conn.execute(
                        "INSERT INTO kline_adjusted_research (stock_id,date,adj_close,dividend,split_ratio) VALUES ('2330',?,?,?,1.0)",
                        (di, adj_c, dv),
                    )
                conn.commit()

            rep = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_screeners=False,
                include_candidates=False,
                include_market_view=False,
                include_adjusted=True,
            )
            gap_s = rep["ex_dividend_sensitivity"]["ex_dividend_gap_summary"]
            self.assertEqual(gap_s["unquarantined_dividend_events"], 1)
            self.assertEqual(gap_s["quarantined_by_35pct_count"], 1)
            by_date = {ex["date"]: ex for ex in gap_s["notable_examples"]}
            self.assertIs(by_date[days[15].isoformat()]["quarantined_by_35pct"], False)
            self.assertIs(by_date[days[25].isoformat()]["quarantined_by_35pct"], True)

    def test_t5_c2_g6_valuation_engine_calibration_supports_peer_ps_without_quarterly_eps(self) -> None:
        """C2-G6: P/S-only DB (stock_capital_snapshot + 12m monthly_revenue, 0 quarterly_eps) must evaluate in valuation_engine calibration."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c2_g6_peer_ps.db")
            days = _trading_days(date(2025, 1, 2), 45)
            with closing(sqlite3.connect(str(db_path))) as conn:
                sids = [f"30{i:02d}" for i in range(1, 16)]
                for s_i, sid in enumerate(sids):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                    conn.execute(
                        "INSERT INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags) VALUES (?, ?, 'Semi', 'AI_PS', '[\"AI\"]')",
                        (sid, sid),
                    )
                    conn.execute(
                        "INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
                        "VALUES ('2025-01-01', ?, 100000000.0, 100000000.0, 'test', 'https://example.invalid', '2025-01-01T00:00:00Z')",
                        (sid,),
                    )
                    for mo in range(1, 13):
                        conn.execute(
                            "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) VALUES (?,?,?,2024,?,10.0)",
                            (f"2024-{mo:02d}-01", sid, 1_000_000.0 + s_i * 50_000.0, mo),
                        )
                    for d_i, d_obj in enumerate(days):
                        px = round(50.0 + s_i * 5.0 + d_i * 0.2, 2)
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,2000)",
                            (d_obj.isoformat(), sid, px, px + 0.5, px - 0.5, px),
                        )
                conn.commit()

            reg = run_full_strategy_regression(db_path, strategies=["valuation_engine"], horizons=(5, 20))
            cal = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            reg_val = reg["strategies"]["valuation_engine"]
            cal_val = cal["screener_calibration"]["valuation_engine"]
            self.assertNotEqual(reg_val["status"], "unavailable")
            self.assertNotEqual(cal_val["status"], "unavailable")
            self.assertGreater(cal_val["evaluated_trading_days"], 0)
            self.assertEqual(cal_val["evaluated_trading_days"], reg_val["data_window"]["evaluated_dates"])
            self.assertEqual(cal_val["evaluated_dates"], cal_val["evaluated_trading_days"])

    def test_t5_c2_g7_plateau_and_screener_additive_aliases_and_249_vs_250_boundary(self) -> None:
        """C2-G7: Plateau stability and screener calibration emit additive aliases matching canonical fields across 249 vs 250 days."""
        empty_pl = compute_plateau_stability({}, None)
        self.assertEqual(empty_pl["neighbor_pass_rate"], empty_pl["neighbor_pass_ratio"])
        self.assertEqual(empty_pl["is_stable"], empty_pl["is_stable_plateau"])
        self.assertIs(empty_pl["is_stable"], False)

        grid = {
            (0,): {"config_id": "c", "sample_count": 60, "avg_net_return_pct": 2.0, "profit_factor": 1.8, "stress_pass": True},
            (1,): {"config_id": "n1", "sample_count": 60, "avg_net_return_pct": 1.6, "profit_factor": 1.5, "stress_pass": True},
        }
        good_pl = compute_plateau_stability(grid, (0,))
        self.assertEqual(good_pl["neighbor_pass_rate"], 1.0)
        self.assertEqual(good_pl["neighbor_pass_rate"], good_pl["neighbor_pass_ratio"])
        self.assertIs(good_pl["is_stable"], True)
        self.assertEqual(good_pl["is_stable"], good_pl["is_stable_plateau"])

        # Exact 249 vs 250 trading-day promotion boundary on public evaluate_promotion_gate
        dec_249, r_249 = evaluate_promotion_gate(
            _good_oos_metrics(),
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.80,
            plateau_stability=good_pl,
            evaluated_trading_days=249,
            require_250_days=True,
            require_two_years=True,
        )
        self.assertEqual(dec_249, "diagnostic_only")
        self.assertIn("sample_depth_below_250_trading_days", r_249)

        dec_250, r_250 = evaluate_promotion_gate(
            _good_oos_metrics(),
            fdr_q_value=0.01,
            deflated_sharpe_prob=0.80,
            plateau_stability=good_pl,
            evaluated_trading_days=250,
            require_250_days=True,
            require_two_years=True,
        )
        self.assertEqual((dec_250, r_250), ("promote", []))

        # Verify additive alias parity across all 12 screeners & 9 families in end-to-end calibration report
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c2_g7_aliases.db")
            days = _trading_days(date(2025, 1, 2), 60)
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                k_rows = []
                i_rows = []
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    for sid in ("2330", "2317"):
                        px = round(100.0 + idx * 0.1, 2)
                        k_rows.append((di, sid, px, px + 1.0, px - 1.0, px, 3000, round(px * 0.97, 2), 0.5, 60.0, 50.0))
                        i_rows.append((di, sid, "Foreign_Investor", 2000000, 0))
                conn.executemany(
                    "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct,kd_k,kd_d) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    k_rows,
                )
                conn.executemany(
                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,?,?,?)",
                    i_rows,
                )
                conn.commit()

            rep = run_walk_forward_calibration(
                db_path,
                families=["breakout"],
                include_screeners=True,
                include_candidates=False,
                include_market_view=False,
            )
            for fam in rep["before_after"]:
                ps = fam["plateau_stability"]
                self.assertEqual(ps["neighbor_pass_rate"], ps["neighbor_pass_ratio"])
                self.assertEqual(ps["is_stable"], ps["is_stable_plateau"])
            for s_id, entry in rep["screener_calibration"].items():
                self.assertEqual(entry["evaluated_dates"], entry["evaluated_trading_days"], f"{s_id} missing alias")
                ps = entry["plateau_stability"]
                self.assertEqual(ps["neighbor_pass_rate"], ps["neighbor_pass_ratio"])
                self.assertEqual(ps["is_stable"], ps["is_stable_plateau"])
            rs = rep["screener_calibration"]["rising_storm"]
            self.assertEqual(rs["evaluated_dates"], 60)
            self.assertEqual(rs["evaluation_mode"], "split_sample")
            self.assertIsNotNone(rs["sample_depth_warning"])
            self.assertEqual(rs["promotion_decision"], "diagnostic_only")


if __name__ == "__main__":
    unittest.main()
