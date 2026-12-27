from __future__ import annotations

import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.branch_classifier import key_branch_stocks
from backend.services.db_migrations import ensure_etf_tables, ensure_valuation_tables, run_migrations
from backend.services.entry_signal import _reconcile_tranches, build_entry_signals
from backend.services.etf_holdings_loader import (
    etf_overview,
    etf_recommendations,
    stock_etf_reverse_lookup,
)
from backend.services.etf_toolkit import _performance_payload
from backend.services.key_branch_analyzer import (
    _branch_vwap,
    _overnight_flip_rate,
    analyze_stock_key_branches,
)
from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.pattern_detector import (
    detect_double_top_bottom,
    detect_head_and_shoulders,
    detect_triangle,
    detect_wedge,
)
from backend.services.pattern_ranker import _latest_kline_date, rebuild_pattern_rank_cache
from backend.services.screening_bulk import (
    bulk_custodian_structure,
    bulk_kline_on_date,
    bulk_price_change_pct,
    bulk_trust_metrics,
)
from backend.services.screening_engine import generate_signal, screening_rising_storm
from backend.services.strategy_lab import (
    STRATEGIES,
    _current_signal_rows,
    _managed_exit,
    _managed_exit_arrays,
    _robust_selection_score,
    build_kline_features,
    build_strategy_lab_payload,
    evaluate_strategy_records,
    strategy_masks,
    summarize_trades,
    walk_forward_family,
)
from backend.services.valuation_engine import (
    _next_quarters,
    build_monthly_pe,
    estimate_eps,
    rebuild_valuation_snapshot,
    robust_six_anchors,
)
from backend.services.valuation_inputs import (
    _extract_candidate_stock_id,
    _roc_date,
    latest_capital,
)
from scripts.export_strategy_research import create_read_only_engine, export_strategy_research


