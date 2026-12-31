"""Regression & unit tests for Strategy Lab / Chip reconciliation and optimizer statistical gates."""
from __future__ import annotations

import math
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.database import Base
import backend.models  # noqa: F401
from backend.services.entry_signal import build_entry_signals, integrate_strategy_decision
from backend.services.strategy_lab import (
    ANNUAL_HIGH_PROXIMITY_CENTER,
    MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS,
    MARKET_VIEW_CALIBRATION_ID,
    STRATEGIES,
    _MARKET_VIEW_WEIGHTS,
    _apply_current_chip_confirmations,
    _current_signal_rows,
    _market_view,
    _stock_decision_rows,
    _with_theme_opportunity,
    build_kline_features,
    summarize_trades,
)
from backend.services.strategy_optimizer import (
    _newey_west_ic_stats,
    deflated_sharpe_probability,
)


def _multi_stock_kline(days: int = 265, start: str = "2024-01-02") -> pd.DataFrame:
    dates = pd.bdate_range(start, periods=days)
    rows: list[dict] = []
    for idx, d in enumerate(dates):
        # 1101: strong upside breakout rally (+1%..+6% surges, zero down days in last 20 bars)
        if idx < days - 20:
            c1 = 100.0 + idx * 0.05
        else:
            step = idx - (days - 20)
            c1 = 100.0 + (days - 20) * 0.05 + step * 3.5 + (2.0 if step % 2 == 0 else 0.5)
        rows.append(
            {"stock_id": "1101", "date": d, "open": c1 * 0.99, "high": c1 * 1.01, "low": c1 * 0.985, "close": c1, "volume": 2000.0}
        )

        # 2201: quiet flat/mild oscillation near 0.75 of 52w high
        if idx == 80:
            c2, h2 = 150.0, 200.0
        else:
            c2 = 150.0 + (1.2 if idx % 2 == 0 else -1.2)
            h2 = c2 + 0.3
        rows.append(
            {"stock_id": "2201", "date": d, "open": c2, "high": h2, "low": c2 - 0.3, "close": c2, "volume": 1500.0}
        )

        # 3301: crashing stock with violent negative swings well below 52w high
        if idx == 80:
            c3, h3 = 200.0, 200.0
        elif idx < days - 20:
            c3, h3 = 140.0, 142.0
        else:
            step = idx - (days - 20)
            c3 = max(55.0, 140.0 - step * 3.0 + (2.0 if step % 2 == 0 else -5.0))
            h3 = c3 + 1.0
        rows.append(
            {"stock_id": "3301", "date": d, "open": c3 * 1.01, "high": h3, "low": c3 * 0.98, "close": c3, "volume": 1800.0}
        )
    return pd.DataFrame(rows)


