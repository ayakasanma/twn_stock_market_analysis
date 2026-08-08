from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.entry_signal import (
    _apply_evidence_veto_to_plan,
    build_entry_signals,
    integrate_strategy_decision,
)
from backend.services.key_branch_analyzer import scan_watchlist_build_candidates


class IntegratedDecisionTests(unittest.TestCase):
    @staticmethod
    def _entry_signal_engine():
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            for ddl in (
                "CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)",
                "CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume REAL, ma20 REAL, ma20_slope_pct REAL)",
                "CREATE TABLE stock_theme_cache (stock_id TEXT, precise_group TEXT, hot_tags TEXT)",
                "CREATE TABLE valuation_snapshot (stock_id TEXT PRIMARY KEY, tier TEXT, status TEXT)",
                "CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, buy REAL, sell REAL)",
                "CREATE TABLE etf_holdings (date TEXT, etf_id TEXT, stock_id TEXT)",
                "CREATE TABLE daily_chip (date TEXT, stock_id TEXT)",
            ):
                conn.execute(text(ddl))
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                    ('2026-08-03', '2330', 100, 1000, 104, 0.1),
                    ('2026-08-04', '2330', 105, 1000, 104, 0.1)
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_theme_cache VALUES ('2330', 'AI', '[]')"))
            conn.execute(text("INSERT INTO valuation_snapshot VALUES ('2330', '昂貴', 'ok_own_pe')"))
            conn.execute(text("INSERT INTO institutional_daily VALUES ('2026-08-04', '2330', 100000, 0)"))
            conn.execute(
                text(
                    """
                    INSERT INTO etf_holdings VALUES
                    ('2026-08-04', '0050', '2330'),
                    ('2026-08-04', '0052', '2330'),
                    ('2026-08-04', '0056', '2330')
                    """
                )
            )
        return engine

    def test_evidence_veto_clears_generic_entry_and_exit_prices(self):
        plan, exit_plan = _apply_evidence_veto_to_plan(
            {
                "buy_range": [98.0, 100.0],
                "tranches": [{"limit_price": 99.0}],
                "risk_stop": 94.0,
                "order_type": "next_session_stop_limit",
                "trigger_price": 98.0,
                "chase_cap": 100.0,
                "valid_bars": 1,
            },
            {"stop": 94.0, "targets": [110.0], "time_stop_days": 10},
            "wait_backtest_evidence",
        )

        self.assertEqual(plan["buy_range"], [])
        self.assertEqual(plan["tranches"], [])
        self.assertIsNone(plan["risk_stop"])
        self.assertIsNone(plan["order_type"])
        self.assertIsNone(plan["trigger_price"])
        self.assertIsNone(plan["chase_cap"])
        self.assertEqual(plan["valid_bars"], 0)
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
        entry = {"action": "固定規則時間切分證據不支持進場", "chase": "do_not_chase", "setup_score": 90}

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

    def test_right_side_lane_keeps_capped_chase_despite_valuation_and_long_red_flags(self):
        engine = self._entry_signal_engine()
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM institutional_daily"))
            conn.execute(text("DELETE FROM etf_holdings"))
        decision = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "execution_lane": "right_side",
            "chase": "chase_allowed",
            "entry": {"range": [105.0, 107.0], "valid_bars": 1},
            "exit": {
                "stop": 94.0,
                "targets": [],
                "time_stop_days": 20,
                "trailing_stop_pct": None,
                "policy": "time_or_emergency_stop",
            },
            "right_side": {
                "status": "actionable",
                "entry_policy": "next_session_stop_limit",
                "trigger_price": 105.0,
                "chase_cap": 107.0,
                "stop": 94.0,
                "max_position_pct": 3.0,
                "effective_position_multiplier": 0.5,
                "effective_max_position_pct": 1.5,
                "starter_pct_of_planned_position": 25,
                "suggested_initial_position_pct": 0.375,
            },
            "evidence_gate": {"actionable": True, "scope": "fixed_rule_temporal_validation"},
            "exit_alert": {"triggered": False, "status": "available"},
        }
        with Session(engine) as db, patch(
            "backend.services.entry_signal.key_branch_stocks",
            return_value=[],
        ):
            result = build_entry_signals(
                db,
                stock_ids=["2330"],
                as_of=date(2026, 8, 4),
                strategy_decisions={"2330": decision},
            )["items"][0]

        self.assertLess(result["setup_score"], 62)
        self.assertEqual(result["valuation_tier"], "昂貴")
        self.assertIn("當日長紅，避免追價", result["risk_flags"])
        self.assertEqual(result["action"], "確認後分批建倉")
        self.assertEqual(result["chase"], "chase_allowed")
        self.assertEqual(result["suggest_buy_range"], [105.0, 107.0])
        self.assertEqual(result["entry_plan"]["tranches"], [])
        self.assertEqual(result["entry_plan"]["order_type"], "next_session_stop_limit")
        self.assertEqual(result["entry_plan"]["trigger_price"], 105.0)
        self.assertEqual(result["entry_plan"]["chase_cap"], 107.0)
        self.assertEqual(result["position_plan"]["effective_max_position_pct"], 0.975)
        self.assertEqual(result["position_plan"]["suggested_initial_position_pct"], 0.244)

    def test_malformed_right_side_price_or_position_contract_fails_closed(self):
        base = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "execution_lane": "right_side",
            "chase": "chase_allowed",
            "entry": {"range": [105.0, 107.0], "valid_bars": 1},
            "exit": {"stop": 94.0, "targets": [], "time_stop_days": 20},
            "right_side": {
                "status": "actionable",
                "entry_policy": "next_session_stop_limit",
                "trigger_price": 105.0,
                "chase_cap": 107.0,
                "stop": 94.0,
                "max_position_pct": 3.0,
                "effective_position_multiplier": 0.5,
                "effective_max_position_pct": 1.5,
                "starter_pct_of_planned_position": 25,
                "suggested_initial_position_pct": 0.375,
            },
            "evidence_gate": {"actionable": True},
            "exit_alert": {"triggered": False, "status": "available"},
        }
        entry = {
            "action": "確認後分批建倉",
            "chase": "chase_allowed",
            "setup_score": 56,
            "valuation_tier": "合理",
        }
        for malformed in (
            {**base, "entry": {"range": [], "valid_bars": 1}},
            {**base, "right_side": {**base["right_side"], "stop": 106.0}, "exit": {"stop": 106.0}},
            {**base, "right_side": {**base["right_side"], "effective_position_multiplier": 2.0}},
            {**base, "exit_alert": {"triggered": False, "status": "insufficient"}},
        ):
            merged = integrate_strategy_decision(malformed, entry)
            self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
            self.assertEqual(merged["entry"]["range"], [])
            self.assertIsNone(merged["integrated"]["effective_max_position_pct"])

    def test_non_right_side_and_hard_evidence_gates_still_clear_execution_prices(self):
        engine = self._entry_signal_engine()
        base = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "execution_lane": "breakout",
            "chase": "chase_allowed",
            "entry": {"range": [105.0, 107.0], "valid_bars": 1},
            "exit": {"stop": 94.0, "targets": [115.0], "time_stop_days": 10, "policy": "bracket_trailing"},
            "evidence_gate": {"actionable": True},
            "exit_alert": {"triggered": False},
        }
        with Session(engine) as db, patch(
            "backend.services.entry_signal.key_branch_stocks",
            return_value=[{"stock_id": "2330", "key_score": 100.0, "next_day_risk": False}],
        ):
            blocked = build_entry_signals(
                db,
                stock_ids=["2330"],
                as_of=date(2026, 8, 4),
                strategy_decisions={"2330": base},
            )["items"][0]

        self.assertEqual(blocked["action"], "等待綜合條件確認")
        self.assertEqual(blocked["chase"], "do_not_chase")
        self.assertEqual(blocked["suggest_buy_range"], [])
        self.assertIsNone(blocked["suggest_stop_loss"])

        evidence_wait = {
            **base,
            "decision": "wait_backtest_evidence",
            "execution_lane": "right_side",
            "evidence_gate": {"actionable": False, "scope": "fixed_rule_temporal_validation"},
        }
        with Session(engine) as db, patch(
            "backend.services.entry_signal.key_branch_stocks",
            return_value=[{"stock_id": "2330", "key_score": 100.0, "next_day_risk": False}],
        ):
            evidence_blocked = build_entry_signals(
                db,
                stock_ids=["2330"],
                as_of=date(2026, 8, 4),
                strategy_decisions={"2330": evidence_wait},
            )["items"][0]

        self.assertEqual(evidence_blocked["action"], "固定規則時間切分證據不支持進場")
        self.assertEqual(evidence_blocked["suggest_buy_range"], [])
        self.assertIsNone(evidence_blocked["suggest_stop_loss"])


if __name__ == "__main__":
    unittest.main()
