from __future__ import annotations

import math
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import json

from backend.services.strategy_lab import (
    MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS,
    MARKET_VIEW_CALIBRATION_ID,
    MODEL_VERSION,
    ROUND_TRIP_COST_PCT,
    SLIPPAGE_BPS_PER_SIDE,
    STRATEGIES,
    _MARKET_VIEW_WEIGHTS,
    _compute_volatility_market_score,
    _managed_exit,
    _net_long_return,
    _apply_current_chip_confirmations,
    _current_signal_rows,
    _decision_definitions,
    _family_evidence_gate,
    _market_view,
    _with_theme_opportunity,
    _stock_decision_rows,
    build_kline_features,
    build_strategy_lab_payload,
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
        # <252 bars: annual_high_proximity is unavailable and excluded from denominator (not zero-filled).
        short_features, _ = build_kline_features(_raw_kline(days=80))
        short_stock = short_features[short_features["stock_id"] == "2330"]

        short_view = _market_view(short_stock)

        self.assertIn(short_view["stance"], {"bullish", "bearish"})
        self.assertGreaterEqual(short_view["score"], -100.0)
        self.assertLessEqual(short_view["score"], 100.0)
        self.assertEqual(short_view["coverage_ratio"], 0.36)
        self.assertNotEqual(short_view["confidence"], "high")
        self.assertEqual(short_view["factor_scope"], "ohlcv_trend_defense")
        self.assertEqual(short_view["horizon_label"], "5–20日量價防禦")
        self.assertIn(short_view["conviction"], {"low", "medium", "high"})
        self.assertEqual({driver["id"] for driver in short_view["drivers"]}, {"volatility"})
        self.assertEqual(
            set(short_view["missing_factors"]),
            {"annual_high_proximity", "theme_opportunity"},
        )
        vol_driver = short_view["drivers"][0]
        self.assertEqual(short_view["score"], vol_driver["score"])
        self.assertIn("not_probability", short_view["note"])

        # >=252 bars: both annual_high_proximity (0.54) and volatility (0.36) are active -> exact 0.60/0.40 ratio.
        long_features, _ = build_kline_features(_raw_kline(days=260))
        long_stock = long_features[long_features["stock_id"] == "2317"]
        long_view = _market_view(long_stock)
        by_id = {driver["id"]: driver for driver in long_view["drivers"]}
        self.assertEqual(set(by_id), {"annual_high_proximity", "volatility"})
        self.assertEqual(long_view["coverage_ratio"], 0.9)
        self.assertEqual(long_view["missing_factors"], ["theme_opportunity"])
        expected_score = round(
            0.60 * by_id["annual_high_proximity"]["score"] + 0.40 * by_id["volatility"]["score"],
            2,
        )
        self.assertAlmostEqual(long_view["score"], expected_score, places=2)

    def test_unrealized_theme_is_a_small_opportunity_tilt_not_trade_permission(self):
        theme_payload = [
            {
                "name": "TGV 玻璃基板",
                "status": "qualification_and_ramp_watch",
                "confidence": 0.8,
            }
        ]
        # <252 bars: coverage advances from 0.36 -> 0.46 (confidence still capped below high)
        short_features, _ = build_kline_features(_raw_kline(days=80))
        short_base = _market_view(short_features[short_features["stock_id"] == "2330"])
        short_view = _with_theme_opportunity(short_base, theme_payload)

        driver = next(item for item in short_view["drivers"] if item["id"] == "theme_opportunity")
        self.assertGreater(driver["score"], 0)
        self.assertEqual(short_view["coverage_ratio"], 0.46)
        self.assertNotEqual(short_view["confidence"], "high")
        self.assertLessEqual(short_view["coverage_ratio"], 1.0)
        self.assertIn("not realized revenue", short_view["theme_policy"])

        # >=252 bars: coverage advances from 0.90 -> 1.00 and never exceeds 1.0
        long_features, _ = build_kline_features(_raw_kline(days=260))
        long_base = _market_view(long_features[long_features["stock_id"] == "2317"])
        long_view = _with_theme_opportunity(long_base, theme_payload)
        self.assertEqual(long_base["coverage_ratio"], 0.9)
        self.assertEqual(long_view["coverage_ratio"], 1.0)
        self.assertLessEqual(long_view["coverage_ratio"], 1.0)
        self.assertEqual(long_view["missing_factors"], [])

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
        self.assertEqual(row["decision"], "wait_entry_open")
        self.assertEqual(row["entry"]["range"], [])
        self.assertEqual(row["exit"]["policy"], "time_or_emergency_stop")
        self.assertEqual(row["exit"]["time_stop_days"], 20)
        self.assertIsNone(row["exit"]["stop"])
        self.assertTrue(row["exit"]["backtest_rule_aligned"])
        self.assertIsNotNone(row["research_execution"])
        self.assertEqual(row["research_execution"]["stop_pct"], 20.0)
        self.assertIsNotNone(row["research_execution"]["reference_close_stop"])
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
        self.assertEqual(waiting["chip_confirmation"]["available_count"], 1)
        self.assertEqual(waiting["chip_confirmation"]["required_count"], 2)
        self.assertEqual(waiting["entry"]["range"], [])
        self.assertEqual(waiting["exit"]["targets"], [])
        self.assertIsNone(waiting["exit"]["stop"])

    def test_recent_main_and_trust_selling_sets_exit_alert(self):
        with patch("backend.services.strategy_lab.bulk_branch_nets", return_value={"2330": {5: -120.0}}), patch(
            "backend.services.strategy_lab.bulk_custodian_structure", return_value={}
        ), patch("backend.services.strategy_lab.bulk_custodian_change", return_value={}), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"2330": {"net_2d_lots": -30.0}},
        ):
            result = _apply_current_chip_confirmations(
                None,
                date(2026, 7, 10),
                [{"stock_id": "2330", "decision": "wait_for_signal", "chase": "do_not_chase"}],
            )[0]
        self.assertTrue(result["exit_alert"]["triggered"])
        self.assertEqual(result["final_decision"], "avoid_or_reduce")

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
        stock_features = features[features["stock_id"] == "2317"].copy()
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
            {"2317": "鴻海"},
        )[0]

        self.assertEqual(decision["market_view"]["stance"], "bullish")
        self.assertIn(
            decision["family"],
            {"annual_high_proximity", "breakout", "ma20_pullback", "persistent_momentum"},
        )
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
        future_start = pd.Timestamp(last_date.date() + timedelta(days=1))
        future_rows = []
        for stock_id in ("2330", "2317"):
            for idx, trade_date in enumerate(pd.bdate_range(future_start, periods=25)):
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
            },
        )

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
        from backend.services.strategy_lab import _attach_summary_codes

        # In exit_date_20d order: -10%, -10%, +20% -> equity [0.90, 0.81, 0.972] -> -19.0%
        # (and 20d sleeve: -0.5%, -0.5%, +1.0% -> [0.995, 0.990025, 0.999925] -> -0.9975% -> -0.997).
        # In managed exit_date order: -10%, +20%, -10% -> equity [0.90, 1.08, 0.972] -> -10.0%
        # (and 20d sleeve: -0.5%, +1.0%, -0.5% -> -0.5%).
        trades = pd.DataFrame(
            [
                {
                    "year": 2025,
                    "exit_date": "2025-01-01",
                    "exit_date_20d": "2025-01-01",
                    "return_20d_pct": -10.0,
                },
                {
                    "year": 2025,
                    "exit_date": "2025-01-03",
                    "exit_date_20d": "2025-01-02",
                    "return_20d_pct": -10.0,
                },
                {
                    "year": 2025,
                    "exit_date": "2025-01-02",
                    "exit_date_20d": "2025-01-03",
                    "return_20d_pct": 20.0,
                },
            ]
        )

        for frame in (trades, _attach_summary_codes(trades)):
            metrics = summarize_trades(frame, "return_20d_pct")
            self.assertAlmostEqual(metrics["max_drawdown_pct"], -19.0, places=3)
            self.assertAlmostEqual(metrics["sleeve_max_drawdown_pct"], -0.997, places=3)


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

    def test_pre_m3_cached_v9_snapshot_without_market_view_calibration_watermark_rebuilds(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE kline_technical(date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES('2026-07-10', '2330', 100, 101, 99, 100, 1000)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE strategy_lab_snapshot (
                      as_of TEXT PRIMARY KEY,
                      model_version TEXT NOT NULL,
                      generated_at TEXT NOT NULL,
                      payload_json TEXT NOT NULL
                    )
                    """
                )
            )
            stale_pre_m3_payload = {
                "status": "ready",
                "model_version": MODEL_VERSION,
                "as_of": "2026-07-10",
                "source_watermark": {
                    "kline_technical": {
                        "rows": 1,
                        "last_date": "2026-07-10",
                        "last_rowid": 1,
                        "value_sums": {
                            "open": 100.0,
                            "high": 101.0,
                            "low": 99.0,
                            "close": 100.0,
                            "volume": 1000.0,
                        },
                        "weighted_sums": {
                            "open": 200.0,
                            "high": 202.0,
                            "low": 198.0,
                            "close": 200.0,
                            "volume": 2000.0,
                        },
                    }
                },
            }
            conn.execute(
                text(
                    """
                    INSERT INTO strategy_lab_snapshot(as_of, model_version, generated_at, payload_json)
                    VALUES('2026-07-10', :version, '2026-07-10T10:00:00', :payload)
                    """
                ),
                {"version": MODEL_VERSION, "payload": json.dumps(stale_pre_m3_payload)},
            )

        rebuilt_payload = {"status": "ready", "model_version": MODEL_VERSION, "as_of": "2026-07-10", "rebuilt": True}
        with Session(engine) as db, patch(
            "backend.services.strategy_lab.build_strategy_lab_payload", return_value=rebuilt_payload
        ) as build:
            first = get_strategy_lab_snapshot(db, force=False)
            second = get_strategy_lab_snapshot(db, force=False)

        self.assertEqual(build.call_count, 1)
        self.assertTrue(first["rebuilt"])
        self.assertEqual(second, first)
        self.assertEqual(
            first["source_watermark"]["market_view_calibration"],
            {"id": MARKET_VIEW_CALIBRATION_ID, "weights": dict(_MARKET_VIEW_WEIGHTS)},
        )


class MarketViewCalibrationM3Tests(unittest.TestCase):
    def test_exact_calibrated_weights_and_composite_score_on_252_bar_multi_stock_fixture(self):
        self.assertEqual(MARKET_VIEW_CALIBRATION_ID, "mv_ahp_downside_vol_v2")
        self.assertEqual(
            MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS,
            {"annual_high_proximity": 0.60, "volatility": 0.40},
        )
        self.assertEqual(
            _MARKET_VIEW_WEIGHTS,
            {"annual_high_proximity": 0.54, "volatility": 0.36, "theme_opportunity": 0.10},
        )
        self.assertAlmostEqual(sum(_MARKET_VIEW_WEIGHTS.values()), 1.0, places=12)

        dates = pd.bdate_range("2024-01-02", periods=260)
        rows = []
        # 3 stocks with distinct downside semi-volatilities and distances from 252d high:
        # 1101: zero downside volatility, at 52w high (ratio=1.00 -> ahp=+100, dvol=+100 -> composite=+100)
        # 2201: medium downside volatility, 25% below 52w high (ratio=0.75 -> ahp=0, dvol=0 -> composite=0)
        # 3301: high downside volatility, 50% below 52w high (ratio=0.50 -> ahp=-100, dvol=-100 -> composite=-100)
        for idx, d in enumerate(dates):
            # 1101: smooth monotonic rise into high at end (zero negative daily returns -> lowest downside vol)
            c1 = 100.0 + idx * 0.05
            h1 = c1 if idx == len(dates) - 1 else c1 + 0.01
            rows.append({"stock_id": "1101", "date": d, "open": c1, "high": h1, "low": c1 - 0.01, "close": c1, "volume": 1000})

            # 2201: peak of 200.0 on bar 100, settles around 150.0 (ratio = 150/200 = 0.75) with medium swings
            if idx == 100:
                c2, h2 = 150.0, 200.0
            else:
                c2 = 150.0 + (1.5 if idx % 2 == 0 else -1.5)
                if idx == len(dates) - 1:
                    c2 = 150.0
                h2 = c2 + 0.2
            rows.append({"stock_id": "2201", "date": d, "open": c2, "high": h2, "low": c2 - 0.2, "close": c2, "volume": 1000})

            # 3301: peak of 200.0 on bar 100, ends at 100.0 (ratio = 0.50 -> -100) with high swings
            if idx == 100:
                c3, h3 = 100.0, 200.0
            else:
                c3 = 100.0 + (5.0 if idx % 2 == 0 else -5.0)
                if idx == len(dates) - 1:
                    c3 = 100.0
                h3 = c3 + 0.5
            rows.append({"stock_id": "3301", "date": d, "open": c3, "high": h3, "low": c3 - 0.5, "close": c3, "volume": 1000})

        features, _ = build_kline_features(pd.DataFrame(rows))
        v1 = _market_view(features[features["stock_id"] == "1101"])
        v2 = _market_view(features[features["stock_id"] == "2201"])
        v3 = _market_view(features[features["stock_id"] == "3301"])

        self.assertEqual(v1["coverage_ratio"], 0.9)
        self.assertEqual(v1["missing_factors"], ["theme_opportunity"])
        self.assertAlmostEqual(v1["score"], 100.0, places=2)
        self.assertEqual(v1["stance"], "bullish")
        self.assertEqual(v1["confidence"], "high")

        self.assertEqual(v2["coverage_ratio"], 0.9)
        self.assertAlmostEqual(v2["score"], 0.0, places=2)

        self.assertEqual(v3["coverage_ratio"], 0.9)
        self.assertAlmostEqual(v3["score"], -100.0, places=2)
        self.assertEqual(v3["stance"], "bearish")
        self.assertEqual(v3["confidence"], "high")

        # Verify theme overlay advances coverage 0.90 -> 1.00 and blends at exact 90/10
        v3_themed = _with_theme_opportunity(
            v3,
            [{"name": "測試題材", "status": "confirmed_product_exposure", "confidence": 1.0}],
        )
        self.assertEqual(v3_themed["coverage_ratio"], 1.0)
        self.assertLessEqual(v3_themed["coverage_ratio"], 1.0)
        self.assertAlmostEqual(v3_themed["score"], -100.0 * 0.90 + 50.0 * 0.10, places=2)

    def test_volatility20_market_score_is_strictly_pit_invariant_under_future_append(self):
        raw_base = _raw_kline(days=260, start="2024-01-02")
        last_date = pd.Timestamp(raw_base["date"].max())
        base_features, _ = build_kline_features(raw_base)

        future_dates = pd.bdate_range(last_date + timedelta(days=1), periods=30)
        future_rows = []
        for sid, amp in (("2330", 8.0), ("2317", 0.5), ("2454", 12.0)):
            for idx, d in enumerate(future_dates):
                c = 150.0 + (amp if idx % 2 == 0 else -amp)
                future_rows.append(
                    {"stock_id": sid, "date": d, "open": c, "high": c + 1.0, "low": c - 1.0, "close": c, "volume": 1500}
                )
        expanded_features, _ = build_kline_features(
            pd.concat([raw_base, pd.DataFrame(future_rows)], ignore_index=True)
        )

        hist_expanded = expanded_features[
            (expanded_features["date"] <= last_date) & (expanded_features["stock_id"].isin({"2330", "2317"}))
        ].reset_index(drop=True)
        assert_frame_equal(
            base_features[["stock_id", "date", "volatility20", "volatility20_market_score", "annual_high252"]].reset_index(drop=True),
            hist_expanded[["stock_id", "date", "volatility20", "volatility20_market_score", "annual_high252"]],
        )
        for sid in ("2330", "2317"):
            mv_base = _market_view(base_features[base_features["stock_id"] == sid])
            mv_hist = _market_view(
                hist_expanded[hist_expanded["stock_id"] == sid].assign(research_latest_bar_lag_days=0)
            )
            self.assertEqual(mv_base["stance"], mv_hist["stance"])
            self.assertEqual(mv_base["score"], mv_hist["score"])
            self.assertEqual(mv_base["coverage_ratio"], mv_hist["coverage_ratio"])
            self.assertEqual(mv_base["drivers"], mv_hist["drivers"])

    def test_volatility_market_score_exact_tie_and_single_stock_omission(self):
        # All-equal tie across 3 stocks -> centered 0.0
        dates_tie = pd.Series(["2026-07-10", "2026-07-10", "2026-07-10"])
        scores_tie = _compute_volatility_market_score(
            dates_tie,
            np.array([2.0, 2.0, 2.0], dtype=np.float64),
            np.array([False, False, False], dtype=bool),
        )
        np.testing.assert_allclose(scores_tie, np.array([0.0, 0.0, 0.0]))

        # Partial tie [low, high, high] -> ranks [1.0, 2.5, 2.5] -> [+100.0, -50.0, -50.0]
        scores_partial = _compute_volatility_market_score(
            dates_tie,
            np.array([1.0, 3.0, 3.0], dtype=np.float64),
            np.array([False, False, False], dtype=bool),
        )
        np.testing.assert_allclose(scores_partial, np.array([100.0, -50.0, -50.0]))

        # Discontinuity row excluded from cross-section; remaining m=1 stays NaN (never zero-filled)
        scores_single = _compute_volatility_market_score(
            pd.Series(["2026-07-10", "2026-07-10"]),
            np.array([1.5, 4.0], dtype=np.float64),
            np.array([False, True], dtype=bool),
        )
        self.assertTrue(np.isnan(scores_single).all())

        # Single-stock <252d frame -> volatility omitted, not zero-filled
        raw_one = _raw_kline(days=80)
        raw_one = raw_one[raw_one["stock_id"] == "2330"].reset_index(drop=True)
        feat_one, _ = build_kline_features(raw_one)
        self.assertTrue(feat_one["volatility20_market_score"].isna().all())
        view_one = _market_view(feat_one)
        self.assertEqual(view_one["drivers"], [])
        self.assertEqual(view_one["coverage_ratio"], 0.0)
        self.assertEqual(set(view_one["missing_factors"]), {"annual_high_proximity", "volatility", "theme_opportunity"})

    def test_quarantined_stock_emits_only_data_quality_fail_safe_and_suppresses_theme(self):
        raw = _raw_kline(days=260)
        # Inject >35% raw discontinuity on the final bar of 2330 to quarantine it
        mask_last = (raw["stock_id"] == "2330") & (raw["date"] == raw["date"].max())
        raw.loc[mask_last, ["open", "high", "low", "close"]] *= 1.60
        features, _ = build_kline_features(raw)
        stock = features[features["stock_id"] == "2330"]

        view = _market_view(stock)
        self.assertEqual(view["quality_status"], "quarantined")
        self.assertEqual([d["id"] for d in view["drivers"]], ["data_quality"])
        self.assertEqual(view["score"], 0.0)
        self.assertEqual(view["coverage_ratio"], 0.0)
        self.assertEqual(view["confidence"], "low")
        self.assertEqual(view["stance"], "bearish")
        self.assertEqual(view["tie_breaker"], {"used": "data_quality_fail_safe", "value": None})

        themed = _with_theme_opportunity(
            view,
            [{"name": "題材測試", "status": "confirmed_product_exposure", "confidence": 1.0}],
        )
        theme_driver = next(d for d in themed["drivers"] if d["id"] == "theme_opportunity")
        self.assertEqual(theme_driver["weight"], 0.0)
        self.assertEqual(theme_driver["note"], "suppressed_by_data_quality_quarantine")
        self.assertEqual(themed["score"], 0.0)
        self.assertEqual(themed["coverage_ratio"], 0.0)
        self.assertEqual(themed["confidence"], "low")
        self.assertEqual(themed["stance"], "bearish")

    def test_methodology_market_view_provenance_and_five_way_lockstep_invariants(self):
        from scripts.export_static_api import EXPECTED_STRATEGY_FAMILIES
        from scripts.ops.oci_pipeline import (
            EXPECTED_STRATEGY_FAMILY_IDS,
            EXPECTED_STRATEGY_MODEL_VERSION,
            LEGACY_STRATEGY_MODEL_VERSION,
        )
        from scripts.ops.oci_shadow_acceptance import (
            EXPECTED_STRATEGY_FAMILY_IDS as SHADOW_FAMILY_IDS,
        )

        # 5-way lockstep invariants & legacy v7 rollback preservation
        self.assertEqual(MODEL_VERSION, "open-data-strategy-research-v9")
        self.assertEqual(MODEL_VERSION, EXPECTED_STRATEGY_MODEL_VERSION)
        self.assertEqual(LEGACY_STRATEGY_MODEL_VERSION, "warrant-brother-open-data-v7")
        self.assertEqual(len(EXPECTED_STRATEGY_FAMILIES), 9)
        self.assertEqual(tuple(sorted(EXPECTED_STRATEGY_FAMILIES)), EXPECTED_STRATEGY_FAMILY_IDS)
        self.assertEqual(EXPECTED_STRATEGY_FAMILY_IDS, SHADOW_FAMILY_IDS)
        self.assertEqual(len(STRATEGIES), 28)
        self.assertEqual(sum(1 for item in STRATEGIES if item.id.endswith("_base")), 9)
        self.assertEqual(tuple(sorted({item.family for item in STRATEGIES})), EXPECTED_STRATEGY_FAMILY_IDS)

        # Build full payload on synthetic SQLite DB and verify methodology.market_view provenance
        from backend.database import Base
        import backend.models  # noqa: F401

        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        raw = _raw_kline(days=340, start="2024-01-02")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name) VALUES ('2330', '台積電'), ('2317', '鴻海')"))
            for row in raw.itertuples(index=False):
                conn.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                        "VALUES (:d, :s, :o, :h, :l, :c, :v)"
                    ),
                    {
                        "d": row.date.strftime("%Y-%m-%d"),
                        "s": row.stock_id,
                        "o": float(row.open),
                        "h": float(row.high),
                        "l": float(row.low),
                        "c": float(row.close),
                        "v": float(row.volume),
                    },
                )
        with Session(engine) as db:
            payload = build_strategy_lab_payload(db)

        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["model_version"], MODEL_VERSION)
        mv_meta = payload["methodology"]["market_view"]
        self.assertEqual(mv_meta["calibration_id"], MARKET_VIEW_CALIBRATION_ID)
        self.assertEqual(mv_meta["source_report"], "docs/reports/strategy_regression_analysis.md")
        self.assertEqual(mv_meta["ohlcv_weights"], MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS)
        self.assertEqual(mv_meta["total_weights"], _MARKET_VIEW_WEIGHTS)
        self.assertEqual(mv_meta["theme_overlay_max_weight"], _MARKET_VIEW_WEIGHTS["theme_opportunity"])
        self.assertEqual(
            mv_meta["zero_weighted_legacy_factors"],
            ["trend", "industry_relative_strength", "signed_volume"],
        )
        self.assertGreaterEqual(len(payload["stock_decisions"]), 2)
        for decision in payload["stock_decisions"]:
            driver_ids = {d["id"] for d in decision["market_view"]["drivers"]}
            self.assertTrue({"annual_high_proximity", "volatility"}.issubset(driver_ids))
            self.assertLessEqual(decision["market_view"]["coverage_ratio"], 1.0)

    def test_float64_discontinuity_precision_and_robust_selection_score_zero_loss_threshold(self):
        from backend.services.strategy_lab import _robust_selection_score

        dates = pd.bdate_range("2025-01-02", periods=6)
        rows = [
            {"stock_id": "2330", "date": dates[0], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"stock_id": "2330", "date": dates[1], "open": 135.0, "high": 136.0, "low": 134.0, "close": 135.0, "volume": 1000},
            {"stock_id": "2330", "date": dates[2], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"stock_id": "2330", "date": dates[3], "open": 135.000001, "high": 136.0, "low": 134.0, "close": 135.000001, "volume": 1000},
            {"stock_id": "2330", "date": dates[4], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"stock_id": "2330", "date": dates[5], "open": 64.999999, "high": 65.5, "low": 64.5, "close": 64.999999, "volume": 1000},
        ]
        feats, _ = build_kline_features(pd.DataFrame(rows))
        disc = feats["research_discontinuity"].tolist()
        self.assertFalse(disc[1])  # exact +35.0% is NOT quarantined
        self.assertTrue(disc[3])   # +35.000001% IS quarantined in float64
        self.assertTrue(disc[5])   # -35.000001% IS quarantined in float64

        base_m = {
            "sample_count": 60,
            "avg_return_pct": 1.0,
            "profit_factor": None,
            "sleeve_max_drawdown_pct": -1.0,
            "years_tested": 2,
            "positive_years": 2,
            "daily_t_stat": 1.0,
        }
        score_99_99 = _robust_selection_score({**base_m, "win_rate_pct": 99.99})
        score_100 = _robust_selection_score({**base_m, "win_rate_pct": 100.0})
        score_zero_pf = _robust_selection_score({**base_m, "win_rate_pct": 99.99, "profit_factor": 0.0})
        self.assertAlmostEqual(score_99_99, score_zero_pf, places=9)
        self.assertGreater(score_100 - score_99_99, 1.0)


if __name__ == "__main__":
    unittest.main()