class MarketViewDownsideVolTests(unittest.TestCase):
    def test_downside_semi_volatility_does_not_punish_upside_breakouts(self) -> None:
        features, _ = build_kline_features(_multi_stock_kline(days=265))
        v_rally = _market_view(features[features["stock_id"] == "1101"])
        v_crash = _market_view(features[features["stock_id"] == "3301"])

        self.assertEqual(MARKET_VIEW_CALIBRATION_ID, "mv_ahp_downside_vol_v2")
        self.assertEqual(ANNUAL_HIGH_PROXIMITY_CENTER, 0.75)
        self.assertEqual(MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS, {"annual_high_proximity": 0.60, "volatility": 0.40})
        self.assertAlmostEqual(sum(_MARKET_VIEW_WEIGHTS.values()), 1.0, places=12)

        # Upside breakout stock (high symmetric vol, ~0 downside vol, at 52w high) MUST be strongly bullish!
        d_rally = {d["id"]: d for d in v_rally["drivers"]}
        d_crash = {d["id"]: d for d in v_crash["drivers"]}
        self.assertEqual(v_rally["stance"], "bullish")
        self.assertGreater(d_rally["volatility"]["score"], 50.0)
        self.assertEqual(d_rally["volatility"]["components"]["volatility_basis"], "downside_semi_volatility_20d")
        self.assertEqual(v_rally["conviction"], "high")
        self.assertEqual(v_rally["factor_scope"], "ohlcv_trend_defense")
        self.assertEqual(v_rally["horizon_label"], "5–20日量價防禦")

        # Crashing stock MUST be strongly bearish with low downside-vol rank
        self.assertEqual(v_crash["stance"], "bearish")
        self.assertLess(d_crash["volatility"]["score"], -50.0)
        self.assertEqual(v_crash["conviction"], "high")

    def test_confidence_capped_below_high_without_annual_high252_even_with_theme(self) -> None:
        features, _ = build_kline_features(_multi_stock_kline(days=80))
        short_view = _market_view(features[features["stock_id"] == "1101"])
        self.assertIn("annual_high_proximity", short_view["missing_factors"])
        self.assertNotEqual(short_view["confidence"], "high")
        self.assertEqual(short_view["confidence"], "medium")

        themed = _with_theme_opportunity(
            short_view,
            [{"name": "測試題材", "status": "confirmed_product_exposure", "confidence": 1.0}],
        )
        self.assertNotEqual(themed["confidence"], "high")
        self.assertEqual(themed["confidence"], "medium")
        self.assertEqual(themed["factor_scope"], "ohlcv_trend_defense")

    def test_low_conviction_band_for_near_zero_scores(self) -> None:
        features, _ = build_kline_features(_multi_stock_kline(days=265))
        # Mid stock 2201 sits at ~0.75 of 52w high and median downside vol -> near-zero score -> low conviction
        v_mid = _market_view(features[features["stock_id"] == "2201"])
        self.assertIn(v_mid["stance"], {"bullish", "bearish"})
        self.assertLess(abs(v_mid["score"]), 15.0)
        self.assertEqual(v_mid["conviction"], "low")


class InactiveWatchFamilyAndExecutionAlignmentTests(unittest.TestCase):
    def test_inactive_bearish_stock_not_overextended_avoids_false_distribution_warning(self) -> None:
        row_calm_bear = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": pd.Timestamp("2026-12-24"),
                    "close": 100.0,
                    "ma20": 101.0,
                    "ma60": 102.0,
                    "ma120": 103.0,
                    "ma20_gap_pct": -1.0,
                    "ret5_pct": -1.5,
                    "volume_ratio": 1.0,
                    "day_return_pct": -0.5,
                    "ret126_market_pct": 0.4,
                    "trend_regime": "bear",
                    "regime": "bear_normal_vol",
                    "research_segment_id": 0,
                    "research_segment_position": 200,
                    "research_discontinuity": False,
                    "research_current_stale": False,
                    "research_latest_bar_lag_days": 0,
                }
            ]
        )
        row_overext_bear = row_calm_bear.copy()
        row_overext_bear["stock_id"] = "2317"
        row_overext_bear["ma20_gap_pct"] = 9.5
        row_overext_bear["ret5_pct"] = 7.2
        feats = pd.concat([row_calm_bear, row_overext_bear], ignore_index=True)

        bear_mv = {
            "stance": "bearish",
            "score": -35.0,
            "confidence": "medium",
            "conviction": "high",
            "coverage_ratio": 0.90,
            "drivers": [],
            "quality_status": "usable",
            "quality": {"status": "usable", "reason_codes": []},
        }
        empty_trades = pd.DataFrame(columns=["stock_id", "strategy_id", "family", "optimized", "return_pct"])
        families = {fam: {"metrics": summarize_trades(pd.DataFrame())} for fam in {s.family for s in STRATEGIES}}
        decisions = _stock_decision_rows(
            feats,
            [],
            empty_trades,
            families,
            {"2330": "台積電", "2317": "鴻海"},
            market_views={"2330": bear_mv, "2317": bear_mv},
        )
        by_sid = {d["stock_id"]: d for d in decisions}
        self.assertNotEqual(by_sid["2330"]["family"], "distribution_warning")
        self.assertEqual(by_sid["2330"]["family"], "ma20_pullback")
        self.assertEqual(by_sid["2317"]["family"], "distribution_warning")

    def test_next_open_hold20_families_never_fabricate_ma20_pullback_bands(self) -> None:
        features, _ = build_kline_features(_multi_stock_kline(days=265))
        latest_idx = features[features["stock_id"] == "1101"].index[-1]
        for strategy_id, fam in (
            ("persistent_momentum_hold20", "persistent_momentum"),
            ("signed_volume_confirmed_hold20", "signed_volume_continuation"),
        ):
            with self.subTest(strategy_id=strategy_id):
                masks = {d.id: pd.Series(False, index=features.index) for d in STRATEGIES}
                masks[strategy_id].loc[latest_idx] = True
                family_payloads = {
                    fam: {
                        "direction": "long",
                        "status": "ready",
                        "selections": [{"test_year": 2025, "selected_strategy_id": strategy_id}],
                        "metrics": {"status": "ready", "sample_count": 80, "avg_return_pct": 0.6, "profit_factor": 1.2},
                    }
                }
                row = _current_signal_rows(features, masks, pd.DataFrame(), family_payloads, {"1101": "台泥"})[0]
                self.assertEqual(row["decision"], "wait_entry_open")
                self.assertEqual(row["entry"]["range"], [])
                self.assertIsNone(row["exit"]["stop"])
                self.assertTrue(row["exit"]["backtest_rule_aligned"])
                self.assertEqual(row["research_execution"]["entry_timing"], "next_trading_day_open")
                self.assertIsNotNone(row["research_execution"]["reference_close_stop"])