def _bar(day_idx: int, o: float, h: float, l: float, c: float, v: int = 1000) -> dict:
    d = (date(2025, 1, 2) + timedelta(days=day_idx)).isoformat()
    return {"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v}


class StrategyLabRegressionTests(unittest.TestCase):
    def test_annual_high_proximity_preserves_float64_precision(self):
        dates = pd.bdate_range("2024-01-02", periods=260)
        rows = []
        for idx, d in enumerate(dates):
            # Non-binary float (137.45) previously rounded down in float32, pushing close/annual_high252 > 1.0.
            c = 100.0 + idx * 0.14 if idx < 259 else 137.45
            rows.append(
                {
                    "stock_id": "2330",
                    "date": d,
                    "open": c,
                    "high": c,
                    "low": c * 0.99,
                    "close": c,
                    "volume": 5000,
                }
            )
        feats, _ = build_kline_features(pd.DataFrame(rows))
        last = feats.iloc[-1]
        self.assertEqual(feats["annual_high252"].dtype, np.float64)
        self.assertEqual(feats["ma120_20d_ago"].dtype, np.float64)
        self.assertLessEqual(float(last["close"]) / float(last["annual_high252"]), 1.0)
        masks = strategy_masks(feats)
        self.assertTrue(bool(masks["annual_high_proximity_base"].iloc[-1]))
        self.assertTrue(bool(masks["annual_high_proximity_tight"].iloc[-1]))

    def test_build_kline_features_filters_inf_and_empty_safely(self):
        bad = pd.DataFrame(
            [
                {"stock_id": "2330", "date": "2026-01-02", "open": np.inf, "high": 100, "low": 99, "close": 100, "volume": 100},
                {"stock_id": "2330", "date": "2026-01-03", "open": 100, "high": 100, "low": 99, "close": 100, "volume": 0},
            ]
        )
        feats, market = build_kline_features(bad)
        self.assertTrue(feats.empty)
        self.assertTrue(market.empty)

    def test_all_winning_trades_not_penalized_for_none_profit_factor(self):
        rows = []
        for yr in (2023, 2024, 2025):
            for i in range(40):
                rows.append(
                    {
                        "year": yr,
                        "exit_date": f"{yr}-{(i % 12) + 1:02d}-15",
                        "return_pct": 2.5,
                        "mfe_pct": 4.0,
                        "mae_pct": -0.5,
                    }
                )
        summary = summarize_trades(pd.DataFrame(rows))
        self.assertIsNone(summary["profit_factor"])
        self.assertEqual(summary["stability_grade"], "A")
        score = _robust_selection_score(summary)
        self.assertGreater(score, 3.0)
        # Zero average return must not fall through to -99.0.
        zero_score = _robust_selection_score(
            {"sample_count": 50, "avg_return_pct": 0.0, "profit_factor": 1.0, "win_rate_pct": 50.0, "max_drawdown_pct": 0.0}
        )
        self.assertAlmostEqual(zero_score, 0.0, places=6)

    def test_managed_exit_arrays_matches_legacy_managed_exit_bit_for_bit(self):
        dates = [f"2026-01-{d:02d}" for d in range(2, 12)]
        bars = pd.DataFrame(
            {
                "date": pd.to_datetime(dates),
                "open": [100.0, 102.0, 106.0, 107.0, 101.0, 99.0, 98.0, 97.0, 96.0, 95.0],
                "high": [103.0, 106.5, 108.0, 107.5, 102.0, 100.0, 99.0, 98.0, 97.0, 96.0],
                "low": [99.5, 101.0, 104.0, 100.0, 98.0, 95.0, 94.0, 93.0, 92.0, 91.0],
                "close": [102.0, 106.0, 107.0, 101.0, 99.0, 98.0, 97.0, 96.0, 95.0, 94.0],
            }
        )
        for definition in STRATEGIES:
            if definition.direction == "avoid":
                continue
            ref = _managed_exit(bars, 100.0, definition)
            fast = _managed_exit_arrays(
                bars["open"].tolist(),
                bars["high"].tolist(),
                bars["low"].tolist(),
                bars["close"].tolist(),
                dates,
                0,
                len(dates),
                100.0,
                definition,
            )
            self.assertEqual(fast[1], ref[1])
            self.assertEqual(fast[2], ref[2])
            self.assertAlmostEqual(fast[0], ref[0], places=12)
            self.assertAlmostEqual(fast[3], ref[3], places=12)
            self.assertAlmostEqual(fast[4], ref[4], places=12)

    def test_breakout_entry_range_never_inverted_when_price_fades_below_prior60_high(self):
        features = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "date": pd.Timestamp("2026-04-10"),
                    "close": 100.0,
                    "ma20": 98.0,
                    "atr14": 2.0,
                    "ma20_gap_pct": 2.0,
                    "day_return_pct": -1.5,
                    "prior60_high": 104.0,
                    "volume_ratio": 1.2,
                    "regime": "bull_calm",
                    "trend_regime": "bull",
                    "research_segment_id": 0,
                    "research_segment_position": 200,
                    "research_discontinuity": False,
                    "research_current_stale": False,
                    "research_latest_bar_lag_days": 0,
                }
            ]
        )
        masks = {d.id: pd.Series([d.id == "breakout_base"], index=features.index) for d in STRATEGIES}
        family_payloads = {
            "breakout": {
                "direction": "long",
                "status": "ready",
                "metrics": {"sample_count": 100, "status": "ready", "avg_return_pct": 1.2, "profit_factor": 1.3},
                "selections": [{"test_year": 2025, "selected_strategy_id": "breakout_base"}],
            }
        }
        rows = _current_signal_rows(features, masks, pd.DataFrame(), family_payloads, {"2330": "台積電"})
        self.assertEqual(len(rows), 1)
        entry_range = rows[0]["entry"]["range"]
        self.assertEqual(len(entry_range), 2)
        self.assertLessEqual(entry_range[0], entry_range[1])
        self.assertEqual(rows[0]["decision"], "wait_pullback")

    def test_readonly_strategy_lab_payload_succeeds_without_company_profile_cache_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ro.db"
            engine = create_engine(f"sqlite:///{db_path}")
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
                conn.execute(
                    text(
                        """
                        CREATE TABLE kline_technical (
                          date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER
                        )
                        """
                    )
                )
                conn.execute(text("CREATE TABLE daily_chip (date TEXT, stock_id TEXT, securities_trader_id TEXT, securities_trader TEXT, price REAL, buy REAL, sell REAL)"))
                conn.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy REAL, sell REAL)"))
                conn.execute(text("CREATE TABLE custodian_shareholders (date TEXT, stock_id TEXT, holding_shares_level TEXT, people REAL, percent REAL)"))
                conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
                dates = pd.bdate_range("2024-01-02", periods=300)
                krows = [
                    {
                        "d": str(d.date()),
                        "sid": "2330",
                        "o": 100.0 + i * 0.2,
                        "h": 101.0 + i * 0.2,
                        "l": 99.5 + i * 0.2,
                        "c": 100.5 + i * 0.2,
                        "v": 2000,
                    }
                    for i, d in enumerate(dates)
                ]
                conn.execute(text("INSERT INTO kline_technical VALUES (:d,:sid,:o,:h,:l,:c,:v)"), krows)
            engine.dispose()

            ro_engine = create_read_only_engine(db_path)
            try:
                with Session(ro_engine) as db:
                    payload = build_strategy_lab_payload(db, as_of=date(2025, 3, 15))
                self.assertIn(payload["status"], {"ready", "unavailable"})
            finally:
                ro_engine.dispose()

    def test_export_strategy_research_detects_wal_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wal.db"
            out_dir = Path(tmp) / "out"
            wal_path = db_path.with_name(f"{db_path.name}-wal")
            engine = create_engine(f"sqlite:///{db_path}")
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)"))
                conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電')"))
                conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
                conn.execute(text("INSERT INTO kline_technical VALUES ('2026-01-02', '2330', 100, 101, 99, 100, 1000)"))
            engine.dispose()
            wal_path.write_bytes(b"wal-before")

            def mutating_builder(_db, _as_of):
                wal_path.write_bytes(b"wal-mutated-during-run")
                return {"status": "ready"}

            with self.assertRaisesRegex(RuntimeError, "changed the SQLite database"):
                export_strategy_research(
                    db_path,
                    out_dir,
                    min_stock_count=1,
                    payload_builder=mutating_builder,
                    payload_validator=lambda _p, _n, _ids: {"ok": True},
                )

    def test_trailing_stop_activates_next_bar_after_8pct_mfe_with_breakeven_floor(self):
        definition = next(item for item in STRATEGIES if item.id == "breakout_base")
        # Day 1 rallies to +9% intraday from a -2% intraday dip: must NOT phantom-stop on Day 1.
        # Day 2 dips below max(101.0, 109*0.93=101.37) -> exits at 101.37 via trailing_stop.
        bars = pd.DataFrame(
            [
                {"date": "2026-01-02", "open": 100.0, "high": 109.0, "low": 98.0, "close": 108.0},
                {"date": "2026-01-05", "open": 106.0, "high": 107.0, "low": 100.5, "close": 101.0},
            ]
        )
        price, exit_date, reason, mfe, mae = _managed_exit(bars, 100.0, definition)
        self.assertEqual(exit_date, "2026-01-05")
        self.assertEqual(reason, "trailing_stop")
        self.assertAlmostEqual(price, 109.0 * 0.93, places=6)
        self.assertGreaterEqual(price, 101.0)
        self.assertAlmostEqual(mfe, 9.0)
        self.assertAlmostEqual(mae, -2.0)

        # Verify array engine matches bit-for-bit.
        fast = _managed_exit_arrays(
            bars["open"].tolist(),
            bars["high"].tolist(),
            bars["low"].tolist(),
            bars["close"].tolist(),
            ["2026-01-02", "2026-01-05"],
            0,
            2,
            100.0,
            definition,
        )
        self.assertEqual(fast[1], exit_date)
        self.assertEqual(fast[2], reason)
        self.assertAlmostEqual(fast[0], price, places=12)

        # +8.0% MFE activates breakeven floor at +1% (101.0 > 108.0*0.93=100.44).
        floor_bars = pd.DataFrame(
            [
                {"date": "2026-01-02", "open": 100.0, "high": 108.0, "low": 99.0, "close": 106.0},
                {"date": "2026-01-05", "open": 105.0, "high": 105.5, "low": 100.8, "close": 102.0},
            ]
        )
        f_price, f_date, f_reason, _, _ = _managed_exit(floor_bars, 100.0, definition)
        self.assertEqual((f_date, f_reason), ("2026-01-05", "trailing_stop"))
        self.assertAlmostEqual(f_price, 101.0, places=6)

    def test_cooldown_is_not_consumed_when_entry_is_limit_locked(self):
        dates = pd.bdate_range("2025-01-02", periods=30)
        # Signal on day 0 -> day 1 opens limit-locked (+10%, high==low) -> skipped.
        # Signal on day 1 -> day 2 opens normally -> MUST enter instead of being cooled down.
        opens = [100.0, 110.0] + [105.0] * 28
        highs = [101.0, 110.0] + [106.0] * 28
        lows = [99.0, 110.0] + [104.0] * 28
        closes = [100.0, 110.0] + [105.5] * 28
        features = pd.DataFrame(
            {
                "stock_id": ["2330"] * len(dates),
                "date": dates,
                "open": opens,
                "high": highs,
                "low": lows,
                "close": closes,
                "volume": [1000.0] * len(dates),
                "regime": ["bull_normal_vol"] * len(dates),
            }
        )
        masks = {d.id: pd.Series(False, index=features.index) for d in STRATEGIES}
        masks["breakout_base"].iloc[0] = True
        masks["breakout_base"].iloc[1] = True

        trades, skipped = evaluate_strategy_records(features, masks=masks)
        self.assertEqual(skipped["limit_locked"], 1)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades.iloc[0]["signal_date"], str(dates[1].date()))
        self.assertEqual(trades.iloc[0]["entry_date"], str(dates[2].date()))
        self.assertGreaterEqual(int(trades.iloc[0]["holding_bars"]), 1)

    def test_company_profile_cache_themes_json_flows_into_market_view(self):
        from unittest.mock import patch
        import json

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "themes.db"
            engine = create_engine(f"sqlite:///{db_path}")
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
                conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
                conn.execute(text("CREATE TABLE daily_chip (date TEXT, stock_id TEXT, securities_trader_id TEXT, securities_trader TEXT, price REAL, buy REAL, sell REAL)"))
                conn.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy REAL, sell REAL)"))
                conn.execute(text("CREATE TABLE custodian_shareholders (date TEXT, stock_id TEXT, holding_shares_level TEXT, people REAL, percent REAL)"))
                conn.execute(
                    text(
                        """
                        CREATE TABLE company_profile_cache (
                          stock_id TEXT PRIMARY KEY, profile_json TEXT, themes_json TEXT,
                          source_status TEXT, updated_at TEXT
                        )
                        """
                    )
                )
                conn.execute(text("INSERT INTO stock_basic VALUES ('9123', '測試股', '電子')"))
                conn.execute(
                    text(
                        """
                        INSERT INTO company_profile_cache VALUES (
                          '9123', '{}', :themes, 'curated', '2026-01-01'
                        )
                        """
                    ),
                    {
                        "themes": json.dumps(
                            [{"name": "DB題材測試", "status": "confirmed_product_exposure", "confidence": 0.9}],
                            ensure_ascii=False,
                        )
                    },
                )
                dates = pd.bdate_range("2024-01-02", periods=320)
                krows = [
                    {
                        "d": str(d.date()),
                        "sid": "9123",
                        "o": 100.0 + i * 0.25,
                        "h": 101.0 + i * 0.25,
                        "l": 99.5 + i * 0.25,
                        "c": 100.5 + i * 0.25,
                        "v": 2000,
                    }
                    for i, d in enumerate(dates)
                ]
                conn.execute(text("INSERT INTO kline_technical VALUES (:d,:sid,:o,:h,:l,:c,:v)"), krows)
            engine.dispose()

            ro_engine = create_read_only_engine(db_path)
            try:
                with Session(ro_engine) as db, patch(
                    "backend.services.industry_taxonomy.load_stock_segments",
                    return_value={"stocks": {}},
                ):
                    payload = build_strategy_lab_payload(db, as_of=date(2025, 4, 15))
                self.assertEqual(payload["status"], "ready")
                dec = next(item for item in payload["stock_decisions"] if item["stock_id"] == "9123")
                theme_driver = next(
                    (d for d in dec["market_view"]["drivers"] if d.get("id") == "theme_opportunity"),
                    None,
                )
                self.assertIsNotNone(theme_driver)
                self.assertEqual(theme_driver["themes"][0]["name"], "DB題材測試")
            finally:
                ro_engine.dispose()

    def test_oos_diagnostics_expose_sleeve_mdd_payoff_tstat_by_regime_and_exit_breakdown(self):
        rows = []
        for year in (2022, 2023, 2024):
            for idx in range(35):
                ret = 4.0 if idx % 2 == 0 else -2.0
                rows.append(
                    {
                        "strategy_id": "breakout_trend_hold20",
                        "family": "breakout",
                        "direction": "long",
                        "stock_id": f"{2000 + idx:04d}",
                        "year": year,
                        "regime": "bull_normal_vol" if idx % 3 else "range_high_vol",
                        "exit_date": f"{year}-{(idx % 10) + 1:02d}-{(idx % 20) + 1:02d}",
                        "return_pct": ret,
                        "mfe_pct": max(ret, 0.0) + 2.0,
                        "mae_pct": min(ret, 0.0) - 1.0,
                        "exit_reason": "time_stop" if ret > 0 else "risk_stop",
                        "holding_bars": 20 if ret > 0 else 8,
                    }
                )
        wf = walk_forward_family(pd.DataFrame(rows), "breakout")
        metrics = wf["metrics"]
        self.assertIsNotNone(metrics["sleeve_max_drawdown_pct"])
        self.assertEqual(metrics["sleeve_max_drawdown_method"], "equal_notional_exit_cohort_sleeve")
        self.assertGreater(abs(metrics["max_drawdown_pct"]), abs(metrics["sleeve_max_drawdown_pct"]))
        self.assertAlmostEqual(metrics["avg_win_pct"], 4.0, places=3)
        self.assertAlmostEqual(metrics["avg_loss_pct"], -2.0, places=3)
        self.assertAlmostEqual(metrics["payoff_ratio"], 2.0, places=3)
        self.assertIsNotNone(metrics["daily_t_stat"])
        self.assertGreater(metrics["exit_day_count"], 10)
        self.assertGreater(metrics["avg_holding_days"], 10.0)
        self.assertTrue(wf["robustness"]["cost_stress_pass"])
        self.assertEqual({r["regime"] for r in wf["by_regime"]}, {"bull_normal_vol", "range_high_vol"})
        self.assertEqual([r["reason"] for r in wf["exit_breakdown"]], ["time_stop", "risk_stop"])
        self.assertAlmostEqual(sum(r["share_pct"] for r in wf["exit_breakdown"]), 100.0, places=1)

    def test_boll_squeeze_confirmed_fires_without_contradicting_day_return_cap(self):
        row = {
            "stock_id": "2330",
            "date": pd.Timestamp("2026-07-10"),
            "open": 98.5,
            "high": 101.0,
            "low": 98.0,
            "close": 100.5,
            "volume": 1000.0,
            "ma5": 99.0,
            "ma20": 98.0,
            "ma60": 95.0,
            "ma120": 90.0,
            "ma120_20d_ago": 89.0,
            "ma20_slope_pct": 0.15,
            "ma20_gap_pct": 2.55,
            "prior60_high": 102.0,
            "prior20_low": 94.0,
            "volume_ratio": 1.8,
            "prev_boll_width_pct": 7.5,
            "boll_upper": 100.0,
            "ma_gap_q10": -5.0,
            "day_return_pct": 2.8,
            "ret5_pct": 3.0,
            "ret20_pct": 4.0,
            "positive_months_6": 4.0,
            "ret126_market_pct": 0.6,
            "signed_volume20": 0.2,
            "median20_traded_value_million": 50.0,
            "annual_high252": 105.0,
            "trend_regime": "bull",
            "research_discontinuity": False,
        }
        masks = strategy_masks(pd.DataFrame([row]))
        self.assertTrue(bool(masks["boll_squeeze_confirmed"].iloc[0]))
        self.assertTrue(bool(masks["boll_squeeze_hold20"].iloc[0]))

    def test_cluster_robust_daily_t_stat_prevents_exit_day_simpsons_paradox(self):
        from backend.services.strategy_lab import _attach_summary_codes

        # 30 losers (-5%) clustered on ONE crash day + 30 winners (+2%) spread across 20 days.
        # Unweighted daily mean is positive (+1.67%), but trade-level avg_return is -1.50%.
        rows = [
            {"year": 2025, "exit_date": "2025-02-03", "return_pct": -5.0, "holding_bars": 5}
            for _ in range(30)
        ] + [
            {
                "year": 2025,
                "exit_date": f"2025-03-{(idx % 20) + 1:02d}",
                "return_pct": 2.0,
                "holding_bars": 10,
            }
            for idx in range(30)
        ]
        df = pd.DataFrame(rows)
        raw_m = summarize_trades(df)
        coded_m = summarize_trades(_attach_summary_codes(df))
        self.assertAlmostEqual(raw_m["avg_return_pct"], -1.5, places=3)
        self.assertIsNotNone(raw_m["daily_t_stat"])
        self.assertLess(raw_m["daily_t_stat"], 0.0)
        self.assertEqual(raw_m["daily_t_stat"], coded_m["daily_t_stat"])
        self.assertEqual(raw_m["sleeve_max_drawdown_pct"], coded_m["sleeve_max_drawdown_pct"])

        # With 1 trade per exit day (G == N), Petersen cluster-robust t-stat equals classical Student t.
        vals = [1.0, 3.0, -1.0, 5.0, 2.0]
        one_per_day = pd.DataFrame(
            [
                {"year": 2025, "exit_date": f"2025-04-0{i + 1}", "return_pct": v}
                for i, v in enumerate(vals)
            ]
        )
        m1 = summarize_trades(one_per_day)
        expected_t = float(np.mean(vals) / (np.std(vals, ddof=1) / math.sqrt(len(vals))))
        self.assertAlmostEqual(m1["daily_t_stat"], expected_t, places=3)

    def test_equal_notional_sleeve_mdd_eliminates_exit_day_simpsons_paradox(self):
        from backend.services.strategy_lab import _attach_summary_codes

        # (1) 1 trade/day reduces identically to daily_vals / H.
        one_per_day = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": 10.0, "holding_bars": 10},
                {"year": 2025, "exit_date": "2025-01-03", "return_pct": -20.0, "holding_bars": 10},
                {"year": 2025, "exit_date": "2025-01-06", "return_pct": 5.0, "holding_bars": 10},
            ]
        )
        m_one = summarize_trades(one_per_day)
        m_one_coded = summarize_trades(_attach_summary_codes(one_per_day))
        self.assertAlmostEqual(m_one["sleeve_max_drawdown_pct"], -2.0, places=3)
        self.assertEqual(m_one["sleeve_max_drawdown_pct"], m_one_coded["sleeve_max_drawdown_pct"])

        # (2) Synchronized crash day (40 trades @ -5% on 1 day vs 10 trades @ +1% across 10 days)
        # must suffer strictly deeper equal-notional sleeve MDD than an isolated single-trade
        # straggler (-20% on 1 quiet day vs 49 trades @ +1% across 10 days).
        crash_rows = [
            {"year": 2025, "exit_date": f"2025-01-{d + 1:02d}", "return_pct": 1.0, "holding_bars": 10}
            for d in range(10)
        ] + [
            {"year": 2025, "exit_date": "2025-02-03", "return_pct": -5.0, "holding_bars": 10}
            for _ in range(40)
        ]
        straggler_rows = [
            {"year": 2025, "exit_date": f"2025-01-{(i % 10) + 1:02d}", "return_pct": 1.0, "holding_bars": 10}
            for i in range(49)
        ] + [
            {"year": 2025, "exit_date": "2025-02-03", "return_pct": -20.0, "holding_bars": 10}
        ]
        crash_df = pd.DataFrame(crash_rows)
        strag_df = pd.DataFrame(straggler_rows)
        crash_m = summarize_trades(crash_df)
        strag_m = summarize_trades(strag_df)
        self.assertEqual(crash_m["sleeve_max_drawdown_pct"], summarize_trades(_attach_summary_codes(crash_df))["sleeve_max_drawdown_pct"])
        self.assertEqual(strag_m["sleeve_max_drawdown_pct"], summarize_trades(_attach_summary_codes(strag_df))["sleeve_max_drawdown_pct"])
        self.assertLess(crash_m["sleeve_max_drawdown_pct"], strag_m["sleeve_max_drawdown_pct"])
        self.assertGreater(strag_m["sleeve_max_drawdown_pct"], -1.0)

    def test_summarize_trades_and_exit_breakdown_edge_cases(self):
        from backend.services.strategy_lab import _exit_breakdown

        # Mixed str/Timestamp dates, Inf/NaN returns that must not pollute MFE/MAE or exit_breakdown,
        # and an extreme -120% return that must clamp equity at 0.0 instead of flipping sign.
        df = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": 10.0, "mfe_pct": 12.0, "mae_pct": -1.0, "exit_reason": "target", "holding_bars": 5},
                {"year": 2025, "exit_date": pd.Timestamp("2025-01-03"), "return_pct": -120.0, "mfe_pct": 0.0, "mae_pct": -120.0, "exit_reason": "gap_stop", "holding_bars": 2},
                {"year": 2025, "exit_date": "2025-01-06", "return_pct": -50.0, "mfe_pct": 1.0, "mae_pct": -50.0, "exit_reason": "risk_stop", "holding_bars": 3},
                {"year": 2025, "exit_date": "2025-01-07", "return_pct": np.inf, "mfe_pct": 9999.0, "mae_pct": -9999.0, "exit_reason": "time_stop", "holding_bars": 20},
                {"year": 2025, "exit_date": "2025-01-08", "return_pct": np.nan, "mfe_pct": 9999.0, "mae_pct": -9999.0, "exit_reason": "time_stop", "holding_bars": 20},
            ]
        )
        summary = summarize_trades(df)
        self.assertEqual(summary["sample_count"], 3)
        self.assertAlmostEqual(summary["avg_mfe_pct"], (12.0 + 0.0 + 1.0) / 3.0, places=3)
        self.assertAlmostEqual(summary["avg_mae_pct"], (-1.0 - 120.0 - 50.0) / 3.0, places=3)
        self.assertAlmostEqual(summary["max_drawdown_pct"], -100.0, places=3)
        self.assertLessEqual(summary["sleeve_max_drawdown_pct"], 0.0)

        breakdown = _exit_breakdown(df)
        self.assertEqual(sum(item["count"] for item in breakdown), 3)
        self.assertNotIn("time_stop", {item["reason"] for item in breakdown})
        self.assertAlmostEqual(sum(item["share_pct"] for item in breakdown), 100.0, places=1)

        empty_wf = walk_forward_family(pd.DataFrame(columns=["family"]), "breakout")
        self.assertIn("sleeve_max_drawdown_pct", empty_wf["metrics"])
        self.assertIn("daily_t_stat", empty_wf["metrics"])
        self.assertIn("payoff_ratio", empty_wf["metrics"])
        self.assertEqual(empty_wf["by_regime"], [])
        self.assertEqual(empty_wf["exit_breakdown"], [])

    def test_drawdown_initializes_high_water_mark_at_unit_capital(self):
        from backend.services.strategy_lab import _attach_summary_codes

        # (1) Exact initial-loss-then-partial-recovery case: -10%, +5%, H=5
        # Cohort: [0.90, 0.945] vs HWM 1.0 -> -10.0%; Sleeve: [0.98, 0.9898] vs HWM 1.0 -> -2.0%.
        two_day = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-03", "return_pct": 5.0, "holding_bars": 5},
            ]
        )
        for df in (two_day, _attach_summary_codes(two_day)):
            m = summarize_trades(df)
            self.assertAlmostEqual(m["max_drawdown_pct"], -10.0, places=3)
            self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], -2.0, places=3)

        # Verify _robust_selection_score reflects the nonzero sleeve drawdown (30 trades across
        # the same 2 exit days: 15 @ -10% on day 1, 15 @ +5% on day 2, H=5 -> k_bar=15 ->
        # sleeve_daily=[-2.0%, +1.0%] -> sleeve_max_drawdown_pct=-2.0%).
        score_df = pd.DataFrame(
            [{"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5} for _ in range(15)]
            + [{"year": 2025, "exit_date": "2025-01-03", "return_pct": 5.0, "holding_bars": 5} for _ in range(15)]
        )
        m_score = summarize_trades(score_df)
        self.assertAlmostEqual(m_score["max_drawdown_pct"], -10.0, places=3)
        self.assertAlmostEqual(m_score["sleeve_max_drawdown_pct"], -2.0, places=3)
        zero_dd_metric = {**m_score, "sleeve_max_drawdown_pct": 0.0, "max_drawdown_pct": 0.0}
        self.assertAlmostEqual(
            _robust_selection_score(zero_dd_metric) - _robust_selection_score(m_score),
            2.0 * 0.008,
            places=6,
        )

        # (2) Single negative day (-10%, H=5) -> -10.0% cohort, -2.0% sleeve.
        single_neg = pd.DataFrame(
            [{"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5}]
        )
        for df in (single_neg, _attach_summary_codes(single_neg)):
            m = summarize_trades(df)
            self.assertAlmostEqual(m["max_drawdown_pct"], -10.0, places=3)
            self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], -2.0, places=3)

        # (3) Single day-1 wipeout (-100% and -120%, H=1) -> -100.0% (must not become None/NaN).
        for wipeout_ret in (-100.0, -120.0):
            wipeout_df = pd.DataFrame(
                [{"year": 2025, "exit_date": "2025-01-02", "return_pct": wipeout_ret, "holding_bars": 1}]
            )
            for df in (wipeout_df, _attach_summary_codes(wipeout_df)):
                m = summarize_trades(df)
                self.assertAlmostEqual(m["max_drawdown_pct"], -100.0, places=3)
                self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], -100.0, places=3)

        # (4) All-positive days (+5%, +10%, H=5) -> 0.0%, 0.0%.
        all_pos = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": 5.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-03", "return_pct": 10.0, "holding_bars": 5},
            ]
        )
        for df in (all_pos, _attach_summary_codes(all_pos)):
            m = summarize_trades(df)
            self.assertAlmostEqual(m["max_drawdown_pct"], 0.0, places=3)
            self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], 0.0, places=3)

        # (5) Positive then negative (+10%, -5%, H=5):
        # Cohort: peak 1.10, trough 1.045 -> -5.0%; Sleeve: peak 1.02, trough 1.0098 -> -1.0%.
        pos_then_neg = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": 10.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-03", "return_pct": -5.0, "holding_bars": 5},
            ]
        )
        for df in (pos_then_neg, _attach_summary_codes(pos_then_neg)):
            m = summarize_trades(df)
            self.assertAlmostEqual(m["max_drawdown_pct"], -5.0, places=3)
            self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], -1.0, places=3)

        # (6) Multi-trade-per-day equal-notional sleeve with initial loss (k_bar > 1):
        # Day 1: 3 trades @ -10%, Day 2: 1 trade @ +10%, H=5 -> k_bar = 4 / 2 = 2.0.
        # Cohort: [-10%, +10%] -> equity [0.90, 0.99] vs HWM 1.0 -> -10.0%.
        # Sleeve: daily_sums = [-30, +10], divisor = 5 * 2 = 10 -> [-3.0%, +1.0%] -> -3.0%.
        multi_day = pd.DataFrame(
            [
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-02", "return_pct": -10.0, "holding_bars": 5},
                {"year": 2025, "exit_date": "2025-01-03", "return_pct": 10.0, "holding_bars": 5},
            ]
        )
        for df in (multi_day, _attach_summary_codes(multi_day)):
            m = summarize_trades(df)
            self.assertAlmostEqual(m["max_drawdown_pct"], -10.0, places=3)
            self.assertAlmostEqual(m["sleeve_max_drawdown_pct"], -3.0, places=3)


