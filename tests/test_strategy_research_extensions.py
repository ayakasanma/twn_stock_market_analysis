from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal

from backend.services.strategy_lab import (
    ROUND_TRIP_COST_PCT,
    SLIPPAGE_BPS_PER_SIDE,
    STRATEGIES,
    _current_signal_rows,
    build_kline_features,
    evaluate_strategy_records,
    strategy_masks,
)


REVERSION_IDS = ("trend_filtered_reversion_base", "trend_filtered_reversion_deep")
ANNUAL_HIGH_IDS = ("annual_high_proximity_base", "annual_high_proximity_tight")
EXTENSION_IDS = (*REVERSION_IDS, *ANNUAL_HIGH_IDS)
NEW_FEATURES = ("ma120_20d_ago", "annual_high252")


def _raw_kline(
    days: int = 340,
    *,
    start: str | pd.Timestamp = "2023-01-02",
    stock_ids: tuple[str, ...] = ("2330", "2317"),
    price_base: float = 100.0,
) -> pd.DataFrame:
    rows = []
    for stock_number, stock_id in enumerate(stock_ids):
        for offset, trade_date in enumerate(pd.bdate_range(start, periods=days)):
            close = price_base + stock_number * 30.0 + offset * 0.2
            rows.append(
                {
                    "stock_id": stock_id,
                    "date": trade_date,
                    "open": close - 0.2,
                    "high": close + 0.8,
                    "low": close - 0.9,
                    "close": close,
                    "volume": 1000.0,
                }
            )
    return pd.DataFrame(rows)


def _mask_features(**overrides: float | bool) -> pd.DataFrame:
    """A fully observed row, independent of feature-window construction."""
    row = {
        "stock_id": "2330",
        "date": pd.Timestamp("2026-07-10"),
        "open": 101.0,
        "high": 102.0,
        "low": 99.0,
        "close": 100.0,
        "volume": 500.0,
        "ma5": 101.0,
        "ma20": 100.0,
        "ma60": 95.0,
        "ma120": 90.0,
        "ma120_20d_ago": 89.0,
        "ma20_slope_pct": 0.2,
        "ma20_gap_pct": 0.0,
        "prior60_high": 102.0,
        "prior20_high": 102.0,
        "prior20_low": 80.0,
        "breakout_extension_atr": -0.5,
        "technical_market_view_score": 0.0,
        "volume_ratio": 1.0,
        "prev_boll_width_pct": 8.0,
        "boll_upper": 103.0,
        "ma_gap_q10": -5.0,
        "day_return_pct": -1.0,
        "ret5_pct": -3.0,
        "ret20_pct": 3.0,
        "positive_months_6": 4.0,
        "ret126_market_pct": 0.5,
        "signed_volume20": 0.0,
        "median20_traded_value_million": 20.0,
        "annual_high252": 100.0,
        "trend_regime": "bull",
        "research_discontinuity": False,
    }
    row.update(overrides)
    return pd.DataFrame([row])


def _empty_masks(features: pd.DataFrame) -> dict[str, pd.Series]:
    return {definition.id: pd.Series(False, index=features.index) for definition in STRATEGIES}


def _family_evidence(strategy_id: str, *, passing: bool = True) -> dict[str, dict]:
    definition = next(item for item in STRATEGIES if item.id == strategy_id)
    return {
        definition.family: {
            "direction": "long",
            "status": "ready",
            "selections": [{"test_year": 2026, "selected_strategy_id": strategy_id}],
            "metrics": {
                "status": "ready",
                "sample_count": 80,
                "avg_return_pct": 0.8 if passing else -0.2,
                "profit_factor": 1.2 if passing else 0.8,
                "win_rate_pct": 52.0,
            },
        }
    }


