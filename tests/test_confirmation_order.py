"""Tests for predeclared next-day Buy-Stop-Limit (+1% to +3%) confirmation orders."""
from __future__ import annotations

from datetime import date
import math
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend.services.entry_signal import integrate_strategy_decision
from backend.services.strategy_lab import (
    CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS,
    CONFIRMATION_ORDER_FAMILIES,
    CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS,
    CONFIRMATION_ORDER_VERSION,
    STRATEGIES,
    StrategyDefinition,
    _apply_current_chip_confirmations,
    _ceil_tw_tick,
    _floor_tw_tick,
    _managed_exit_intraday_arrays_core,
    build_confirmation_order_plan,
    evaluate_confirmation_order_families,
)


def _strategy_by_id(strategy_id: str) -> StrategyDefinition:
    return next(item for item in STRATEGIES if item.id == strategy_id)


def _synthetic_ohlcv_for_confirmation(n_bars: int = 80) -> pd.DataFrame:
    dates = pd.bdate_range("2025-01-02", periods=n_bars)
    rows = []
    for i, dt in enumerate(dates):
        base = 100.0 + i * 0.2
        rows.append(
            {
                "stock_id": "2330",
                "date": dt,
                "open": base,
                "high": base + 0.5,
                "low": base - 0.5,
                "close": base,
                "volume": 5000.0,
                "research_segment_id": 0,
                "research_discontinuity": False,
            }
        )
    return pd.DataFrame(rows)


class TwTickRoundingTests(unittest.TestCase):
    def test_official_twse_tpex_tick_brackets(self) -> None:
        # < 10: 0.01
        self.assertEqual(_ceil_tw_tick(9.123), 9.13)
        self.assertEqual(_floor_tw_tick(9.129), 9.12)
        # 10..50: 0.05
        self.assertEqual(_ceil_tw_tick(25.01), 25.05)
        self.assertEqual(_floor_tw_tick(25.09), 25.05)
        # 50..100: 0.10
        self.assertEqual(_ceil_tw_tick(80.81), 80.90)
        self.assertEqual(_floor_tw_tick(82.49), 82.40)
        # 100..500: 0.50
        self.assertEqual(_ceil_tw_tick(101.01), 101.50)
        self.assertEqual(_floor_tw_tick(103.49), 103.00)
        # 500..1000: 1.00
        self.assertEqual(_ceil_tw_tick(606.01), 607.00)
        self.assertEqual(_floor_tw_tick(618.99), 618.00)
        # >= 1000: 5.00
        self.assertEqual(_ceil_tw_tick(1010.01), 1015.00)
        self.assertEqual(_floor_tw_tick(1034.99), 1030.00)
        # Exact ticks stay unchanged
        self.assertEqual(_ceil_tw_tick(101.0), 101.0)
        self.assertEqual(_floor_tw_tick(103.0), 103.0)
        # Invalid inputs return None
        self.assertIsNone(_ceil_tw_tick(0.0))
        self.assertIsNone(_floor_tw_tick(-5.0))
        self.assertIsNone(_ceil_tw_tick(float("nan")))