class HardenedChipConfirmationAndExitAlertTests(unittest.TestCase):
    def test_stale_tdcc_never_deadlocks_active_long_when_capital_flow_passes(self) -> None:
        base = {"stock_id": "6285", "decision": "wait_entry_open", "chase": "do_not_chase", "is_active_signal": True}
        with patch(
            "backend.services.strategy_lab.bulk_branch_nets",
            return_value={"6285": {5: 2500.0, "main_5d_vol_pct": 3.5}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"6285": {"available": False, "tdcc_stale": True, "tdcc_date": "2026-11-06", "small_people_change": None}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"6285": {"delta": None, "tdcc_stale": True, "tdcc_date": "2026-11-06"}},
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={"6285": {"net_2d_lots": 500.0, "trust_2d_vol_pct": 2.0, "is_fresh": True}},
        ), patch(
            "backend.services.strategy_lab.bulk_institutional_5d_net",
            return_value={"6285": {"inst_5d_net_lots": 12000.0, "inst_5d_vol_pct": 6.0, "is_fresh": True}},
        ):
            res = _apply_current_chip_confirmations(None, date(2026, 12, 24), [base])[0]

        self.assertEqual(res["decision"], "wait_entry_open")
        self.assertEqual(res["final_decision"], "wait_entry_open")
        self.assertEqual(res["chip_confirmation"]["status"], "pass")
        self.assertTrue(res["chip_confirmation"]["tdcc_stale"])
        self.assertEqual(res["chip_confirmation"]["required_count"], 1)
        self.assertEqual(res["chip_confirmation"]["pass_count"], 1)

    def test_fresh_institutional_flow_passes_despite_tiny_negative_branch_noise(self) -> None:
        base = {"stock_id": "2006", "decision": "buy_on_confirmation", "chase": "chase_allowed", "is_active_signal": True}
        with patch(
            "backend.services.strategy_lab.bulk_branch_nets",
            return_value={"2006": {5: -23.0, "main_5d_vol_pct": -0.2}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_structure",
            return_value={"2006": {"available": True, "tdcc_stale": False, "tdcc_date": "2026-12-18", "small_people_change": -120}},
        ), patch(
            "backend.services.strategy_lab.bulk_custodian_change",
            return_value={"2006": {"delta": -300, "tdcc_stale": False, "tdcc_date": "2026-12-18"}},
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={},
        ), patch(
            "backend.services.strategy_lab.bulk_institutional_5d_net",
            return_value={"2006": {"inst_5d_net_lots": 3700.0, "inst_5d_vol_pct": 4.2, "is_fresh": True}},
        ):
            res = _apply_current_chip_confirmations(None, date(2026, 12, 24), [base])[0]

        self.assertEqual(res["decision"], "buy_on_confirmation")
        self.assertEqual(res["chip_confirmation"]["status"], "pass")
        self.assertEqual(res["chip_confirmation"]["pass_count"], 2)
        self.assertEqual(res["chip_confirmation"]["required_count"], 2)

    def test_exit_alert_ignores_tiny_or_stale_selling_and_fires_on_meaningful_vol_pct(self) -> None:
        items = [
            {"stock_id": "6278", "decision": "wait_for_signal", "is_active_signal": False, "family": "ma20_pullback"},
            {"stock_id": "2801", "decision": "wait_for_signal", "is_active_signal": False, "family": "ma20_pullback"},
            {"stock_id": "9999", "decision": "wait_for_signal", "is_active_signal": False, "family": "ma20_pullback"},
        ]
        with patch(
            "backend.services.strategy_lab.bulk_branch_nets",
            return_value={
                "6278": {5: -1.0, "main_5d_vol_pct": -0.05},  # tiny noise -> must NOT fire
                "2801": {5: -8000.0, "main_5d_vol_pct": -4.5},  # meaningful -> MUST fire
                "9999": {5: -500.0, "main_5d_vol_pct": -3.0},  # trust stale -> must NOT fire
            },
        ), patch("backend.services.strategy_lab.bulk_custodian_structure", return_value={}), patch(
            "backend.services.strategy_lab.bulk_custodian_change", return_value={}
        ), patch(
            "backend.services.strategy_lab.bulk_trust_metrics",
            return_value={
                "6278": {"net_2d_lots": -1.0, "trust_2d_vol_pct": -0.02, "is_fresh": True},
                "2801": {"net_2d_lots": -5000.0, "trust_2d_vol_pct": -3.2, "is_fresh": True},
                "9999": {"net_2d_lots": -400.0, "trust_2d_vol_pct": -2.5, "is_fresh": False},
            },
        ), patch("backend.services.strategy_lab.bulk_institutional_5d_net", return_value={}):
            res = {r["stock_id"]: r for r in _apply_current_chip_confirmations(None, date(2026, 12, 24), items)}

        self.assertFalse(res["6278"]["exit_alert"]["triggered"])
        self.assertEqual(res["6278"]["final_decision"], "wait_for_signal")

        self.assertTrue(res["2801"]["exit_alert"]["triggered"])
        self.assertEqual(res["2801"]["final_decision"], "avoid_or_reduce")
        self.assertEqual(res["2801"]["family"], "ma20_pullback")

        self.assertFalse(res["9999"]["exit_alert"]["triggered"])
        self.assertEqual(res["9999"]["final_decision"], "wait_for_signal")


class EntrySignalReconciliationTests(unittest.TestCase):
    def test_wait_pullback_vetoed_when_expensive_or_low_setup_score(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        dates = pd.bdate_range("2026-10-01", periods=30)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('6590', '普鴻', '資訊服務')"))
            for idx, d in enumerate(dates):
                c = 150.0 + (idx % 3 - 1) * 0.5
                conn.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) "
                        "VALUES (:d, '6590', :o, :h, :l, :c, 1000, 150.0, 0.1)"
                    ),
                    {"d": str(d.date()), "o": c, "h": c + 1.0, "l": c - 1.0, "c": c},
                )
        raw_decision = {
            "stock_id": "6590",
            "decision": "wait_pullback",
            "chase": "pullback_only",
            "entry": {"range": [148.0, 152.0], "valid_bars": 3},
            "exit": {"stop": 140.0, "targets": [165.0], "time_stop_days": 10},
            "risk_reward": 1.8,
        }
        val_map = {"6590": {"tier": "瘋狂", "status": "ok_own_pe", "eps_grade": "無"}}
        with Session(engine) as db:
            payload = build_entry_signals(
                db,
                stock_ids=["6590"],
                as_of=dates[-1].date(),
                strategy_decisions={"6590": raw_decision},
                valuation_map=val_map,
                use_nature_cache=False,
            )
        engine.dispose()

        entry_item = payload["items"][0]
        self.assertEqual(entry_item["action"], "等待綜合條件確認")
        self.assertEqual(entry_item["suggest_buy_range"], [])
        self.assertIsNone(entry_item["suggest_stop_loss"])
        merged = integrate_strategy_decision(raw_decision, entry_item)
        self.assertEqual(merged["final_decision"], "wait_integrated_confirmation")
        self.assertEqual(merged["entry"]["range"], [])
        self.assertIsNone(merged["exit"]["stop"])

    def test_recalibrated_setup_score_rewards_eps_grade_and_20d_inst_flow_over_value_trap(self) -> None:
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        dates = pd.bdate_range("2026-10-01", periods=30)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES "
                    "('2330', '台積電', '半導體'), ('9901', '價值陷阱', '其他')"
                )
            )
            for idx, d in enumerate(dates):
                ds = str(d.date())
                # 2330: smooth uptrend, healthy breakout (+3.5% on last day), steady Foreign+Trust buying
                c_good = 100.0 + idx * 0.6 + (3.5 if idx == len(dates) - 1 else 0.0)
                conn.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) "
                        "VALUES (:d, '2330', :o, :h, :l, :c, 2000, :m20, 0.4)"
                    ),
                    {"d": ds, "o": c_good * 0.99, "h": c_good * 1.01, "l": c_good * 0.985, "c": c_good, "m20": c_good * 0.96},
                )
                conn.execute(
                    text(
                        "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) "
                        "VALUES (:d, '2330', 'Investment_Trust', 120000, 10000)"
                    ),
                    {"d": ds},
                )
                # 9901: downtrend below MA20 with heavy institutional selling despite '特價' valuation
                c_bad = 100.0 - idx * 0.8 + (3.0 if idx % 2 == 0 else -4.0)
                conn.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) "
                        "VALUES (:d, '9901', :o, :h, :l, :c, 2000, :m20, -0.5)"
                    ),
                    {"d": ds, "o": c_bad * 1.01, "h": c_bad * 1.02, "l": c_bad * 0.98, "c": c_bad, "m20": c_bad * 1.08},
                )
                conn.execute(
                    text(
                        "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) "
                        "VALUES (:d, '9901', 'Foreign_Investor', 10000, 150000)"
                    ),
                    {"d": ds},
                )
        val_map = {
            "2330": {"tier": "合理", "eps_grade": "S", "status": "ok_own_pe"},
            "9901": {"tier": "特價", "eps_grade": "無", "status": "ok_own_pe"},
        }
        with Session(engine) as db:
            payload = build_entry_signals(
                db,
                stock_ids=["2330", "9901"],
                as_of=dates[-1].date(),
                valuation_map=val_map,
                use_nature_cache=False,
            )
        engine.dispose()

        by_sid = {x["stock_id"]: x for x in payload["items"]}
        self.assertGreater(by_sid["2330"]["setup_score"], by_sid["9901"]["setup_score"] + 25.0)
        self.assertGreater(by_sid["2330"]["institutional_net_20d_vol_pct"], 0.0)
        self.assertLess(by_sid["9901"]["institutional_net_20d_vol_pct"], 0.0)
        self.assertEqual(by_sid["2330"]["institutional_net_8d"], by_sid["2330"]["institutional_net_5d"])