class StrategyResearchExtensionMaskTests(unittest.TestCase):
    def test_families_and_predeclared_time_exit_parameters_are_registered(self):
        definitions = {item.id: item for item in STRATEGIES}
        self.assertTrue(set(EXTENSION_IDS).issubset(definitions))
        masks = strategy_masks(_mask_features())
        for strategy_id in EXTENSION_IDS:
            with self.subTest(strategy_id=strategy_id):
                definition = definitions[strategy_id]
                reversion = strategy_id in REVERSION_IDS
                self.assertEqual(
                    definition.family,
                    "trend_filtered_reversion" if reversion else "annual_high_proximity",
                )
                self.assertEqual(definition.direction, "long")
                self.assertEqual(definition.exit_policy, "time_or_emergency_stop")
                self.assertEqual(definition.primary_horizon, 10 if reversion else 20)
                self.assertEqual(definition.stop_pct, 8.0 if reversion else 12.0)
                self.assertEqual(definition.target_pct, 0.0)
                self.assertEqual(definition.cooldown_days, 10 if reversion else 20)
                self.assertTrue(definition.source_urls)
                self.assertEqual(masks[strategy_id].index.tolist(), [0])

    def test_reversion_thresholds_include_boundaries_and_exclude_a_crash(self):
        for ret5, expected in (
            (-2.999, (False, False)),
            (-3.0, (True, False)),
            (-4.999, (True, False)),
            (-5.0, (True, True)),
            (-10.0, (True, True)),
            (-10.001, (False, False)),
            (np.nan, (False, False)),
        ):
            with self.subTest(ret5_pct=ret5):
                masks = strategy_masks(_mask_features(ret5_pct=ret5))
                self.assertEqual(tuple(bool(masks[key].iloc[0]) for key in REVERSION_IDS), expected)

    def test_reversion_requires_long_trend_and_rising_120_day_average(self):
        for overrides in (
            {"close": 90.0},
            {"ma60": 90.0},
            {"ma120_20d_ago": 90.0},
            {"ma120_20d_ago": np.nan},
            {"ma120": np.nan},
            {"ma60": np.nan},
        ):
            with self.subTest(overrides=overrides):
                masks = strategy_masks(_mask_features(ret5_pct=-5.0, **overrides))
                self.assertFalse(any(bool(masks[key].iloc[0]) for key in REVERSION_IDS))

    def test_annual_high_thresholds_include_95_and_98_percent(self):
        for close, expected in (
            (94.999, (False, False)),
            (95.0, (True, False)),
            (97.999, (True, False)),
            (98.0, (True, True)),
            (100.0, (True, True)),
        ):
            with self.subTest(close=close):
                features = _mask_features(close=close, ma60=92.0, ma120=90.0)
                masks = strategy_masks(features)
                self.assertEqual(tuple(bool(masks[key].iloc[0]) for key in ANNUAL_HIGH_IDS), expected)

    def test_annual_high_requires_valid_observed_high_and_long_trend(self):
        for overrides in (
            {"annual_high252": np.nan},
            {"annual_high252": 0.0},
            {"annual_high252": -100.0},
            {"annual_high252": np.inf},
            {"ma60": 100.0},
            {"ma120": 95.0},
            {"ma60": np.nan},
            {"ma120": np.nan},
        ):
            with self.subTest(overrides=overrides):
                masks = strategy_masks(_mask_features(**overrides))
                self.assertFalse(any(bool(masks[key].iloc[0]) for key in ANNUAL_HIGH_IDS))

    def test_both_families_require_liquidity_and_no_discontinuity(self):
        for overrides in (
            {"volume": 499.999},
            {"volume": np.nan},
            {"median20_traded_value_million": 19.999},
            {"median20_traded_value_million": np.nan},
            {"research_discontinuity": True},
        ):
            with self.subTest(overrides=overrides):
                masks = strategy_masks(_mask_features(ret5_pct=-5.0, **overrides))
                self.assertFalse(any(bool(masks[key].iloc[0]) for key in EXTENSION_IDS))
        masks = strategy_masks(_mask_features(ret5_pct=-5.0))
        self.assertTrue(all(bool(masks[key].iloc[0]) for key in EXTENSION_IDS))