class ConservativeIntradayExitTests(unittest.TestCase):
    def test_intraday_fill_bar_checks_stop_but_never_credits_same_bar_target(self) -> None:
        bracket_def = _strategy_by_id("ma20_pullback_base")  # stop 5%, target 8%
        # Fill at 100.0 intraday on bar 0:
        # Bar 0 has high=115 (above +8% target=108) and low=97 (above -5% stop=95).
        # Conservative intraday exit MUST NOT claim same-bar target on bar 0!
        opens = [99.0, 100.5, 101.0]
        highs = [115.0, 102.0, 103.0]
        lows = [97.0, 99.0, 100.0]
        closes = [101.0, 101.0, 102.0]
        dates = ["2025-02-03", "2025-02-04", "2025-02-05"]
        exit_p, exit_d, reason, mfe, _, h_bars = _managed_exit_intraday_arrays_core(
            opens, highs, lows, closes, dates, 0, 3, 100.0, bracket_def, intraday_fill=True
        )
        self.assertEqual(reason, "time_stop")
        self.assertEqual(exit_p, 102.0)
        self.assertEqual(exit_d, "2025-02-05")
        self.assertEqual(h_bars, 3)
        self.assertLess(mfe, 5.0)  # bar 0 high=115 was NOT credited

        # Now bar 0 drops to low=94 (below 95 stop): MUST stop out on fill bar!
        lows_stop = [94.0, 102.0, 103.0]
        exit_p2, exit_d2, reason2, _, _, h_bars2 = _managed_exit_intraday_arrays_core(
            opens, highs, lows_stop, closes, dates, 0, 3, 100.0, bracket_def, intraday_fill=True
        )
        self.assertEqual(reason2, "risk_stop_fill_bar")
        self.assertAlmostEqual(exit_p2, 95.0, places=6)
        self.assertEqual(exit_d2, "2025-02-03")
        self.assertEqual(h_bars2, 1)


class ConfirmationOrderEvaluationTests(unittest.TestCase):
    def test_fill_modes_strict_queue_and_slip30_friction(self) -> None:
        df = _synthetic_ohlcv_for_confirmation(n_bars=120)
        # Signal bar 0: close=100.0 -> trigger=101.0, cap=103.0
        # Case 1 (bar 0 -> bar 1): open=101.5 (between 101 and 103) => open_fill at 101.5
        df.loc[0, "close"] = 100.0
        df.loc[1, ["open", "high", "low", "close"]] = [101.5, 104.0, 101.0, 103.5]

        # Case 2 (bar 25 -> bar 26): close=100.0 -> open=100.0, high=101.5 > 101.0 => intraday_stop at 101.0
        df.loc[25, "close"] = 100.0
        df.loc[26, ["open", "high", "low", "close"]] = [100.0, 101.5, 99.5, 101.0]

        # Case 3 (bar 50 -> bar 51): close=100.0 -> open=104.0 > 103.0, low=102.5 < 103.0 => intraday_cap_limit at 103.0
        df.loc[50, "close"] = 100.0
        df.loc[51, ["open", "high", "low", "close"]] = [104.0, 105.0, 102.5, 104.5]

        # Case 4 (bar 75 -> bar 76): close=100.0 -> open=104.0 > 103.0, low=103.0 (exact touch, NOT < 103.0) => UNFILLED!
        df.loc[75, "close"] = 100.0
        df.loc[76, ["open", "high", "low", "close"]] = [104.0, 106.0, 103.0, 105.0]

        # Case 5 (bar 96 -> bar 97): close=100.0 -> weak day open=99.0, high=100.5 <= 101.0 => UNFILLED!
        df.loc[96, "close"] = 100.0
        df.loc[97, ["open", "high", "low", "close"]] = [99.0, 100.5, 97.0, 97.5]

        mask = pd.Series(False, index=df.index)
        mask.loc[[0, 25, 50, 75, 96]] = True

        family_payloads = {
            "annual_high_proximity": {
                "family": "annual_high_proximity",
                "direction": "long",
                "selections": [
                    {"test_year": 2025, "selected_strategy_id": "annual_high_proximity_base"}
                ],
            }
        }
        res = evaluate_confirmation_order_families(
            df,
            {"annual_high_proximity_base": mask},
            family_payloads,
            "2025-01-01",
        )
        ahp = res["annual_high_proximity"]
        stats = ahp["execution_stats"]
        self.assertEqual(ahp["version"], CONFIRMATION_ORDER_VERSION)
        self.assertEqual(stats["total_signals"], 5)
        self.assertEqual(stats["filled_signals"], 3)
        self.assertEqual(stats["unfilled_signals"], 2)
        self.assertAlmostEqual(stats["fill_rate_pct"], 60.0, places=2)
        self.assertAlmostEqual(stats["open_fill_share_pct"], 33.3, places=1)
        self.assertAlmostEqual(stats["intraday_stop_share_pct"], 33.3, places=1)
        self.assertAlmostEqual(stats["intraday_cap_limit_share_pct"], 33.3, places=1)
        self.assertEqual(ahp["metrics"]["sample_count"], 3)
        # Sample count < 30 must fail closed on evidence gate
        self.assertFalse(ahp["evidence_gate"]["actionable"])
        self.assertEqual(ahp["status"], "insufficient")
        # 30 bps stress return must be strictly lower than 15 bps standard return
        self.assertGreater(
            ahp["metrics"]["avg_return_pct"],
            stats["slip30_avg_return_pct"],
        )