class OptimizerStatisticalGateTests(unittest.TestCase):
    def test_newey_west_deflates_autocorrelated_ic_and_dsr_effective_sample_size(self) -> None:
        rng = np.random.default_rng(42)
        # Construct strongly autocorrelated AR(1) overlapping-like IC series (phi=0.8)
        n = 500
        eps = rng.normal(0.0, 0.05, size=n)
        s = np.empty(n, dtype=np.float64)
        s[0] = 0.04 + eps[0]
        for i in range(1, n):
            s[i] = 0.04 * (1.0 - 0.8) + 0.8 * s[i - 1] + eps[i]

        naive_t = float(s.mean()) / float(np.std(s, ddof=1)) * math.sqrt(n)
        nw_t, nw_ir, eff_n = _newey_west_ic_stats(s, max_lag=5)
        self.assertIsNotNone(nw_t)
        self.assertIsNotNone(nw_ir)
        self.assertLess(nw_t, naive_t)
        self.assertLess(eff_n, n * 0.6)

        dsr_naive = deflated_sharpe_probability(s, total_trials=289)
        dsr_nw = deflated_sharpe_probability(s, total_trials=289, effective_sample_size=eff_n, sr_var_trials=0.05)
        self.assertLess(dsr_nw, dsr_naive)


if __name__ == "__main__":
    unittest.main()