class ValuationAndInputsRegressionTests(unittest.TestCase):
    def test_robust_six_anchors_peer_pool_does_not_truncate_at_60(self):
        # 50 low peers followed by 60 high peers; tail_limit=None must span full distribution.
        peers = [8.0 + i * 0.1 for i in range(50)] + [30.0 + i * 0.1 for i in range(60)]
        anchors_full = robust_six_anchors(peers, min_samples=12, tail_limit=None)
        anchors_tail = robust_six_anchors(peers, min_samples=12, tail_limit=60)
        self.assertIsNotNone(anchors_full)
        self.assertIsNotNone(anchors_tail)
        self.assertLess(anchors_full[0], 15.0)
        self.assertGreater(anchors_tail[0], 29.0)

    def test_next_quarters_handles_fewer_than_four_quarters(self):
        out = _next_quarters([{"year": 2026, "quarter": 1, "eps": 2.0}], 8.0)
        self.assertEqual(len(out), 4)
        self.assertAlmostEqual(sum(item["eps"] for item in out), 8.0, places=2)

    def test_roc_date_and_rss_stock_id_extraction_and_latest_capital(self):
        self.assertEqual(_roc_date("1150710"), "2026-07-10")
        self.assertEqual(_roc_date("115/7/10"), "2026-07-10")
        self.assertEqual(_roc_date("115/07/05"), "2026-07-05")

        names = [("2027", "大成鋼"), ("2330", "台積電"), ("8358", "金居")]
        # Year "2027年" must never be misattributed to stock 2027 大成鋼!
        self.assertEqual(
            _extract_candidate_stock_id("台股 2027年 EPS 上修至 85 元 法人看好台積電", names),
            "2330",
        )
        self.assertEqual(
            _extract_candidate_stock_id("台股 2027年 EPS 預估上修 券商看多某未收錄公司", names),
            "",
        )
        # Explicit parenthesized (2027) still resolves to 2027.
        self.assertEqual(
            _extract_candidate_stock_id("法人看好大成鋼(2027) 2027年 EPS 4.5元", names),
            "2027",
        )

    def test_estimate_eps_growth_formula_worsening_loss_and_revenue_guards(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            ensure_valuation_tables(db)
            db.execute(text("CREATE TABLE quarterly_eps (date TEXT, stock_id TEXT, eps_basic REAL, eps_diluted REAL, year INT, quarter INT, source TEXT)"))
            db.execute(text("CREATE TABLE monthly_revenue (date TEXT, stock_id TEXT, revenue REAL, yoy_pct REAL)"))
            # Worsening loss: 2025Q1=-0.50 -> 2026Q1=-2.00; only 2 months revenue -> must NOT fire acceleration or revenue_adjusted.
            db.execute(
                text(
                    """
                    INSERT INTO quarterly_eps VALUES
                      ('2025-03-31', '9999', -0.50, -0.50, 2025, 1, 'mops'),
                      ('2025-06-30', '9999', -0.40, -0.40, 2025, 2, 'mops'),
                      ('2025-09-30', '9999', -0.60, -0.60, 2025, 3, 'mops'),
                      ('2025-12-31', '9999', -1.00, -1.00, 2025, 4, 'mops'),
                      ('2026-03-31', '9999', -2.00, -2.00, 2026, 1, 'mops')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO monthly_revenue VALUES
                      ('2026-04-30', '9999', 100000, 95.0),
                      ('2026-05-31', '9999', 110000, 105.0)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot (date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at)
                    VALUES ('2026-05-01', '9999', 50000000, NULL, 'test', 'http://example.com', '2026-05-01')
                    """
                )
            )
            db.commit()

            est = estimate_eps(db, "9999", as_of=date(2026, 6, 1))
            self.assertEqual(est["forecast_signal_count"], 0)
            self.assertIsNone(est["revenue_adjusted"])
            self.assertIsNone(est["revenue_avg_yoy"])
            cap = latest_capital(db, "9999")
            self.assertIsNotNone(cap)
            self.assertEqual(cap["diluted_shares"], 50000000.0)

            # Negative TTM=-4.0 with worsening negative YTD=-4.2 (-4.2 > -4.0*1.15=-4.6) must NOT trigger acceleration.
            db.execute(
                text(
                    """
                    INSERT INTO quarterly_eps VALUES
                      ('2025-03-31', '8888', -1.00, -1.00, 2025, 1, 'mops'),
                      ('2025-06-30', '8888', -1.00, -1.00, 2025, 2, 'mops'),
                      ('2025-09-30', '8888', -1.00, -1.00, 2025, 3, 'mops'),
                      ('2025-12-31', '8888', -0.95, -0.95, 2025, 4, 'mops'),
                      ('2026-03-31', '8888', -1.05, -1.05, 2026, 1, 'mops')
                    """
                )
            )
            db.commit()
            est_loss = estimate_eps(db, "8888", as_of=date(2026, 6, 1))
            self.assertAlmostEqual(est_loss["ttm"], -4.0, places=4)
            self.assertAlmostEqual(est_loss["ytd_annualized"], -4.2, places=4)
            self.assertEqual(est_loss["forecast_signal_count"], 0)


class PatternAndBacktestRegressionTests(unittest.TestCase):
    def test_pattern_detector_gemini_uses_header_never_query_key(self):
        from unittest.mock import MagicMock, patch
        import requests
        from backend.services import pattern_detector

        captured: list[tuple[str, dict]] = []

        def fake_post(url, json=None, headers=None, timeout=None):
            captured.append((str(url), dict(headers or {})))
            resp = MagicMock()
            if len(captured) == 1:
                resp.status_code = 429
            else:
                resp.status_code = 200
                resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"patterns": []}'}]}}]}
            return resp

        bars = [_bar(i, 100.0, 101.0, 99.0, 100.0, 1000) for i in range(10)]
        with (
            patch.object(pattern_detector.settings, "gemini_api_key", "secret-gemini-key"),
            patch.object(pattern_detector.settings, "gemini_model", "gemini-2.5-pro"),
            patch.object(requests, "post", side_effect=fake_post),
        ):
            result = pattern_detector._call_ai_detect(bars, "D")
        self.assertEqual(result, [])
        self.assertEqual(len(captured), 2)
        for url, hdrs in captured:
            self.assertNotIn("?key=", url)
            self.assertNotIn("secret-gemini-key", url)
            self.assertEqual(hdrs.get("x-goog-api-key"), "secret-gemini-key")

    def test_detect_wedge_does_not_misclassify_descending_or_symmetric_triangles(self):
        # Descending triangle: falling peaks (sp < 0), flat troughs at 95.0 (st == 0).
        bars = []
        for i in range(50):
            phase = i % 6
            top = 120.0 - i * 0.4
            bot = 95.0
            if phase == 2:
                h, l, c = top, 98.0, top - 0.5
            elif phase == 5:
                h, l, c = 98.0, bot, bot + 0.5
            else:
                h, l, c = min(top - 1.5, 100.0), 97.5, 98.0
            bars.append(_bar(i, c, h, l, c, 1000))
        wedges = detect_wedge(bars, window=40)
        self.assertFalse(any(p["pattern_id"] == "falling_wedge" for p in wedges))

        # True falling wedge: both highs and lows fall, highs fall faster (sp < st < 0).
        fw_bars = []
        for i in range(50):
            phase = i % 6
            top = 130.0 - i * 0.65
            bot = 105.0 - i * 0.25
            if phase == 2:
                h, l, c = top, bot + 2.0, top - 0.5
            elif phase == 5:
                h, l, c = top - 2.0, bot, bot + 0.5
            else:
                mid = (top + bot) / 2.0
                h, l, c = mid + 0.5, mid - 0.5, mid
            fw_bars.append(_bar(i, c, h, l, c, 1000))
        fw_wedges = detect_wedge(fw_bars, window=40)
        self.assertTrue(any(p["pattern_id"] == "falling_wedge" for p in fw_wedges))

    def test_bearish_double_top_clamps_nonpositive_target_price(self):
        # Construct double top with height > neckline so raw neckline - height < 0.
        bars = []
        prices = [10, 12, 15, 25, 30, 24, 15, 10, 8, 12, 18, 25, 30, 22, 14, 9, 7]
        for i, p in enumerate(prices):
            bars.append(_bar(i, p, p + 0.5, max(0.5, p - 0.5), p, 1000))
        patterns = detect_double_top_bottom(bars, tol=0.05)
        dt = [p for p in patterns if p["pattern_id"] == "double_top"]
        self.assertEqual(len(dt), 1)
        self.assertGreater(dt[0]["target_price"], 0.0)

    def test_pattern_ranker_and_backtester_ignore_zero_volume_placeholders(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            db.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER
                    )
                    """
                )
            )
            db.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            # Real bar on 2026-04-10, zero-volume placeholder on 2026-04-11.
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-04-10', '2330', 100, 102, 99, 101, 1000),
                      ('2026-04-11', '2330', NULL, NULL, NULL, NULL, 0)
                    """
                )
            )
            db.commit()
            self.assertEqual(_latest_kline_date(db), date(2026, 4, 10))
            res = run_pattern_rank_backtest(db, hold_days=1)
            self.assertEqual(res["summary"]["trade_count"], 0)