class StrategyResearchExtensionPointInTimeTests(unittest.TestCase):
    def test_features_require_complete_windows_without_cross_stock_history(self):
        raw = _raw_kline(days=260)
        features, _ = build_kline_features(raw)
        masks = strategy_masks(features)
        for stock_id, group in features.groupby("stock_id", sort=False):
            with self.subTest(stock_id=stock_id):
                self.assertTrue(group.iloc[:139]["ma120_20d_ago"].isna().all())
                self.assertAlmostEqual(
                    float(group.iloc[139]["ma120_20d_ago"]),
                    float(group.iloc[:120]["close"].mean()),
                    places=4,
                )
                self.assertTrue(group.iloc[:251]["annual_high252"].isna().all())
                self.assertAlmostEqual(
                    float(group.iloc[251]["annual_high252"]),
                    float(group.iloc[:252]["high"].max()),
                    places=4,
                )
                for strategy_id in REVERSION_IDS:
                    self.assertFalse(masks[strategy_id].loc[group.index[:139]].any())
                for strategy_id in ANNUAL_HIGH_IDS:
                    self.assertFalse(masks[strategy_id].loc[group.index[:251]].any())

    def test_new_features_restart_at_research_segment_boundary(self):
        before = _raw_kline(days=300, stock_ids=("2330",), price_base=300.0)
        after = _raw_kline(
            days=260,
            start=pd.Timestamp(before["date"].max()) + pd.Timedelta(days=30),
            stock_ids=("2330",),
            price_base=100.0,
        )
        raw = pd.concat([before, after], ignore_index=True)
        features, _ = build_kline_features(raw)
        segment = features[features["research_segment_id"] == 1]
        self.assertEqual(len(segment), len(after))
        self.assertTrue(bool(segment.iloc[0]["research_discontinuity"]))
        self.assertTrue(segment.iloc[:139]["ma120_20d_ago"].isna().all())
        self.assertAlmostEqual(
            float(segment.iloc[139]["ma120_20d_ago"]),
            float(after.iloc[:120]["close"].mean()),
            places=4,
        )
        self.assertTrue(segment.iloc[:251]["annual_high252"].isna().all())
        self.assertAlmostEqual(
            float(segment.iloc[251]["annual_high252"]),
            float(after.iloc[:252]["high"].max()),
            places=4,
        )
        self.assertLess(float(segment.iloc[251]["annual_high252"]), float(before["high"].min()))
        masks = strategy_masks(features)
        for strategy_id in REVERSION_IDS:
            self.assertFalse(masks[strategy_id].loc[segment.index[:139]].any())
        for strategy_id in ANNUAL_HIGH_IDS:
            self.assertFalse(masks[strategy_id].loc[segment.index[:251]].any())

    def test_future_rows_do_not_change_new_historical_features_or_masks(self):
        raw = _raw_kline()
        base, _ = build_kline_features(raw)
        last_date = pd.Timestamp(raw["date"].max())
        future = _raw_kline(days=25, start=last_date + pd.Timedelta(days=1), price_base=1000.0)
        expanded, _ = build_kline_features(pd.concat([raw, future], ignore_index=True))
        historical = expanded[expanded["date"] <= last_date]
        columns = ["stock_id", "date", *NEW_FEATURES]
        assert_frame_equal(
            base[columns].reset_index(drop=True),
            historical[columns].reset_index(drop=True),
            check_dtype=False,
        )
        base_masks = strategy_masks(base)
        expanded_masks = strategy_masks(expanded)
        for strategy_id in EXTENSION_IDS:
            with self.subTest(strategy_id=strategy_id):
                self.assertEqual(
                    base_masks[strategy_id].fillna(False).tolist(),
                    expanded_masks[strategy_id].loc[historical.index].fillna(False).tolist(),
                )
        # Feature construction must not downcast or otherwise rewrite raw prices.
        raw_columns = ["stock_id", "date", "open", "high", "low", "close", "volume"]
        expected = raw.sort_values(["stock_id", "date"]).reset_index(drop=True)
        assert_frame_equal(base[raw_columns].reset_index(drop=True), expected[raw_columns])