class ConfirmationOrderPlanAndVetoTests(unittest.TestCase):
    def _passing_family_conf(self, family: str = "annual_high_proximity") -> dict:
        return {
            "order_type": "buy_stop_limit",
            "version": CONFIRMATION_ORDER_VERSION,
            "family": family,
            "status": "ready",
            "evidence_gate": {"actionable": True, "status": "pass", "sample_count": 200},
            "metrics": {
                "sample_count": 200,
                "avg_return_pct": 1.07,
                "profit_factor": 1.19,
                "daily_t_stat": 3.59,
                "sleeve_max_drawdown_pct": -28.0,
            },
            "robustness": {"cost_stress_pass": True},
            "execution_stats": {
                "fill_rate_pct": 62.3,
                "ev_per_signal_pct": 0.669,
                "missed_signals_open_avg_pct": -0.35,
                "slip30_avg_return_pct": 0.92,
            },
        }

    def test_build_plan_enforces_family_freshness_and_dual_gates(self) -> None:
        ahp_def = _strategy_by_id("annual_high_proximity_base")
        pm_def = _strategy_by_id("persistent_momentum_regime_hold20")
        pass_gate = {"actionable": True, "status": "pass"}
        fail_gate = {"actionable": False, "status": "fail"}
        conf = self._passing_family_conf("annual_high_proximity")

        plan = build_confirmation_order_plan(
            close=100.0,
            definition=ahp_def,
            family_confirmation=conf,
            parent_evidence_gate=pass_gate,
            signal_age_bars=0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan["trigger_price"], 101.0)
        self.assertEqual(plan["limit_cap_price"], 103.0)
        self.assertEqual(plan["price_range"], [101.0, 103.0])
        self.assertEqual(plan["valid_sessions"], 1)
        self.assertEqual(plan["stop_pct"], 12.0)
        # 101 * 0.88 = 88.88 -> floor 0.1 tick = 88.8; 103 * 0.88 = 90.64 -> floor 0.1 tick = 90.6
        self.assertEqual(plan["stop_price_at_trigger"], 88.8)
        self.assertEqual(plan["stop_price_at_cap"], 90.6)
        self.assertEqual(plan["buy_slippage_bps_assumed"], CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS)

        # Non-predeclared family (e.g. persistent_momentum) must return None
        self.assertNotIn("persistent_momentum", CONFIRMATION_ORDER_FAMILIES)
        self.assertIsNone(
            build_confirmation_order_plan(
                close=100.0,
                definition=pm_def,
                family_confirmation=self._passing_family_conf("persistent_momentum"),
                parent_evidence_gate=pass_gate,
                signal_age_bars=0,
            )
        )
        # Non-fresh signal (age > 0) must return None
        self.assertIsNone(
            build_confirmation_order_plan(
                close=100.0,
                definition=ahp_def,
                family_confirmation=conf,
                parent_evidence_gate=pass_gate,
                signal_age_bars=1,
            )
        )
        # Failed parent gate or failed confirmation gate must return None
        self.assertIsNone(
            build_confirmation_order_plan(
                close=100.0,
                definition=ahp_def,
                family_confirmation=conf,
                parent_evidence_gate=fail_gate,
                signal_age_bars=0,
            )
        )
        conf_failed = {**conf, "evidence_gate": fail_gate}
        self.assertIsNone(
            build_confirmation_order_plan(
                close=100.0,
                definition=ahp_def,
                family_confirmation=conf_failed,
                parent_evidence_gate=pass_gate,
                signal_age_bars=0,
            )
        )

    def test_chip_veto_exit_alert_and_integrated_veto_clear_confirmation_order(self) -> None:
        ahp_def = _strategy_by_id("annual_high_proximity_base")
        plan = build_confirmation_order_plan(
            close=100.0,
            definition=ahp_def,
            family_confirmation=self._passing_family_conf(),
            parent_evidence_gate={"actionable": True, "status": "pass"},
            signal_age_bars=0,
        )
        self.assertIsNotNone(plan)
        base_item = {
            "stock_id": "2330",
            "decision": "wait_entry_open",
            "final_decision": "wait_entry_open",
            "chase": "do_not_chase",
            "is_active_signal": True,
            "evidence_gate": {"actionable": True},
            "confirmation_order": dict(plan),
        }

        # 1) Chip failure clears confirmation_order
        with patch(
            "backend.services.strategy_lab.bulk_branch_nets",
            return_value={"2330": {5: -500.0, "main_5d_vol_pct": -2.0}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_institutional_5d_net", return_value={}
        ):
            chip_vetoed = _apply_current_chip_confirmations(None, date(2026, 12, 24), [base_item])[0]
        self.assertEqual(chip_vetoed["final_decision"], "wait_chip_confirmation")
        self.assertIsNone(chip_vetoed["confirmation_order"])

        # 2) Exit alert clears confirmation_order even if capital flow was positive
        with patch(
            "backend.services.strategy_lab.bulk_branch_nets",
            return_value={"2330": {5: -300.0, "main_5d_vol_pct": -2.5}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": -80.0, "trust_2d_vol_pct": -1.8, "is_fresh": True}},
        ), patch(
            "backend.services.strategy_lab.bulk_institutional_5d_net",
            return_value={"2330": {"inst_5d_net_lots": 500.0, "inst_5d_vol_pct": 1.2, "is_fresh": True}},
        ):
            exit_vetoed = _apply_current_chip_confirmations(None, date(2026, 12, 24), [base_item])[0]
        self.assertEqual(exit_vetoed["final_decision"], "avoid_or_reduce")
        self.assertIsNone(exit_vetoed["confirmation_order"])

        # 3) Integrated overlay: expensive valuation or setup_score < 62 clears confirmation_order
        expensive = integrate_strategy_decision(
            base_item,
            {"action": "觀望／等待", "valuation_tier": "昂貴", "setup_score": 70.0, "chase": "do_not_chase"},
        )
        self.assertEqual(expensive["final_decision"], "wait_entry_open")
        self.assertIsNone(expensive["confirmation_order"])

        low_score = integrate_strategy_decision(
            base_item,
            {"action": "觀望／等待", "valuation_tier": "合理", "setup_score": 55.0, "chase": "do_not_chase"},
        )
        self.assertEqual(low_score["final_decision"], "wait_entry_open")
        self.assertIsNone(low_score["confirmation_order"])

        # 4) Integrated overlay: healthy valuation & setup_score >= 62 preserves confirmation_order
        healthy = integrate_strategy_decision(
            base_item,
            {"action": "確認後分批建倉", "valuation_tier": "合理", "setup_score": 72.0, "chase": "chase_allowed"},
        )
        self.assertEqual(healthy["final_decision"], "wait_entry_open")
        self.assertIsNotNone(healthy["confirmation_order"])
        self.assertEqual(healthy["confirmation_order"]["trigger_price"], 101.0)


if __name__ == "__main__":
    unittest.main()