class ChipScreeningEntryAndEtfRegressionTests(unittest.TestCase):
    def test_key_branch_no_lookahead_and_nan_vwap_safe_and_readonly(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)"))
            db.execute(text("CREATE TABLE branch_profile (securities_trader_id TEXT PRIMARY KEY, name TEXT, nature_tag TEXT, updated_at TEXT)"))
            db.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
            db.execute(text("CREATE TABLE daily_chip (date TEXT, stock_id TEXT, securities_trader_id TEXT, securities_trader TEXT, price REAL, buy REAL, sell REAL)"))
            db.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電')"))
            dates = pd.bdate_range("2026-01-02", periods=40)
            for idx, d in enumerate(dates):
                c = 100.0 if idx < 25 else 500.0  # Extreme surge ONLY after as_of (idx 24 = 2026-02-05).
                db.execute(
                    text("INSERT INTO kline_technical VALUES (:d,'2330',:c,:h,:l,:c,10000)"),
                    {"d": str(d.date()), "c": c, "h": c + 1.0, "l": c - 1.0},
                )
            as_of = dates[24].date()
            # Event on idx 22 (only 2 bars remain <= as_of, so T+5 must NOT use post-as_of 500.0 prices!).
            db.execute(
                text("INSERT INTO daily_chip VALUES (:d,'2330','9268','凱基台北',NULL,500,0)"),
                {"d": str(dates[22].date())},
            )
            db.commit()

            out = analyze_stock_key_branches(db, "2330", as_of=as_of)
            self.assertEqual(len(out["branches"]), 1)
            b = out["branches"][0]
            self.assertIsNone(b["edge_t5"])  # Must NOT peek into post-as_of bars!
            self.assertAlmostEqual(b["branch_vwap"], 100.0, places=2)
            # Verify analyze_stock_key_branches did not mutate branch_profile!
            cnt = db.execute(text("SELECT COUNT(*) FROM branch_profile")).scalar_one()
            self.assertEqual(cnt, 0)

        # Overnight flip rate ignores 6-day gaps (>4 calendar days).
        df_gap = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-02", "2026-01-08"]),
                "buy": [100.0, 0.0],
                "sell": [0.0, 100.0],
            }
        )
        rate, samples = _overnight_flip_rate(df_gap)
        self.assertIsNone(rate)
        self.assertEqual(samples, 0)

    def test_branch_classifier_exact_per_date_ratio_and_readonly_safe(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)"))
            db.execute(text("CREATE TABLE branch_profile (securities_trader_id TEXT PRIMARY KEY, name TEXT, nature_tag TEXT, updated_at TEXT)"))
            db.execute(text("CREATE TABLE daily_chip (date TEXT, stock_id TEXT, securities_trader_id TEXT, securities_trader TEXT, price REAL, buy REAL, sell REAL)"))
            db.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電')"))
            # 100 bought by A, 40 sold by B on same date: total_net=60 >= 50, A's share of total net buy is 1.0 (not 100/60=1.67!).
            db.execute(
                text(
                    """
                    INSERT INTO daily_chip VALUES
                      ('2026-04-10', '2330', '1001', '元大總公司', 100.0, 100, 0),
                      ('2026-04-10', '2330', '1002', '凱基台北', 100.0, 0, 40)
                    """
                )
            )
            db.commit()
            rows = key_branch_stocks(db, as_of=date(2026, 4, 10), lookback=5, min_total_net=50, min_concentration=0.2)
            self.assertEqual(len(rows), 1)
            self.assertLessEqual(rows[0]["top3_concentration"], 1.0)
            # Must not write to branch_profile during read query.
            self.assertEqual(db.execute(text("SELECT COUNT(*) FROM branch_profile")).scalar_one(), 0)

    def test_screening_bulk_holiday_window_and_placeholder_and_custodian_alignment(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume INTEGER, kd_k REAL, kd_d REAL)"))
            db.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy REAL, sell REAL)"))
            db.execute(text("CREATE TABLE custodian_shareholders (date TEXT, stock_id TEXT, holding_shares_level TEXT, people REAL, percent REAL)"))
            # Simulate 10-day Lunar New Year gap between 2026-02-11 and 2026-02-23.
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-02-11', '2330', 100.0, 5000, 40.0, 50.0),
                      ('2026-02-23', '2330', 110.0, 6000, 60.0, 55.0),
                      ('2026-02-23', '9999', 0.0, 0, 50.0, 50.0)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO institutional_daily VALUES
                      ('2026-02-11', '2330', 'Investment_Trust', 1000000, 0),
                      ('2026-02-23', '2330', 'Investment_Trust', 1200000, 0)
                    """
                )
            )
            # Custodian: level 17 exists on 2026-02-20, but small bands only exist on 2026-02-13.
            db.execute(
                text(
                    """
                    INSERT INTO custodian_shareholders VALUES
                      ('2026-02-06', '2330', '1', 1000, 10.0),
                      ('2026-02-06', '2330', '17', 2000, 100.0),
                      ('2026-02-13', '2330', '1', 900, 9.0),
                      ('2026-02-13', '2330', '17', 1900, 100.0),
                      ('2026-02-20', '2330', '17', 1800, 100.0)
                    """
                )
            )
            db.commit()

            kdf = bulk_kline_on_date(db, date(2026, 2, 23))
            self.assertEqual(list(kdf["stock_id"]), ["2330"])  # 9999 zero-volume excluded.
            trust = bulk_trust_metrics(db, date(2026, 2, 23))
            self.assertTrue(trust["2330"]["two_day_buy"])  # Survived 12-day holiday gap!
            cust = bulk_custodian_structure(db, date(2026, 2, 23))
            self.assertTrue(cust["2330"]["available"])
            # Latest aligned date with both small + total bands is 2026-02-13 (not mismatched 2026-02-20!).
            self.assertEqual(cust["2330"]["as_of"], "2026-02-13")
            self.assertEqual(cust["2330"]["small_people_change"], -100.0)

    def test_generate_signal_respects_stop_loss_pct_and_tranches_stay_above_stop(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            db.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            db.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume INTEGER, kd_k REAL, kd_d REAL)"))
            db.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy REAL, sell REAL)"))
            db.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            db.execute(text("INSERT INTO kline_technical VALUES ('2026-04-10', '2330', 100.0, 2000, 50.0, 50.0)"))
            db.execute(text("INSERT INTO institutional_daily VALUES ('2026-04-10', '2330', 'Foreign_Investor', 500000, 0)"))
            db.commit()

            sig = generate_signal(db, "2330", date(2026, 4, 10), stop_loss_pct=8.0)
            self.assertEqual(sig["signal_type"], "observe_buy")
            self.assertEqual(sig["stop_loss_price"], 92.0)

        plan = {
            "buy_range": [99.0, 101.0],
            "risk_stop": 95.0,
            "tranches": [
                {"label": "第一筆", "weight_pct": 30, "limit_price": 90.0},
                {"label": "第二筆", "weight_pct": 30, "limit_price": 88.0},
                {"label": "第三筆", "weight_pct": 40, "limit_price": 85.0},
            ],
        }
        _reconcile_tranches(plan)
        for tr in plan["tranches"]:
            self.assertGreater(tr["limit_price"], plan["risk_stop"])

    def test_etf_overview_top_holdings_and_zero_weight_recommendations_and_between_bar_dividends(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with Session(engine) as db:
            ensure_etf_tables(db)
            db.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"))
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic (etf_id, name, issuer, is_active, updated_at) VALUES
                      ('00981A', '主動測試ETF', '測試', 1, '2026-04-10'),
                      ('00982A', '無權重ETF', '測試', 1, '2026-04-10')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-04-09', '00981A', '2330', '台積電', 20.0, 10000),
                      ('2026-04-09', '00981A', '2317', '鴻海', 5.0, 10000),
                      ('2026-04-09', '00981A', '2454', '聯發科', 15.0, 5000),
                      ('2026-04-10', '00981A', '2330', '台積電', 20.0, 10000),
                      ('2026-04-10', '00981A', '2317', '鴻海', 6.0, 20000),
                      ('2026-04-10', '00982A', '2330', '台積電', 0.0, 10000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-04-10', '2330', 900, 910, 895, 900, 5000),
                      ('2026-04-10', '2317', 150, 155, 149, 150, 5000),
                      ('2026-04-10', '2454', 1200, 1210, 1190, 1200, 5000)
                    """
                )
            )
            db.commit()

            ov = {row["etf_id"]: row for row in etf_overview(db, only_active=True)}
            # 2454 was removed -> holdings_count must be 2 (not 3!), and top_holdings[0] must be 2330 (20% > 6%).
            self.assertEqual(ov["00981A"]["holdings_count"], 2)
            self.assertEqual(ov["00981A"]["top_holdings"][0]["stock_id"], "2330")

            # Reverse lookup single CTE matches exact change_shares.
            rev = stock_etf_reverse_lookup(db, "2317")
            self.assertEqual(rev["holder_count"], 1)
            self.assertEqual(rev["items"][0]["change_shares"], 10000.0)

            # Zero-weight ETF falls back to equal weights -> strategy coverage 100%, not 0%!
            recs = etf_recommendations(
                db,
                strategy_decisions={"2330": {"market_view": {"stance": "bullish", "score": 30.0}}},
            )
            rec_map = {item["etf_id"]: item for item in recs["items"]}
            self.assertEqual(rec_map["00982A"]["strategy_coverage_pct"], 100.0)

        # Between-bar dividend capture (ex-date falls on a missing/typhoon date between consecutive bars).
        perf = _performance_payload(
            [
                ("2026-01-02", 100.0),
                ("2026-01-05", 98.0),  # ex-date 2026-01-03 ($2 cash) falls between Jan 2 and Jan 5!
            ],
            dividends={"2026-01-03": 2.0},
            dividend_coverage_start="2026-01-01",
            dividend_coverage_end="2026-01-10",
        )
        # (98 + 2) / 100 = 1.0 -> total return index remains 100.0 (while price_index is 98.0)!
        self.assertAlmostEqual(perf["weekly_series"][-1][1], 98.0, places=2)
        self.assertAlmostEqual(perf["weekly_series"][-1][2], 100.0, places=2)


if __name__ == "__main__":
    unittest.main()