class StrategyResearchExtensionExecutionTests(unittest.TestCase):
    def test_new_strategies_enter_next_open_deduct_costs_and_keep_the_time_horizon(self):
        dates = pd.bdate_range("2025-01-02", periods=25)
        features = pd.DataFrame(
            {
                "stock_id": ["2330"] * len(dates),
                "date": dates,
                "open": [100.0] + [102.0] * 24,
                # This would trigger a bracket or peak-trailing exit, which
                # these predeclared time/emergency variants must not use.
                "high": [101.0] + [140.0] * 24,
                "low": [99.0] + [100.0] * 24,
                "close": [100.0] + [105.0 + offset * 0.1 for offset in range(1, 25)],
                "volume": [1000.0] * len(dates),
                "regime": ["bull_normal_vol"] * len(dates),
            }
        )
        definitions = {item.id: item for item in STRATEGIES}
        for strategy_id in EXTENSION_IDS:
            with self.subTest(strategy_id=strategy_id):
                masks = _empty_masks(features)
                masks[strategy_id].iloc[0] = True
                with patch("backend.services.strategy_lab.strategy_masks", return_value=masks):
                    trades, skipped = evaluate_strategy_records(features)
                self.assertEqual(len(trades), 1)
                trade = trades.iloc[0]
                horizon = definitions[strategy_id].primary_horizon
                self.assertEqual(trade["entry_date"], str(dates[1].date()))
                self.assertEqual(trade["exit_date"], str(dates[horizon].date()))
                self.assertEqual(trade["exit_reason"], "time_stop")
                slip = SLIPPAGE_BPS_PER_SIDE / 10000.0
                exit_close = float(features.iloc[horizon]["close"])
                expected = (exit_close * (1.0 - slip) / (102.0 * (1.0 + slip)) - 1.0) * 100.0
                expected -= ROUND_TRIP_COST_PCT
                self.assertAlmostEqual(float(trade["return_pct"]), expected, places=10)
                self.assertTrue(all(value == 0 for value in skipped.values()))

    def test_current_plan_waits_for_unknown_open_instead_of_inventing_pullback_prices(self):
        features, _ = build_kline_features(_raw_kline())
        latest_index = features[features["stock_id"] == "2330"].index[-1]
        for strategy_id in EXTENSION_IDS:
            with self.subTest(strategy_id=strategy_id):
                masks = _empty_masks(features)
                masks[strategy_id].loc[latest_index] = True
                family_payloads = _family_evidence(strategy_id)
                rows = _current_signal_rows(
                    features,
                    masks,
                    pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
                    family_payloads,
                    {"2330": "台積電"},
                )
                self.assertEqual(len(rows), 1)
                row = rows[0]
                definition = next(item for item in STRATEGIES if item.id == strategy_id)
                self.assertEqual(row["strategy_id"], strategy_id)
                self.assertEqual(row["family"], definition.family)
                self.assertEqual(row["decision"], "wait_entry_open")
                self.assertEqual(row["technical_decision"], "wait_entry_open")
                self.assertTrue(row["evidence_gate"]["actionable"])
                self.assertEqual(row["entry"]["range"], [])
                self.assertIsNone(row["exit"]["stop"])
                self.assertEqual(row["exit"]["targets"], [])
                self.assertIsNone(row["exit"]["trailing_stop_pct"])
                self.assertIsNone(row["risk_reward"])
                self.assertEqual(row["exit"]["time_stop_days"], definition.primary_horizon)
                self.assertEqual(row["exit"]["policy"], "time_or_emergency_stop")
                self.assertEqual(row["backtest"]["walk_forward_market"]["sample_count"], 80)

    def test_negative_evidence_still_vetoes_new_family_current_plans(self):
        features, _ = build_kline_features(_raw_kline())
        latest_index = features[features["stock_id"] == "2330"].index[-1]
        for strategy_id in EXTENSION_IDS:
            with self.subTest(strategy_id=strategy_id):
                masks = _empty_masks(features)
                masks[strategy_id].loc[latest_index] = True
                rows = _current_signal_rows(
                    features,
                    masks,
                    pd.DataFrame(columns=["stock_id", "strategy_id", "return_pct"]),
                    _family_evidence(strategy_id, passing=False),
                    {"2330": "台積電"},
                )
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["decision"], "wait_backtest_evidence")
                self.assertFalse(row["evidence_gate"]["actionable"])
                self.assertEqual(row["entry"]["range"], [])
                self.assertIsNone(row["exit"]["stop"])
                self.assertEqual(row["exit"]["targets"], [])
                self.assertIsNone(row["exit"]["time_stop_days"])


if __name__ == "__main__":
    unittest.main()
