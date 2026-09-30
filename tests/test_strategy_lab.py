from __future__ import annotations

import math
import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.strategy_lab import (
    ROUND_TRIP_COST_PCT,
    SLIPPAGE_BPS_PER_SIDE,
    STRATEGIES,
    _managed_exit,
    _net_long_return,
    _apply_current_chip_confirmations,
    _current_signal_rows,
    _decision_definitions,
    _family_evidence_gate,
    _entry_fill,
    _market_view,
    _right_side_radar,
    _right_side_execution_plan,
    _round_tw_stock_price,
    _with_theme_opportunity,
    _stock_decision_rows,
    build_kline_features,
    evaluate_strategy_records,
    get_strategy_lab_snapshot,
    strategy_masks,
    summarize_trades,
    walk_forward_family,
    wilson_interval,
)


def _raw_kline(days: int = 340, *, start: str = "2024-01-02") -> pd.DataFrame:
    dates = pd.bdate_range(start, periods=days)
    rows = []
    for stock_no, stock_id in enumerate(("2330", "2317")):
        for idx, trade_date in enumerate(dates):
            close = 100.0 + stock_no * 12.0 + idx * 0.035 + math.sin(idx / 9.0)
            rows.append(
                {
                    "stock_id": stock_id,
                    "date": trade_date,
                    "open": close - 0.2,
                    "high": close + 0.8,
                    "low": close - 0.9,
                    "close": close,
                    "volume": 800 + (idx % 11) * 37,
                }
            )
    return pd.DataFrame(rows)


def _trade_rows(strategy_id: str, family: str, year: int, values: list[float]) -> list[dict]:
    rows = []
    for idx, value in enumerate(values):
        exit_day = date(year, 1, 1) + timedelta(days=idx)
        rows.append(
            {
                "strategy_id": strategy_id,
                "family": family,
                "stock_id": f"{1000 + idx:04d}",
                "year": year,
                "exit_date": exit_day.isoformat(),
                "return_pct": value,
                "mfe_pct": max(value, 0.0) + 1.0,
                "mae_pct": min(value, 0.0) - 1.0,
            }
        )
    return rows


