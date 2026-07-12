from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.services.entry_signal import integrate_strategy_decision
from backend.services.key_branch_analyzer import scan_watchlist_build_candidates


class IntegratedDecisionTests(unittest.TestCase):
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

    def test_exit_action_is_always_the_final_veto(self):
        decision = {"stock_id": "2330", "decision": "wait_for_signal", "exit_alert": {"triggered": True}}
        entry = {"action": "避開／減碼", "chase": "do_not_chase", "setup_score": 80}

        merged = integrate_strategy_decision(decision, entry)

        self.assertEqual(merged["final_decision"], "avoid_or_reduce")


if __name__ == "__main__":
    unittest.main()
