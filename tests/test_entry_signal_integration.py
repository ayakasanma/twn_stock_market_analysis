from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.services.entry_signal import _apply_evidence_veto_to_plan, integrate_strategy_decision
from backend.services.key_branch_analyzer import scan_watchlist_build_candidates


class IntegratedDecisionTests(unittest.TestCase):
    def test_evidence_veto_clears_generic_entry_and_exit_prices(self):
        plan, exit_plan = _apply_evidence_veto_to_plan(
            {
                "buy_range": [98.0, 100.0],
                "tranches": [{"limit_price": 99.0}],
                "risk_stop": 94.0,
            },
            {"stop": 94.0, "targets": [110.0], "time_stop_days": 10},
            "wait_backtest_evidence",
        )

        self.assertEqual(plan["buy_range"], [])
        self.assertEqual(plan["tranches"], [])
        self.assertIsNone(plan["risk_stop"])
        self.assertEqual(exit_plan["targets"], [])
        self.assertIsNone(exit_plan["stop"])

    def test_wait_for_signal_clears_generic_entry_and_exit_prices(self):
        plan, exit_plan = _apply_evidence_veto_to_plan(
            {
                "buy_range": [98.0, 100.0],
                "tranches": [{"limit_price": 99.0}],
                "risk_stop": 94.0,
            },
            {"stop": 94.0, "targets": [110.0], "time_stop_days": 10},
            "wait_for_signal",
        )

        self.assertEqual(plan["buy_range"], [])
        self.assertEqual(plan["tranches"], [])
        self.assertIsNone(plan["risk_stop"])
        self.assertEqual(exit_plan["targets"], [])
        self.assertIsNone(exit_plan["time_stop_days"])

    def test_watchlist_scan_forwards_strategy_decisions(self):
        decisions = {"2330": {"stock_id": "2330", "decision": "wait_pullback"}}
        with patch(
            "backend.services.key_branch_analyzer.build_entry_signals",
            return_value={"count": 1, "items": []},
        ) as build:
            result = scan_watchlist_build_candidates(
                None,
                stock_ids=["2330"],
                strategy_decisions=decisions,
            )

        self.assertEqual(result["count"], 1)
        self.assertEqual(build.call_args.kwargs["strategy_decisions"], decisions)

    def test_technical_buy_cannot_override_integrated_wait_veto(self):
        decision = {"stock_id": "2330", "decision": "buy_on_confirmation", "chase": "chase_allowed"}
        entry = {
            "action": "等待綜合條件確認",
            "chase": "pullback_only",
            "setup_score": 58,
            "valuation_tier": "昂貴",
            "risk_flags": ["估值為昂貴"],
        }

        merged = integrate_strategy_decision(decision, entry)

        self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
        self.assertEqual(merged["integrated"]["chase"], "pullback_only")

    def test_negative_backtest_evidence_remains_a_final_wait_veto(self):
        decision = {
            "stock_id": "2330",
            "decision": "wait_backtest_evidence",
            "chase": "do_not_chase",
            "entry": {"range": [98.0, 100.0], "valid_bars": 3},
            "exit": {"stop": 94.0, "targets": [110.0], "time_stop_days": 10},
            "risk_reward": 2.0,
        }
        entry = {"action": "樣本外證據不支持進場", "chase": "do_not_chase", "setup_score": 90}

        merged = integrate_strategy_decision(decision, entry)

        self.assertEqual(merged["final_decision"], "wait_backtest_evidence")
        self.assertEqual(merged["entry"]["range"], [])
        self.assertEqual(merged["exit"]["targets"], [])
        self.assertIsNone(merged["exit"]["stop"])
        self.assertIsNone(merged["risk_reward"])

    def test_evidence_approved_pullback_keeps_conditional_price_plan(self):
        decision = {
            "stock_id": "2330",
            "decision": "wait_pullback",
            "chase": "pullback_only",
            "entry": {"range": [98.0, 100.0], "valid_bars": 3},
            "exit": {"stop": 94.0, "targets": [110.0], "time_stop_days": 10},
            "risk_reward": 2.0,
        }
        entry = {"action": "等待回檔", "chase": "pullback_only", "setup_score": 70}

        merged = integrate_strategy_decision(decision, entry)

        self.assertEqual(merged["final_decision"], "wait_pullback")
        self.assertEqual(merged["entry"]["range"], [98.0, 100.0])
        self.assertEqual(merged["exit"]["targets"], [110.0])

    def test_exit_action_is_always_the_final_veto(self):
        decision = {"stock_id": "2330", "decision": "wait_for_signal", "exit_alert": {"triggered": True}}
        entry = {"action": "避開／減碼", "chase": "do_not_chase", "setup_score": 80}

        merged = integrate_strategy_decision(decision, entry)

        self.assertEqual(merged["final_decision"], "avoid_or_reduce")


if __name__ == "__main__":
    unittest.main()