class StrategyPointInTimeTests(unittest.TestCase):
    def test_public_research_families_are_registered_and_masked(self):
        expected_families = {"persistent_momentum", "signed_volume_continuation"}
        expected_variants = {
            "persistent_momentum_base",
            "persistent_momentum_regime",
            "persistent_momentum_hold20",
            "signed_volume_base",
            "signed_volume_confirmed",
            "signed_volume_hold20",
            "breakout_hold20",
            "floor_reversal_hold20",
        }

        self.assertTrue(expected_families.issubset({item.family for item in STRATEGIES}))
        features, _ = build_kline_features(_raw_kline(days=340))
        masks = strategy_masks(features)
        self.assertTrue(expected_variants.issubset(masks))
        for strategy_id in expected_variants:
            self.assertTrue(masks[strategy_id].index.equals(features.index))

    def test_walk_forward_evidence_veto_blocks_negative_expectancy_signal(self):
        trade_date = pd.Timestamp("2026-07-10")
        features = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": trade_date,
                    "close": 100.0,
                    "ma20": 98.0,
                    "atr14": 2.0,
                    "ma20_gap_pct": 2.04,
                    "day_return_pct": 1.0,
                    "prior60_high": 99.0,
                    "volume_ratio": 1.8,
                    "regime": "bull_normal_vol",
                }
            ]
        )
        masks = {definition.id: pd.Series(False, index=features.index) for definition in STRATEGIES}
        masks["breakout_no_chase"].iloc[0] = True
        trades = pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"])
        family_payloads = {
            "breakout": {
                "direction": "long",
                "status": "ready",
                "selections": [{"test_year": 2025, "selected_strategy_id": "breakout_no_chase"}],
                "metrics": {
                    "status": "ready",
                    "sample_count": 120,
                    "avg_return_pct": -0.4,
                    "profit_factor": 0.8,
                    "win_rate_pct": 48.0,
                },
            }
        }

        rows = _current_signal_rows(features, masks, trades, family_payloads, {"2330": "台積電"})

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["technical_decision"], "buy_on_confirmation")
        self.assertEqual(rows[0]["decision"], "wait_backtest_evidence")
        self.assertEqual(rows[0]["entry"]["range"], [])
        self.assertFalse(rows[0]["evidence_gate"]["actionable"])
        self.assertIn(rows[0]["market_view"]["stance"], {"bullish", "bearish"})

    def test_market_view_is_directional_and_missing_coverage_is_not_scored_as_zero(self):
        features, _ = build_kline_features(_raw_kline(days=80))
        stock = features[features["stock_id"] == "2330"]

        view = _market_view(stock)

        self.assertIn(view["stance"], {"bullish", "bearish"})
        self.assertGreaterEqual(view["score"], -100.0)
        self.assertLessEqual(view["score"], 100.0)
        self.assertEqual(view["coverage_ratio"], 0.5)
        self.assertEqual({driver["id"] for driver in view["drivers"]}, {"trend", "signed_volume"})
        self.assertEqual(
            set(view["missing_factors"]),
            {"cross_section_relative_strength", "industry_relative_strength", "chip", "valuation", "theme_opportunity"},
        )
        self.assertIn("not_probability", view["note"])

    def test_unrealized_theme_is_a_small_opportunity_tilt_not_trade_permission(self):
        features, _ = build_kline_features(_raw_kline(days=80))
        stock = features[features["stock_id"] == "2330"]
        base = _market_view(stock)

        view = _with_theme_opportunity(
            base,
            [
                {
                    "name": "TGV 玻璃基板",
                    "status": "qualification_and_ramp_watch",
                    "confidence": 0.8,
                }
            ],
        )

        driver = next(item for item in view["drivers"] if item["id"] == "theme_opportunity")
        self.assertGreater(driver["score"], 0)
        self.assertEqual(view["coverage_ratio"], 0.6)
        self.assertIn("not realized revenue", view["theme_policy"])

    def test_market_view_tie_breaker_is_deterministic_without_factor_history(self):
        view = _market_view(
            pd.DataFrame(
                [
                    {
                        "date": "2026-07-10",
                        "open": 99.0,
                        "close": 100.0,
                        "volume": 1000,
                    }
                ]
            )
        )

        self.assertEqual(view["stance"], "bullish")
        self.assertEqual(view["score"], 0.0)
        self.assertEqual(view["confidence"], "low")
        self.assertEqual(view["coverage_ratio"], 0.0)
        self.assertEqual(view["tie_breaker"]["used"], "intraday_return_pct")

    def test_market_view_exposes_cross_section_relative_strength_and_bias_band(self):
        features, _ = build_kline_features(_raw_kline(days=180))
        stock = features[features["stock_id"] == "2330"]

        view = _market_view(stock)

        relative = next(
            driver
            for driver in view["drivers"]
            if driver["id"] == "cross_section_relative_strength"
        )
        self.assertGreaterEqual(relative["percentile"], 0.0)
        self.assertLessEqual(relative["percentile"], 1.0)
        self.assertEqual(relative["relative_leader"], relative["percentile"] >= 0.80)
        self.assertIn(
            view["bias_band"],
            {
                "strong_bullish",
                "bullish",
                "weak_bullish",
                "neutral",
                "weak_bearish",
                "bearish",
                "strong_bearish",
            },
        )
        self.assertNotIn("cross_section_relative_strength", view["missing_factors"])

    def test_positive_walk_forward_expectancy_can_pass_evidence_gate(self):
        gate = _family_evidence_gate(
            {
                "status": "ready",
                "metrics": {
                    "status": "ready",
                    "sample_count": 80,
                    "avg_return_pct": 0.6,
                    "profit_factor": 1.2,
                    "win_rate_pct": 52.0,
                },
            },
            "long",
        )
        self.assertTrue(gate["actionable"])
        self.assertEqual(gate["status"], "pass")

    def test_current_decision_uses_latest_walk_forward_selected_variant(self):
        selected = _decision_definitions(
            {
                "breakout": {
                    "selections": [
                        {"test_year": 2024, "selected_strategy_id": "breakout_no_chase"},
                        {"test_year": 2025, "selected_strategy_id": "breakout_base"},
                    ]
                }
            }
        )
        self.assertEqual(selected["breakout"].id, "breakout_base")

    def test_actionable_hold20_signal_exposes_time_and_emergency_stop_only(self):
        features, _ = build_kline_features(_raw_kline())
        masks = {
            definition.id: pd.Series(False, index=features.index)
            for definition in STRATEGIES
        }
        latest_idx = features[features["stock_id"] == "2330"].index[-1]
        masks["persistent_momentum_hold20"].loc[latest_idx] = True
        family_payloads = {
            "persistent_momentum": {
                "direction": "long",
                "status": "ready",
                "selections": [
                    {
                        "test_year": 2025,
                        "selected_strategy_id": "persistent_momentum_hold20",
                    }
                ],
                "metrics": {
                    "status": "ready",
                    "sample_count": 80,
                    "avg_return_pct": 0.8,
                    "profit_factor": 1.2,
                    "win_rate_pct": 52.0,
                },
            }
        }

        row = _current_signal_rows(
            features,
            masks,
            pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
            family_payloads,
            {"2330": "台積電"},
        )[0]

        self.assertTrue(row["evidence_gate"]["actionable"])
        self.assertEqual(row["exit"]["policy"], "time_or_emergency_stop")
        self.assertEqual(row["exit"]["time_stop_days"], 20)
        self.assertIsNotNone(row["exit"]["stop"])
        self.assertEqual(row["exit"]["targets"], [])
        self.assertIsNone(row["exit"]["trailing_stop_pct"])
        self.assertIsNone(row["risk_reward"])

    def test_actionable_avoid_signal_exposes_only_fixed_avoidance_horizon(self):
        features, _ = build_kline_features(_raw_kline())
        masks = {
            definition.id: pd.Series(False, index=features.index)
            for definition in STRATEGIES
        }
        latest_idx = features[features["stock_id"] == "2330"].index[-1]
        masks["distribution_warning_confirmed"].loc[latest_idx] = True
        family_payloads = {
            "distribution_warning": {
                "direction": "avoid",
                "status": "ready",
                "selections": [
                    {
                        "test_year": 2025,
                        "selected_strategy_id": "distribution_warning_confirmed",
                    }
                ],
                "metrics": {
                    "status": "ready",
                    "sample_count": 80,
                    "avg_return_pct": 0.8,
                    "profit_factor": 1.2,
                    "win_rate_pct": 52.0,
                },
            }
        }

        row = _current_signal_rows(
            features,
            masks,
            pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
            family_payloads,
            {"2330": "台積電"},
        )[0]

        self.assertEqual(row["decision"], "avoid_or_reduce")
        self.assertEqual(row["exit"]["policy"], "avoidance_horizon")
        self.assertEqual(row["exit"]["time_stop_days"], 5)
        self.assertIsNone(row["exit"]["stop"])
        self.assertEqual(row["exit"]["targets"], [])
        self.assertIsNone(row["exit"]["trailing_stop_pct"])
        self.assertIsNone(row["risk_reward"])

    def test_zero_volume_placeholders_are_excluded_from_features(self):
        raw = _raw_kline(days=80)
        raw.loc[raw.index[25], "volume"] = 0

        features, _ = build_kline_features(raw)

        self.assertEqual(len(features), len(raw) - 1)
        self.assertTrue((features["volume"] > 0).all())
        self.assertEqual(features["close"].dtype, raw["close"].dtype)
        self.assertEqual(str(features["ma20"].dtype), "float32")
        self.assertEqual(str(features["ret20_pct"].dtype), "float32")

    def test_price_session_discontinuity_is_segmented_out_of_returns_and_market_breadth(self):
        normal_dates = pd.bdate_range(end="2026-07-13", periods=90)
        rows = [
            {
                "stock_id": "2330",
                "date": trade_date,
                "open": 99.8 + idx * 0.1,
                "high": 100.8 + idx * 0.1,
                "low": 99.2 + idx * 0.1,
                "close": 100.0 + idx * 0.1,
                "volume": 1000,
            }
            for idx, trade_date in enumerate(normal_dates)
        ]
        pre_gap_dates = pd.bdate_range(end="2026-04-02", periods=45)
        rows.extend(
            {
                "stock_id": "1589",
                "date": trade_date,
                "open": 4.64 + idx * 0.02,
                "high": 4.72 + idx * 0.02,
                "low": 4.60 + idx * 0.02,
                "close": 4.66 + idx * 0.02,
                "volume": 800,
            }
            for idx, trade_date in enumerate(pre_gap_dates)
        )
        rows.append(
            {
                "stock_id": "1589",
                "date": pd.Timestamp("2026-06-23"),
                "open": 67.0,
                "high": 68.0,
                "low": 66.0,
                "close": 67.4,
                "volume": 900,
            }
        )

        features, market = build_kline_features(
            pd.DataFrame(rows),
            as_of=date(2026, 7, 13),
        )
        stock = features[features["stock_id"] == "1589"].sort_values("date")
        boundary = stock.iloc[-1]

        # Raw chart OHLC stays intact while research calculations restart.
        self.assertEqual(boundary["close"], 67.4)
        self.assertEqual(boundary["open"], 67.0)
        self.assertTrue(bool(boundary["research_discontinuity"]))
        self.assertEqual(int(boundary["research_gap_calendar_days"]), 82)
        self.assertAlmostEqual(boundary["research_raw_return_pct"], 1116.6065, places=3)
        for column in ("day_return_pct", "ret5_pct", "ret20_pct", "ma20"):
            self.assertTrue(pd.isna(boundary[column]), column)

        breadth = market[market["date"] == pd.Timestamp("2026-06-23")].iloc[0]
        self.assertEqual(int(breadth["stock_count"]), 1)

        view = _market_view(stock)
        self.assertIn(view["stance"], {"bullish", "bearish"})
        self.assertEqual(view["confidence"], "low")
        self.assertEqual(view["quality_status"], "quarantined")
        self.assertEqual(view["tie_breaker"]["used"], "data_quality_fail_safe")
        self.assertEqual(
            set(view["quality"]["reason_codes"]),
            {
                "stale_latest_bar",
                "post_discontinuity_history_insufficient",
                "price_or_session_discontinuity",
            },
        )
        quality_driver = next(item for item in view["drivers"] if item["id"] == "data_quality")
        self.assertAlmostEqual(quality_driver["last_discontinuity"]["raw_return_pct"], 1116.61)

        themed = _with_theme_opportunity(
            view,
            [{"name": "未實現題材", "status": "market_narrative_watch", "confidence": 1.0}],
        )
        self.assertEqual(themed["stance"], view["stance"])
        self.assertEqual(themed["score"], view["score"])
        self.assertEqual(themed["coverage_ratio"], view["coverage_ratio"])
        self.assertEqual(themed["confidence"], "low")
        theme_driver = next(item for item in themed["drivers"] if item["id"] == "theme_opportunity")
        self.assertEqual(theme_driver["weight"], 0.0)
        self.assertEqual(theme_driver["note"], "suppressed_by_data_quality_quarantine")

    def test_stale_stock_keeps_low_confidence_view_but_emits_no_current_signal_or_prices(self):
        rows = []
        for stock_id, last_date in (("1591", "2026-06-10"), ("4804", "2026-04-13")):
            dates = pd.bdate_range(end=last_date, periods=80)
            rows.extend(
                {
                    "stock_id": stock_id,
                    "date": trade_date,
                    "open": 49.8 + idx * 0.05,
                    "high": 50.8 + idx * 0.05,
                    "low": 49.2 + idx * 0.05,
                    "close": 50.0 + idx * 0.05,
                    "volume": 1000,
                }
                for idx, trade_date in enumerate(dates)
            )
        raw = pd.DataFrame(rows)
        features, _ = build_kline_features(raw, as_of=date(2026, 7, 13))
        masks = {definition.id: pd.Series(False, index=features.index) for definition in STRATEGIES}
        for _, group in features.groupby("stock_id"):
            masks["breakout_no_chase"].loc[group.index[-1]] = True
        trades = pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"])
        families = {
            family: {"metrics": summarize_trades(pd.DataFrame())}
            for family in {item.family for item in STRATEGIES}
        }

        names = {"1591": "駿吉-KY", "4804": "大略-KY"}
        current = _current_signal_rows(features, masks, trades, families, names)
        decisions = _stock_decision_rows(features, current, trades, families, names)

        self.assertEqual(current, [])
        self.assertEqual(len(decisions), 2)
        expected_lags = {"1591": 33, "4804": 91}
        for decision in decisions:
            self.assertEqual(decision["decision"], "wait_for_signal")
            self.assertFalse(decision["is_active_signal"])
            self.assertEqual(decision["entry"]["range"], [])
            self.assertIsNone(decision["exit"]["stop"])
            self.assertEqual(decision["exit"]["targets"], [])
            self.assertEqual(decision["technical"], {
                "ma20": None,
                "ma20_gap_pct": None,
                "volume_ratio": None,
                "day_return_pct": None,
            })
            self.assertIn(decision["market_view"]["stance"], {"bullish", "bearish"})
            self.assertEqual(decision["market_view"]["confidence"], "low")
            self.assertIn("stale_latest_bar", decision["research_quality"]["reason_codes"])
            self.assertEqual(
                decision["research_quality"]["latest_bar_lag_days"],
                expected_lags[decision["stock_id"]],
            )

    def test_backtest_label_crossing_research_discontinuity_is_quarantined(self):
        dates = pd.bdate_range("2025-01-02", periods=25)
        features = pd.DataFrame(
            {
                "stock_id": ["1589"] * len(dates),
                "date": dates,
                "open": [100.0] * len(dates),
                "high": [101.0] * len(dates),
                "low": [99.0] * len(dates),
                "close": [100.0] * len(dates),
                "volume": [1000] * len(dates),
                "regime": ["range_normal_vol"] * len(dates),
                "research_segment_id": [0] * 10 + [1] * 15,
                "research_discontinuity": [False] * 10 + [True] + [False] * 14,
            }
        )
        masks = {definition.id: pd.Series(False, index=features.index) for definition in STRATEGIES}
        masks["breakout_base"].iloc[0] = True

        with patch("backend.services.strategy_lab.strategy_masks", return_value=masks):
            trades, skipped = evaluate_strategy_records(features)

        self.assertTrue(trades.empty)
        self.assertEqual(skipped["research_quality_quarantine"], 1)

    def test_recent_chip_overlay_requires_all_three_entry_confirmations(self):
        base = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "chase": "chase_allowed",
        }
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: 120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": -15}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"2330": {"delta": -20}},
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": 50.0}},
        ):
            passed = _apply_current_chip_confirmations(None, date(2026, 7, 10), [base])[0]
        self.assertEqual(passed["decision"], "buy_on_confirmation")
        self.assertEqual(passed["chip_confirmation"]["status"], "pass")

        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": -15}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"2330": {"delta": -20}},
        ), patch("backend.services.strategy_lab.bulk_trust_metrics", return_value={}):
            waiting = _apply_current_chip_confirmations(None, date(2026, 7, 10), [base])[0]
        self.assertEqual(waiting["decision"], "wait_chip_confirmation")
        self.assertEqual(waiting["chase"], "do_not_chase")
        self.assertEqual(waiting["chip_confirmation"]["available_count"], 2)
        self.assertEqual(waiting["entry"]["range"], [])
        self.assertEqual(waiting["exit"]["targets"], [])
        self.assertIsNone(waiting["exit"]["stop"])

    def test_right_side_chip_confirmation_allows_reduced_starter_when_main_buy_and_one_tdcc_pass(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("2330", 10_000.0)]
        base = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "technical_decision": "buy_on_confirmation",
            "execution_lane": "right_side",
            "chase": "chase_allowed",
            "entry": {"range": [100.0, 102.0], "valid_bars": 1},
            "exit": {"stop": 90.0, "targets": [], "time_stop_days": 20, "policy": "time_or_emergency_stop"},
            "right_side": {
                "status": "technical_ready",
                "market_regime_multiplier": 0.35,
                "starter_pct_of_planned_position": 25,
                "max_position_pct": 3.0,
            },
            "market_view": {"score": 30.0, "quality_status": "usable", "drivers": [], "missing_factors": ["chip"]},
        }
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: 120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": -15}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"2330": {"delta": 20}},
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": 10.0, "ratio_2d_pct": 0.1}},
        ):
            result = _apply_current_chip_confirmations(db, date(2026, 7, 10), [base])[0]

        self.assertEqual(result["decision"], "buy_on_confirmation")
        self.assertEqual(result["chip_confirmation"]["status"], "conditional_pass")
        self.assertEqual(result["right_side"]["status"], "conditional")
        self.assertEqual(result["right_side"]["position_multiplier"], 0.175)
        self.assertEqual(result["right_side"]["effective_max_position_pct"], 0.525)
        self.assertEqual(result["right_side"]["suggested_initial_position_pct"], 0.131)

    def test_right_side_candidate_blocks_when_material_exit_inputs_are_incomplete(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("2330", 10_000.0)]
        candidate = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "technical_decision": "buy_on_confirmation",
            "chase": "chase_allowed",
            "execution_lane": "right_side",
            "entry": {"range": [100.0, 102.0], "valid_bars": 1},
            "exit": {"stop": 90.0, "targets": [], "time_stop_days": 20},
            "right_side": {
                "status": "technical_ready",
                "market_regime_multiplier": 0.35,
                "starter_pct_of_planned_position": 25,
                "max_position_pct": 3.0,
            },
        }
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: 120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": -15}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"2330": {"delta": -20}},
        ), patch("backend.services.strategy_lab.bulk_trust_metrics", return_value={}):
            result = _apply_current_chip_confirmations(db, date(2026, 7, 10), [candidate])[0]

        self.assertEqual(result["exit_alert"]["status"], "insufficient")
        self.assertIn("material_exit_inputs_incomplete", result["exit_alert"]["reason_codes"])
        self.assertEqual(result["right_side"]["status"], "blocked_exit_data")
        self.assertEqual(result["decision"], "wait_chip_confirmation")
        self.assertEqual(result["chase"], "do_not_chase")
        self.assertEqual(result["entry"]["range"], [])
        self.assertEqual(result["entry"]["valid_bars"], 0)
        self.assertIsNone(result["exit"]["stop"])

    def test_right_side_radar_does_not_count_watch_only_variant_as_confluence(self):
        signals = [
            {
                "stock_id": "2006",
                "family": "signed_volume_continuation",
                "strategy_id": "signed_volume_right_side",
                "decision": "buy_on_confirmation",
                "chase": "chase_allowed",
                "execution_lane": "right_side",
                "right_side": {
                    "status": "experimental_pilot",
                    "recommendation_score": 85,
                },
            },
            {
                "stock_id": "2006",
                "family": "breakout",
                "strategy_id": "breakout_right_side",
                "decision": "wait_right_side_confirmation",
                "chase": "do_not_chase",
                "execution_lane": "confirmation",
                "right_side": {"status": "watch", "recommendation_score": 85},
            },
        ]

        summary, candidates = _right_side_radar(signals)

        self.assertEqual(summary["candidate_count"], 1)
        self.assertEqual(summary["experimental_pilot_count"], 1)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["qualified_count"], 1)
        self.assertEqual(candidate["confluence_count"], 1)
        self.assertEqual(candidate["confluence_families"], ["signed_volume_continuation"])
        self.assertEqual(candidate["confluence_strategies"], ["signed_volume_right_side"])
        self.assertEqual(candidate["observed_count"], 2)
        self.assertEqual(candidate["observed_families"], ["breakout", "signed_volume_continuation"])
        self.assertEqual(
            candidate["observed_strategies"],
            ["breakout_right_side", "signed_volume_right_side"],
        )

    def test_recent_main_and_trust_selling_sets_exit_alert(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("2330", 10_000.0)]
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: -120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch("backend.services.strategy_lab.bulk_custodian_change", return_value={}), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": -30.0, "ratio_2d_pct": -0.5}},
        ):
            result = _apply_current_chip_confirmations(
                db,
                date(2026, 7, 10),
                [{"stock_id": "2330", "decision": "wait_for_signal", "chase": "do_not_chase"}],
            )[0]
        self.assertTrue(result["exit_alert"]["triggered"])

    def test_material_exit_alert_clears_canonical_right_side_execution_prices(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("2330", 10_000.0)]
        candidate = {
            "stock_id": "2330",
            "decision": "buy_on_confirmation",
            "technical_decision": "buy_on_confirmation",
            "chase": "chase_allowed",
            "execution_lane": "right_side",
            "entry": {"range": [100.0, 102.0], "valid_bars": 1},
            "exit": {
                "stop": 90.0,
                "targets": [],
                "time_stop_days": 20,
                "trailing_stop_pct": None,
                "policy": "time_or_emergency_stop",
            },
            "risk_reward": 1.5,
            "right_side": {
                "status": "technical_ready",
                "market_regime_multiplier": 0.35,
            },
        }
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: -120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch("backend.services.strategy_lab.bulk_custodian_change", return_value={}), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": -30.0, "ratio_2d_pct": -0.5}},
        ):
            result = _apply_current_chip_confirmations(db, date(2026, 7, 10), [candidate])[0]

        self.assertTrue(result["exit_alert"]["triggered"])
        self.assertEqual(result["decision"], "avoid_or_reduce")
        self.assertEqual(result["chase"], "do_not_chase")
        self.assertEqual(result["execution_lane"], "risk")
        self.assertEqual(result["right_side"]["status"], "blocked_exit_alert")
        self.assertEqual(result["entry"]["range"], [])
        self.assertEqual(result["entry"]["valid_bars"], 0)
        self.assertIsNone(result["exit"]["stop"])
        self.assertEqual(result["exit"]["targets"], [])
        self.assertIsNone(result["risk_reward"])

    def test_material_chip_exit_does_not_override_research_quarantine(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("6669", 10_000.0)]
        candidate = {
            "stock_id": "6669",
            "decision": "wait_for_signal",
            "chase": "do_not_chase",
            "is_active_signal": False,
            "entry": {"range": [], "valid_bars": 0},
            "exit": {"stop": None, "targets": []},
            "research_quality": {"status": "quarantined"},
            "market_view": {
                "quality_status": "quarantined",
                "quality": {"status": "quarantined"},
                "confidence": "low",
                "stance": "bearish",
                "score": 0.0,
                "coverage_ratio": 0.0,
            },
        }
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"6669": {5: -120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch("backend.services.strategy_lab.bulk_custodian_change", return_value={}), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"6669": {"net_2d_lots": -30.0, "ratio_2d_pct": -0.5}},
        ):
            result = _apply_current_chip_confirmations(db, date(2026, 7, 10), [candidate])[0]

        self.assertTrue(result["exit_alert"]["triggered"])
        self.assertEqual(result["decision"], "wait_for_signal")
        self.assertIs(result["is_active_signal"], False)
        self.assertEqual(result["market_view"]["confidence"], "low")
        self.assertEqual(result["research_quality"]["status"], "quarantined")
        self.assertEqual(result["entry"]["range"], [])
        self.assertIsNone(result["exit"]["stop"])
        self.assertEqual(result["exit"]["targets"], [])

    def test_tiny_synchronized_selling_does_not_set_material_exit_alert(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("2330", 10_000.0)]
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: -1.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch("backend.services.strategy_lab.bulk_custodian_change", return_value={}), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": -1.0, "ratio_2d_pct": -0.5}},
        ):
            result = _apply_current_chip_confirmations(
                db,
                date(2026, 7, 10),
                [{"stock_id": "2330", "decision": "wait_for_signal", "chase": "do_not_chase"}],
            )[0]

        self.assertFalse(result["exit_alert"]["triggered"])
        branch_factor = next(
            factor for factor in result["exit_alert"]["factors"] if factor["id"] == "main_5d_sell"
        )
        self.assertEqual(branch_factor["ratio_pct"], -0.01)

    def test_every_covered_stock_gets_one_explicit_wait_decision_when_no_signal_is_active(self):
        features, _ = build_kline_features(_raw_kline())
        empty_trades = pd.DataFrame(columns=["stock_id", "strategy_id", "family", "optimized", "return_pct"])
        families = {
            family: {"metrics": summarize_trades(pd.DataFrame())}
            for family in {item.family for item in STRATEGIES}
        }

        decisions = _stock_decision_rows(
            features,
            [],
            empty_trades,
            families,
            {"2330": "台積電", "2317": "鴻海"},
        )

        self.assertEqual({row["stock_id"] for row in decisions}, {"2330", "2317"})
        self.assertTrue(all(row["decision"] == "wait_for_signal" for row in decisions))
        self.assertTrue(all(row["is_active_signal"] is False for row in decisions))
        self.assertTrue(all(row["entry"]["range"] == [] for row in decisions))
        self.assertTrue(all(row["exit"]["time_stop_days"] is None for row in decisions))
        self.assertTrue(all(row["exit"]["trailing_stop_pct"] is None for row in decisions))
        self.assertTrue(all(row["market_view"]["stance"] in {"bullish", "bearish"} for row in decisions))

    def test_bullish_stock_in_bear_market_keeps_a_long_watch_family(self):
        features, _ = build_kline_features(_raw_kline())
        stock_features = features[features["stock_id"] == "2330"].copy()
        stock_features["trend_regime"] = "bear"
        empty_trades = pd.DataFrame(
            columns=["stock_id", "strategy_id", "family", "optimized", "return_pct"]
        )
        families = {
            family: {"metrics": summarize_trades(pd.DataFrame())}
            for family in {item.family for item in STRATEGIES}
        }

        decision = _stock_decision_rows(
            stock_features,
            [],
            empty_trades,
            families,
            {"2330": "台積電"},
        )[0]

        self.assertEqual(decision["market_view"]["stance"], "bullish")
        self.assertIn(decision["family"], {"breakout", "ma20_pullback", "persistent_momentum"})
        self.assertEqual(decision["decision"], "wait_for_signal")
        self.assertEqual(decision["entry"]["range"], [])
        self.assertIsNone(decision["exit"]["stop"])

    def test_theme_flip_is_applied_before_inactive_watch_family_selection(self):
        features = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": "2026-07-13",
                    "close": 100.0,
                    "ma20": 99.0,
                    "ma60": 101.0,
                    "ma20_gap_pct": 1.0,
                    "volume_ratio": 1.0,
                    "day_return_pct": 0.2,
                    "ret126_market_pct": 0.5,
                    "trend_regime": "bear",
                    "regime": "bear_normal_vol",
                }
            ]
        )
        base_view = {
            "stance": "bearish",
            "score": -1.0,
            "confidence": "low",
            "coverage_ratio": 0.35,
            "drivers": [{"id": "trend", "weight": 0.35, "score": -1.0}],
            "tie_breaker": {"used": "weighted_factors", "value": -1.0},
            "missing_factors": [
                "industry_relative_strength",
                "signed_volume",
                "chip",
                "valuation",
                "theme_opportunity",
            ],
            "quality_status": "normal",
            "quality": {"status": "normal", "reason_codes": []},
        }
        empty_trades = pd.DataFrame(
            columns=["stock_id", "strategy_id", "family", "optimized", "return_pct"]
        )
        families = {
            family: {"metrics": summarize_trades(pd.DataFrame())}
            for family in {item.family for item in STRATEGIES}
        }
        themes = {
            "2330": [
                {
                    "name": "先進封裝驗證",
                    "status": "confirmed_product_exposure",
                    "confidence": 1.0,
                }
            ]
        }

        with patch("backend.services.strategy_lab._market_view", return_value=base_view):
            decision = _stock_decision_rows(
                features,
                [],
                empty_trades,
                families,
                {"2330": "台積電"},
                themes,
            )[0]

        self.assertEqual(decision["market_view"]["stance"], "bullish")
        self.assertIn(decision["family"], {"breakout", "ma20_pullback", "persistent_momentum"})
        self.assertNotEqual(decision["family"], "distribution_warning")

    def test_actionable_signal_beats_higher_expectancy_failed_gate_candidate(self):
        features, _ = build_kline_features(_raw_kline())
        empty_trades = pd.DataFrame(columns=["stock_id", "strategy_id", "family", "optimized", "return_pct"])
        families = {
            family: {"metrics": summarize_trades(pd.DataFrame())}
            for family in {item.family for item in STRATEGIES}
        }
        candidates = [
            {
                "stock_id": "2330",
                "decision": "wait_backtest_evidence",
                "strategy_id": "persistent_momentum_base",
                "evidence_gate": {"actionable": False},
                "backtest": {"walk_forward_market": {"avg_return_pct": 3.0}},
            },
            {
                "stock_id": "2330",
                "decision": "buy_on_confirmation",
                "strategy_id": "breakout_base",
                "evidence_gate": {"actionable": True},
                "backtest": {"walk_forward_market": {"avg_return_pct": 0.4}},
            },
        ]

        decisions = _stock_decision_rows(
            features,
            candidates,
            empty_trades,
            families,
            {"2330": "台積電", "2317": "鴻海"},
        )
        chosen = next(row for row in decisions if row["stock_id"] == "2330")

        self.assertEqual(chosen["strategy_id"], "breakout_base")
        self.assertEqual(chosen["decision"], "buy_on_confirmation")

    def test_appending_future_prices_does_not_change_historical_features_or_signals(self):
        raw = _raw_kline()
        base_features, _ = build_kline_features(raw)
        base_masks = strategy_masks(base_features)

        last_date = pd.Timestamp(raw["date"].max())
        future_rows = []
        for stock_id in ("2330", "2317"):
            for idx, trade_date in enumerate(pd.bdate_range(last_date + pd.Timedelta(days=1), periods=25)):
                # Deliberately extreme future observations make leakage easy to detect.
                close = 1000.0 + idx * 100.0 if stock_id == "2330" else 1.0 + idx * 0.01
                future_rows.append(
                    {
                        "stock_id": stock_id,
                        "date": trade_date,
                        "open": close,
                        "high": close * 1.1,
                        "low": close * 0.9,
                        "close": close,
                        "volume": 10_000_000,
                    }
                )
        expanded_features, _ = build_kline_features(pd.concat([raw, pd.DataFrame(future_rows)], ignore_index=True))
        expanded_masks = strategy_masks(expanded_features)

        feature_columns = [
            "stock_id",
            "date",
            "ma20",
            "ma60",
            "prior60_high",
            "avg20_volume",
            "boll_width_pct",
            "ma_gap_q10",
            "regime",
        ]
        historical_expanded = expanded_features[expanded_features["date"] <= last_date]
        assert_frame_equal(
            base_features[feature_columns].reset_index(drop=True),
            historical_expanded[feature_columns].reset_index(drop=True),
            check_dtype=False,
        )
        for strategy_id in base_masks:
            self.assertEqual(
                base_masks[strategy_id].fillna(False).tolist(),
                expanded_masks[strategy_id].loc[historical_expanded.index].fillna(False).tolist(),
                strategy_id,
            )

    def test_evaluation_enters_next_open_and_uses_stop_first_on_same_bar(self):
        dates = pd.bdate_range("2025-01-02", periods=25)
        features = pd.DataFrame(
            {
                "stock_id": ["2330"] * len(dates),
                "date": dates,
                "open": [100.0] + [102.0] + [103.0] * 23,
                "high": [101.0] + [115.0] + [104.0] * 23,
                "low": [99.0] + [90.0] + [102.0] * 23,
                "close": [100.0] + [104.0] + [103.0] * 23,
                "volume": [1000] * len(dates),
                "regime": ["bull_normal_vol"] * len(dates),
            }
        )
        masks = {
            definition.id: pd.Series(False, index=features.index)
            for definition in STRATEGIES
        }
        masks["breakout_base"].iloc[0] = True

        with patch("backend.services.strategy_lab.strategy_masks", return_value=masks):
            trades, skipped = evaluate_strategy_records(features)

        self.assertEqual(len(trades), 1)
        trade = trades.iloc[0]
        self.assertEqual(trade["signal_date"], str(dates[0].date()))
        self.assertEqual(trade["entry_date"], str(dates[1].date()))
        self.assertEqual(trade["exit_reason"], "stop_first_same_bar")
        expected_stop = 102.0 * (1.0 - 0.06)
        self.assertAlmostEqual(trade["return_pct"], _net_long_return(102.0, expected_stop), places=10)
        self.assertEqual(
            skipped,
            {
                "insufficient_future": 0,
                "invalid_entry": 0,
                "limit_locked": 0,
                "research_quality_quarantine": 0,
                "right_side_not_triggered": 0,
                "right_side_chase_cap_exceeded": 0,
            },
        )

    def test_right_side_stop_limit_fill_is_capped_and_requires_trigger(self):
        definition = next(item for item in STRATEGIES if item.id == "persistent_momentum_right_side")
        signal = {"close": 100.0, "prior20_high": 101.0, "atr14": 4.0}

        filled = _entry_fill(signal, {"open": 100.0, "high": 102.0, "volume": 1000}, definition)
        too_high = _entry_fill(signal, {"open": 104.0, "high": 105.0, "volume": 1000}, definition)
        untouched = _entry_fill(signal, {"open": 99.0, "high": 100.5, "volume": 1000}, definition)

        self.assertEqual(filled["status"], "filled")
        self.assertEqual(filled["price"], 101.0)
        self.assertEqual(filled["cap"], 103.0)
        self.assertEqual(too_high["status"], "chase_cap_exceeded")
        self.assertEqual(untouched["status"], "not_triggered")

    def test_right_side_prices_follow_twse_tpex_common_stock_ticks(self):
        cases = [
            (9.991, 10.0, 9.99),
            (10.011, 10.05, 10.0),
            (49.991, 50.0, 49.95),
            (50.011, 50.1, 50.0),
            (83.66, 83.7, 83.6),
            (100.01, 100.5, 100.0),
            (500.2, 501.0, 500.0),
            (1001.0, 1005.0, 1000.0),
        ]
        for raw, rounded_up, rounded_down in cases:
            self.assertEqual(_round_tw_stock_price(raw, direction="up"), rounded_up)
            self.assertEqual(_round_tw_stock_price(raw, direction="down"), rounded_down)

        definition = next(item for item in STRATEGIES if item.id == "signed_volume_right_side")
        plan = _right_side_execution_plan(
            pd.Series(
                {
                    "close": 82.5,
                    "ma20": 72.0,
                    "ma60": 69.0,
                    "ma20_slope_pct": 0.9,
                    "prior20_high": 81.4,
                    "atr14": 2.33,
                    "day_return_pct": 2.6,
                    "volume_ratio": 1.6,
                    "breakout_extension_atr": 0.47,
                    "ret126_market_pct": 0.9,
                    "signed_volume20": 0.5,
                    "regime": "bear_high_vol",
                    "technical_market_view_score": 70.0,
                }
            ),
            definition,
            {"score": 70.0, "quality_status": "usable"},
            {
                "fixed_rule_temporal_validation": {
                    "by_regime": [
                        {
                            "regime": "bear_high_vol",
                            "sample_count": 120,
                            "avg_return_pct": 0.4,
                            "profit_factor": 1.2,
                        }
                    ]
                }
            },
            {"actionable": True},
        )
        self.assertEqual(plan["trigger_price"], 82.5)
        self.assertEqual(plan["chase_cap"], 83.6)
        self.assertEqual(plan["stop"], 75.2)

    def test_right_side_plan_requires_positive_evidence_in_the_exact_current_regime(self):
        definition = next(item for item in STRATEGIES if item.id == "persistent_momentum_right_side")
        row = pd.Series(
            {
                "close": 101.0,
                "ma20": 98.0,
                "ma60": 95.0,
                "ma20_slope_pct": 0.4,
                "prior20_high": 100.0,
                "atr14": 4.0,
                "day_return_pct": 2.0,
                "volume_ratio": 1.5,
                "breakout_extension_atr": 0.25,
                "ret126_market_pct": 0.90,
                "signed_volume20": 0.35,
                "regime": "bear_high_vol",
                "technical_market_view_score": 45.0,
            }
        )
        view = {"score": 45.0, "quality_status": "usable"}
        fixed_rule_gate = {"actionable": True}
        positive_regime = {
            "fixed_rule_temporal_validation": {
                "by_regime": [
                    {
                        "regime": "bear_high_vol",
                        "status": "ready",
                        "sample_count": 120,
                        "avg_return_pct": 0.4,
                        "profit_factor": 1.2,
                    }
                ]
            }
        }

        ready = _right_side_execution_plan(
            row,
            definition,
            view,
            positive_regime,
            fixed_rule_gate,
        )
        self.assertEqual(ready["status"], "technical_ready")
        self.assertEqual(ready["market_regime_multiplier"], 0.35)
        self.assertEqual(ready["regime_evidence"]["sample_count"], 120)

        negative_regime = {
            "fixed_rule_temporal_validation": {
                "by_regime": [
                    {
                        "regime": "bear_high_vol",
                        "status": "ready",
                        "sample_count": 120,
                        "avg_return_pct": -0.1,
                        "profit_factor": 0.95,
                    }
                ]
            },
            "recent_12m": {
                "status": "ready",
                "sample_count": 120,
                "avg_return_pct": 0.4,
                "profit_factor": 1.2,
            },
        }
        blocked = _right_side_execution_plan(
            row,
            definition,
            view,
            negative_regime,
            fixed_rule_gate,
        )
        self.assertEqual(blocked["status"], "experimental_pilot_ready")
        self.assertIn("current_regime_evidence", blocked["blocking_reasons"])
        self.assertEqual(blocked["risk_class"], "counter_regime_experimental")
        self.assertEqual(blocked["market_regime_multiplier"], 0.25)
        self.assertEqual(blocked["max_position_pct"], 2.0)
        self.assertEqual(blocked["starter_pct_of_planned_position"], 50)

        negative_regime["fixed_rule_temporal_validation"]["by_regime"][0]["avg_return_pct"] = -0.6
        catastrophic = _right_side_execution_plan(
            row,
            definition,
            view,
            negative_regime,
            fixed_rule_gate,
        )
        self.assertEqual(catastrophic["status"], "watch")
        self.assertFalse(catastrophic["pilot_safety"]["regime_not_catastrophic"])

        negative_regime["fixed_rule_temporal_validation"]["by_regime"][0]["avg_return_pct"] = -0.1
        negative_regime["recent_12m"]["avg_return_pct"] = -0.1
        recent_negative = _right_side_execution_plan(
            row,
            definition,
            view,
            negative_regime,
            fixed_rule_gate,
        )
        self.assertEqual(recent_negative["status"], "watch")
        self.assertFalse(recent_negative["pilot_safety"]["recent_12m_pass"])

    def test_current_right_side_signal_cannot_use_negative_fixed_rule_temporal_evidence(self):
        features = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": pd.Timestamp("2026-08-04"),
                    "close": 101.0,
                    "ma20": 98.0,
                    "ma60": 95.0,
                    "ma20_slope_pct": 0.4,
                    "prior20_high": 100.0,
                    "atr14": 4.0,
                    "day_return_pct": 2.0,
                    "volume_ratio": 1.5,
                    "breakout_extension_atr": 0.25,
                    "ret126_market_pct": 0.90,
                    "signed_volume20": 0.35,
                    "regime": "bear_high_vol",
                    "ma20_gap_pct": 3.0,
                }
            ]
        )
        masks = {definition.id: pd.Series(False, index=features.index) for definition in STRATEGIES}
        masks["persistent_momentum_right_side"].iloc[0] = True
        family_payloads = {
            definition.family: {
                "direction": definition.direction,
                "selections": [
                    {
                        "test_year": 2026,
                        "selected_strategy_id": next(
                            candidate.id
                            for candidate in STRATEGIES
                            if candidate.family == definition.family
                            and candidate.entry_policy != "next_session_stop_limit"
                        ),
                    }
                ],
                "metrics": {
                    "status": "ready",
                    "sample_count": 100,
                    "avg_return_pct": 0.5,
                    "profit_factor": 1.2,
                },
            }
            for definition in STRATEGIES
        }
        variant_payloads = {
            "persistent_momentum_right_side": {
                "entry_policy": "next_session_stop_limit",
                "fixed_rule_temporal_validation": {
                    "start_year": 2017,
                    "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
                    "metrics": {
                        "status": "ready",
                        "sample_count": 500,
                        "avg_return_pct": -0.1,
                        "profit_factor": 0.98,
                        "win_rate_pct": 49.0,
                    },
                    "by_regime": [
                        {
                            "regime": "bear_high_vol",
                            "status": "ready",
                            "sample_count": 120,
                            "avg_return_pct": 0.5,
                            "profit_factor": 1.2,
                        }
                    ],
                },
            }
        }
        view = {
            "stance": "bullish",
            "score": 45.0,
            "bias_band": "strong_bullish",
            "confidence": "medium",
            "coverage_ratio": 0.6,
            "drivers": [],
            "missing_factors": [],
            "quality_status": "usable",
            "quality": {"status": "usable"},
        }

        with patch("backend.services.strategy_lab._market_view", return_value=view):
            rows = _current_signal_rows(
                features,
                masks,
                pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
                family_payloads,
                {"2330": "台積電"},
                variant_payloads,
            )

        row = next(item for item in rows if item["strategy_id"] == "persistent_momentum_right_side")
        self.assertEqual(row["decision"], "wait_backtest_evidence")
        self.assertEqual(row["execution_lane"], "evidence")
        self.assertEqual(row["entry"]["range"], [])
        self.assertEqual(row["evidence_gate"]["scope"], "fixed_rule_temporal_validation")
        self.assertFalse(row["evidence_gate"]["actionable"])

        stale_view = {
            **view,
            "quality": {"status": "usable", "latest_bar_lag_days": 1},
        }
        with patch("backend.services.strategy_lab._market_view", return_value=stale_view):
            stale_rows = _current_signal_rows(
                features,
                masks,
                pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
                family_payloads,
                {"2330": "台積電"},
                variant_payloads,
            )
        self.assertEqual(stale_rows, [])

    def test_round_trip_return_includes_commission_tax_and_two_sided_slippage(self):
        flat_return = _net_long_return(100.0, 100.0)
        slippage = SLIPPAGE_BPS_PER_SIDE / 10_000.0
        expected = ((1.0 - slippage) / (1.0 + slippage) - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
        self.assertAlmostEqual(flat_return, expected, places=12)
        self.assertLess(flat_return, -0.78)

    def test_managed_exit_is_conservative_when_stop_and_target_touch_together(self):
        definition = next(item for item in STRATEGIES if item.id == "breakout_base")
        bars = pd.DataFrame(
            [
                {"date": "2025-01-03", "open": 100.0, "high": 113.0, "low": 93.0, "close": 105.0},
                {"date": "2025-01-06", "open": 105.0, "high": 106.0, "low": 103.0, "close": 104.0},
            ]
        )
        exit_price, exit_date, reason, mfe, mae = _managed_exit(bars, 100.0, definition)
        self.assertEqual((exit_price, exit_date, reason), (94.0, "2025-01-03", "stop_first_same_bar"))
        self.assertAlmostEqual(mfe, 13.0)
        self.assertAlmostEqual(mae, -7.0)

    def test_intraday_stop_limit_fill_cannot_exit_at_the_earlier_open(self):
        definition = next(item for item in STRATEGIES if item.id == "breakout_right_side")
        bars = pd.DataFrame(
            [
                {"date": "2025-01-03", "open": 90.0, "high": 102.0, "low": 89.0, "close": 95.0},
                {"date": "2025-01-06", "open": 95.0, "high": 96.0, "low": 94.0, "close": 95.0},
            ]
        )

        exit_price, exit_date, reason, _, _ = _managed_exit(bars, 100.0, definition)

        self.assertEqual(exit_date, "2025-01-03")
        self.assertEqual(reason, "risk_stop")
        self.assertEqual(exit_price, 90.0)

    def test_hold20_exit_keeps_the_trend_until_time_stop(self):
        definition = next(item for item in STRATEGIES if item.id == "persistent_momentum_hold20")
        bars = pd.DataFrame(
            [
                {
                    "date": trade_date,
                    "open": 100.0,
                    "high": 106.0 + idx,
                    "low": 96.0,
                    "close": 100.0 + idx * 0.5,
                }
                for idx, trade_date in enumerate(pd.bdate_range("2025-01-03", periods=20))
            ]
        )

        exit_price, exit_date, reason, mfe, mae = _managed_exit(bars, 100.0, definition)

        self.assertEqual(reason, "time_stop")
        self.assertEqual(exit_date, str(bars.iloc[-1]["date"].date()))
        self.assertEqual(exit_price, bars.iloc[-1]["close"])
        self.assertGreater(mfe, 20.0)
        self.assertAlmostEqual(mae, -4.0)

    def test_hold20_exit_still_applies_emergency_stop(self):
        definition = next(item for item in STRATEGIES if item.id == "persistent_momentum_hold20")
        bars = pd.DataFrame(
            [
                {"date": "2025-01-03", "open": 100.0, "high": 130.0, "low": 79.0, "close": 110.0},
                {"date": "2025-01-06", "open": 110.0, "high": 111.0, "low": 109.0, "close": 110.0},
            ]
        )

        exit_price, _, reason, _, _ = _managed_exit(bars, 100.0, definition)

        self.assertEqual(reason, "risk_stop")
        self.assertEqual(exit_price, 80.0)


class StrategyStatisticsTests(unittest.TestCase):
    def test_wilson_interval_and_summary_expose_uncertainty_and_risk(self):
        lower, upper = wilson_interval(50, 100)
        self.assertAlmostEqual(lower, 0.4038, places=4)
        self.assertAlmostEqual(upper, 0.5962, places=4)

        rows = []
        for year in range(2021, 2025):
            rows.extend(
                _trade_rows(
                    "breakout_base",
                    "breakout",
                    year,
                    [
                        2.0 if (idx + year - 2021) % 2 == 0 else -1.0
                        for idx in range(25)
                    ],
                )
            )
        metrics = summarize_trades(pd.DataFrame(rows))
        self.assertEqual(metrics["sample_count"], 100)
        self.assertEqual(metrics["win_rate_pct"], 50.0)
        self.assertEqual(metrics["win_rate_ci95"], [40.38, 59.62])
        self.assertEqual(metrics["profit_factor"], 2.0)
        self.assertEqual(metrics["years_tested"], 4)
        self.assertEqual(metrics["positive_years"], 4)
        self.assertLess(metrics["max_drawdown_pct"], 0)
        self.assertEqual(metrics["status"], "ready")

    def test_walk_forward_selects_only_from_years_before_test_year(self):
        rows = []
        rows += _trade_rows("breakout_base", "breakout", 2021, [1.0] * 40)
        rows += _trade_rows("breakout_no_chase", "breakout", 2021, [-1.0] * 40)
        # The 2022 winner is deliberately the opposite of what 2021 training selects.
        rows += _trade_rows("breakout_base", "breakout", 2022, [-10.0] * 40)
        rows += _trade_rows("breakout_no_chase", "breakout", 2022, [10.0] * 40)
        rows += _trade_rows("breakout_base", "breakout", 2023, [-2.0] * 40)
        rows += _trade_rows("breakout_no_chase", "breakout", 2023, [2.0] * 40)

        result = walk_forward_family(pd.DataFrame(rows), "breakout")
        selections = {row["test_year"]: row for row in result["selections"]}
        self.assertEqual(selections[2022]["selected_strategy_id"], "breakout_base")
        self.assertEqual(selections[2022]["test"]["avg_return_pct"], -10.0)
        self.assertEqual(selections[2023]["selected_strategy_id"], "breakout_no_chase")
        self.assertEqual(result["selection_rule"], "expanding_window_select_then_test_next_calendar_year")

    def test_walk_forward_excludes_cross_year_trade_until_exit_is_observable(self):
        rows = []
        rows += _trade_rows("breakout_base", "breakout", 2021, [1.0] * 30)
        rows += _trade_rows("breakout_no_chase", "breakout", 2021, [0.9] * 30)
        rows.append(
            {
                "strategy_id": "breakout_base",
                "family": "breakout",
                "stock_id": "9999",
                "year": 2021,
                "signal_date": "2021-12-31",
                "exit_date": "2022-01-03",
                "return_pct": -100.0,
                "mfe_pct": 0.0,
                "mae_pct": -100.0,
            }
        )
        rows += _trade_rows("breakout_base", "breakout", 2022, [-2.0] * 30)
        rows += _trade_rows("breakout_no_chase", "breakout", 2022, [2.0] * 30)

        result = walk_forward_family(pd.DataFrame(rows), "breakout")
        selection = next(item for item in result["selections"] if item["test_year"] == 2022)

        self.assertEqual(selection["selected_strategy_id"], "breakout_base")
        self.assertEqual(selection["training"]["sample_count"], 30)

    def test_walk_forward_horizon_metrics_use_only_selected_test_variants(self):
        rows = []
        rows += _trade_rows("breakout_base", "breakout", 2021, [1.0] * 40)
        rows += _trade_rows("breakout_hold20", "breakout", 2021, [-1.0] * 40)
        rows += _trade_rows("breakout_base", "breakout", 2022, [-10.0] * 40)
        rows += _trade_rows("breakout_hold20", "breakout", 2022, [10.0] * 40)
        rows += _trade_rows("breakout_base", "breakout", 2023, [-2.0] * 40)
        rows += _trade_rows("breakout_hold20", "breakout", 2023, [2.0] * 40)
        for row in rows:
            if row["year"] == 2022 and row["strategy_id"] == "breakout_base":
                row["return_20d_pct"] = 3.0
            elif row["year"] == 2023 and row["strategy_id"] == "breakout_hold20":
                row["return_20d_pct"] = 7.0
            else:
                row["return_20d_pct"] = 999.0

        result = walk_forward_family(pd.DataFrame(rows), "breakout")

        selections = {row["test_year"]: row for row in result["selections"]}
        self.assertEqual(selections[2022]["selected_strategy_id"], "breakout_base")
        self.assertEqual(selections[2023]["selected_strategy_id"], "breakout_hold20")
        self.assertEqual(result["horizons"]["20d"]["sample_count"], 80)
        self.assertEqual(result["horizons"]["20d"]["avg_return_pct"], 5.0)
        # Robustness must exclude the 2021 training trades and the much more
        # attractive unselected 2022 variant. Stress is an additional 0.20
        # percentage-point haircut on each selected test trade.
        robustness = result["robustness"]
        self.assertEqual(robustness["scope"], "selected_walk_forward_test_trades")
        self.assertEqual(robustness["distinct_stocks"], 40)
        self.assertEqual(robustness["test_years"], 2)
        self.assertEqual(robustness["positive_test_years"], 1)
        self.assertEqual(robustness["worst_test_year_return_pct"], -10.0)
        self.assertEqual(robustness["additional_round_trip_cost_pct"], 0.20)
        self.assertEqual(robustness["stressed_avg_return_pct"], -4.2)
        self.assertEqual(robustness["stressed_profit_factor"], 0.176)
        self.assertEqual(robustness["stressed_win_rate_pct"], 50.0)

    def test_avoidance_robustness_does_not_invent_short_trade_costs(self):
        rows = _trade_rows("avoid_weakness", "avoidance", 2026, [1.0, -1.0])
        from backend.services.strategy_lab import _walk_forward_robustness

        robustness = _walk_forward_robustness(pd.DataFrame(rows), "avoid")
        self.assertEqual(robustness["stress_method"], "not_a_short_trade")
        self.assertIsNone(robustness["additional_round_trip_cost_pct"])
        self.assertIsNone(robustness["stressed_avg_return_pct"])
        self.assertIsNone(robustness["stressed_profit_factor"])
        self.assertIsNone(robustness["stressed_win_rate_pct"])

    def test_horizon_drawdown_uses_horizon_date_not_managed_exit_date(self):
        trades = pd.DataFrame(
            [
                {
                    "year": 2025,
                    "exit_date": "2025-01-02",
                    "exit_date_20d": "2025-01-01",
                    "return_20d_pct": 10.0,
                },
                {
                    "year": 2025,
                    "exit_date": "2025-01-01",
                    "exit_date_20d": "2025-01-02",
                    "return_20d_pct": -10.0,
                },
            ]
        )

        metrics = summarize_trades(trades, "return_20d_pct")

        self.assertAlmostEqual(metrics["max_drawdown_pct"], -10.0)


class StrategySnapshotTests(unittest.TestCase):
    def test_sqlite_snapshot_is_reused_without_rebuilding(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES('2026-07-10', '2330', 100, 101, 99, 100, 1000)
                    """
                )
            )
        payload = {"status": "ready", "as_of": "2026-07-10", "variants": [], "current_signals": []}
        with Session(engine) as db, patch(
            "backend.services.strategy_lab.build_strategy_lab_payload", return_value=payload
        ) as build:
            first = get_strategy_lab_snapshot(db)
            second = get_strategy_lab_snapshot(db)
            stored = db.execute(text("SELECT COUNT(*) FROM strategy_lab_snapshot")).scalar_one()

        self.assertEqual(first["status"], payload["status"])
        self.assertEqual(second, first)
        self.assertEqual(first["source_watermark"]["kline_technical"]["rows"], 1)
        self.assertEqual(build.call_count, 1)
        self.assertEqual(stored, 1)

    def test_same_kline_date_in_place_overlay_change_invalidates_snapshot(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE kline_technical(date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
            conn.execute(text("CREATE TABLE daily_chip(date DATE, stock_id TEXT, price REAL, buy INTEGER, sell INTEGER)"))
            conn.execute(text("INSERT INTO kline_technical VALUES('2026-07-10','2330',100,101,99,100,1000)"))
            conn.execute(text("INSERT INTO daily_chip VALUES('2026-07-10','2330',100,10,2)"))
        payload = {"status": "ready", "as_of": "2026-07-10"}
        with Session(engine) as db, patch(
            "backend.services.strategy_lab.build_strategy_lab_payload", return_value=payload
        ) as build:
            get_strategy_lab_snapshot(db)
            db.execute(text("UPDATE daily_chip SET buy=11 WHERE stock_id='2330'"))
            db.commit()
            refreshed = get_strategy_lab_snapshot(db)

        self.assertEqual(build.call_count, 2)
        self.assertEqual(refreshed["source_watermark"]["daily_chip"]["rows"], 1)
        self.assertEqual(refreshed["source_watermark"]["daily_chip"]["value_sums"]["buy"], 11.0)

    def test_same_day_theme_change_invalidates_snapshot(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE kline_technical(date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE company_profile_cache(
                      stock_id TEXT PRIMARY KEY, profile_json TEXT, themes_json TEXT,
                      source_status TEXT, updated_at TEXT
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO kline_technical VALUES('2026-07-10','3481',10,11,9,10,1000)"))
            conn.execute(
                text(
                    """
                    INSERT INTO company_profile_cache VALUES(
                      '3481', '{}', '[{"name":"TGV","status":"qualification_and_ramp_watch"}]',
                      'curated', '2026-07-13'
                    )
                    """
                )
            )
        payload = {"status": "ready", "as_of": "2026-07-10"}
        with Session(engine) as db, patch(
            "backend.services.strategy_lab.build_strategy_lab_payload", return_value=payload
        ) as build:
            first = get_strategy_lab_snapshot(db)
            db.execute(
                text(
                    "UPDATE company_profile_cache SET themes_json="
                    "'[{\"name\":\"TGV\",\"status\":\"company_disclosed\"}]' WHERE stock_id='3481'"
                )
            )
            db.commit()
            refreshed = get_strategy_lab_snapshot(db)

        self.assertEqual(build.call_count, 2)
        self.assertNotEqual(
            first["source_watermark"]["company_profile_cache"]["content_sha256"],
            refreshed["source_watermark"]["company_profile_cache"]["content_sha256"],
        )


if __name__ == "__main__":
    unittest.main()
