from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.branch_classifier import (
    NATURE_NEXT_DAY,
    NATURE_RETAIL,
    NATURE_SWING,
    classify_branch_from_history,
    key_branch_stocks,
    swing_main_stocks,
)
from backend.services.chip_strength import (
    chip_strength_summary,
    custodian_change_rate,
    custodian_change_summary,
    profit_ratio,
    resolve_main_force_ratio,
)
from backend.services.institutional_behavior import (
    chip_conclusion,
    institutional_behavior_summary,
)
from backend.services.key_branch_analyzer import (
    _build_recent_battle,
    analyze_stock_key_branches,
)
from backend.services.screening_bulk import (
    MAX_TDCC_STALE_DAYS,
    bulk_branch_factors,
    bulk_branch_nets,
    bulk_custodian_change,
    bulk_custodian_structure,
    bulk_institutional_5d_net,
    bulk_trust_metrics,
)
from backend.services.screening_engine import (
    generate_signal,
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.stock_analysis import build_signal_alignment


def _weekdays_ending(end_date: date, count: int) -> list[date]:
    days: list[date] = []
    cur = end_date
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _create_chip_schema(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
        conn.execute(
            text(
                """
                CREATE TABLE stock_theme_cache (
                  stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE kline_technical (
                  date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL,
                  volume INTEGER, ma20 REAL, ma20_slope_pct REAL, kd_k REAL, kd_d REAL,
                  PRIMARY KEY (date, stock_id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE institutional_daily (
                  date DATE, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER,
                  PRIMARY KEY (date, stock_id, name)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE daily_chip (
                  date DATE, stock_id TEXT, securities_trader_id TEXT,
                  securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER,
                  PRIMARY KEY (date, stock_id, securities_trader_id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE custodian_shareholders (
                  date DATE, stock_id TEXT, holding_shares_level TEXT,
                  people INTEGER, percent REAL, unit INTEGER,
                  PRIMARY KEY (date, stock_id, holding_shares_level)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE branch_point_nature (
                  securities_trader_id TEXT PRIMARY KEY, nature TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE monthly_revenue (
                  date TEXT, stock_id TEXT, revenue REAL, yoy_pct REAL,
                  revenue_year INTEGER, revenue_month INTEGER,
                  PRIMARY KEY (date, stock_id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE quarterly_eps (
                  date TEXT, stock_id TEXT, year INTEGER, quarter INTEGER,
                  eps_basic REAL, eps_diluted REAL,
                  PRIMARY KEY (date, stock_id)
                )
                """
            )
        )


class ScreeningBulkContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        _create_chip_schema(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_tdcc_staleness_guard_and_one_period_standardization(self) -> None:
        self.assertEqual(MAX_TDCC_STALE_DAYS, 21)
        with self.engine.begin() as conn:
            # 3 snapshots ending 2026-11-06: 10-22 (1000), 10-30 (1100), 11-06 (1050)
            # 1-period delta (11-06 vs 10-30) = -50; 2-period delta would have been +50!
            for d_str, small_p, total_p in [
                ("2026-10-22", 600, 1000),
                ("2026-10-30", 650, 1100),
                ("2026-11-06", 620, 1050),
            ]:
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, '2330', '1', :p, 10.0, 1000)"),
                    {"d": d_str, "p": small_p},
                )
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, '2330', '17', :p, 100.0, 10000)"),
                    {"d": d_str, "p": total_p},
                )

        with Session(self.engine) as db:
            # Fresh as_of (7 days after 11-06 <= 21) -> valid 1-period delta = -50
            fresh_chg = bulk_custodian_change(db, date(2026, 11, 13))["2330"]
            self.assertFalse(fresh_chg["tdcc_stale"])
            self.assertEqual(fresh_chg["tdcc_date"], "2026-11-06")
            self.assertEqual(fresh_chg["stale_days"], 7)
            self.assertEqual(fresh_chg["delta"], -50.0)
            self.assertTrue(fresh_chg["custodian_accounts_decreasing"])

            fresh_struct = bulk_custodian_structure(db, date(2026, 11, 13))["2330"]
            self.assertFalse(fresh_struct["tdcc_stale"])
            self.assertTrue(fresh_struct["available"])
            self.assertEqual(fresh_struct["small_people_change"], -30)
            self.assertTrue(fresh_struct["retail_selling"])
            self.assertFalse(fresh_struct["retail_buying"])

            # Stale as_of (48 days after 11-06 > 21, matching production 2026-12-24) -> None/unknown!
            stale_chg = bulk_custodian_change(db, date(2026, 12, 24))["2330"]
            self.assertTrue(stale_chg["tdcc_stale"])
            self.assertEqual(stale_chg["stale_days"], 48)
            self.assertIsNone(stale_chg["delta"])
            self.assertIsNone(stale_chg["custodian_accounts_decreasing"])

            stale_struct = bulk_custodian_structure(db, date(2026, 12, 24))["2330"]
            self.assertTrue(stale_struct["tdcc_stale"])
            self.assertFalse(stale_struct["available"])
            self.assertIsNone(stale_struct["small_people_change"])
            self.assertIsNone(stale_struct["retail_selling"])
            self.assertIsNone(stale_struct["retail_buying"])

    def test_unanimous_buyer_top10_balance_ratio_and_vol_pct_helpers(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 22)
        as_of = days[-1]
        with self.engine.begin() as conn:
            for d in days:
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:d, '2330', 100, 102, 99, 101, 1000, 100, 0.2, 60, 50)"),
                    {"d": d.isoformat()},
                )
                # Institutional in shares: +100,000 Foreign (+100 lots), +50,000 Trust (+50 lots)
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Foreign_Investor', 100000, 0)"),
                    {"d": d.isoformat()},
                )
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Investment_Trust', 50000, 0)"),
                    {"d": d.isoformat()},
                )
                # daily_chip in board lots (NOT divided by 1000!): unanimous buying (sell=0)
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, '2330', 'B1', '凱基', 100.0, 200, 0)"),
                    {"d": d.isoformat()},
                )
            # Stale stock 2454: Trust only 10 sessions ago
            conn.execute(
                text("INSERT INTO institutional_daily VALUES (:d, '2454', 'Investment_Trust', 0, 500000)"),
                {"d": days[0].isoformat()},
            )

        with Session(self.engine) as db:
            bf = bulk_branch_factors(db, as_of)["2330"]
            self.assertEqual(bf["top10_sell_net"], 0.0)
            self.assertEqual(bf["top10_balance_ratio"], 99.0)

            bn = bulk_branch_nets(db, as_of, (1, 5))["2330"]
            self.assertEqual(bn[1], 200.0)
            self.assertEqual(bn[5], 1000.0)
            self.assertAlmostEqual(bn["main_5d_vol_pct"], 20.0)  # 1000 / 5000 * 100
            self.assertEqual(bn["branch_as_of"], as_of.isoformat())

            tm_all = bulk_trust_metrics(db, as_of, strict_recency=False)
            self.assertTrue(tm_all["2330"]["is_fresh"])
            self.assertAlmostEqual(tm_all["2330"]["trust_2d_vol_pct"], 5.0)  # 100 / 2000 * 100
            self.assertEqual(tm_all["2330"]["trust_as_of"], as_of.isoformat())
            self.assertFalse(tm_all["2454"]["is_fresh"])

            tm_strict = bulk_trust_metrics(db, as_of, strict_recency=True)
            self.assertIn("2330", tm_strict)
            self.assertNotIn("2454", tm_strict)

            inst5 = bulk_institutional_5d_net(db, as_of)["2330"]
            self.assertAlmostEqual(inst5["foreign_5d_lots"], 500.0)
            self.assertAlmostEqual(inst5["trust_5d_lots"], 250.0)
            self.assertAlmostEqual(inst5["inst_5d_net_lots"], 750.0)
            self.assertAlmostEqual(inst5["inst_5d_vol_pct"], 15.0)
            self.assertAlmostEqual(inst5["inst_20d_net_lots"], 3000.0)
            self.assertAlmostEqual(inst5["inst_20d_vol_pct"], 15.0)
            self.assertTrue(inst5["is_fresh"])


class ChipStrengthAndInstitutionalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        _create_chip_schema(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_resolve_main_force_ratio_day_by_day_and_profit_ratio_non_trading_as_of(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO kline_technical VALUES ('2026-07-06', '2330', 100, 102, 98, 100, 1000, 100, 0, 50, 50)"))
            conn.execute(text("INSERT INTO kline_technical VALUES ('2026-07-10', '2330', 110, 112, 108, 110, 1000, 105, 0, 60, 50)"))
            # Institutional row is stale (2026-07-06) + zero placeholder on 2026-07-10; branch has active flow on 2026-07-10!
            conn.execute(text("INSERT INTO institutional_daily VALUES ('2026-07-06', '2330', 'Foreign_Investor', 200000, 0)"))
            conn.execute(text("INSERT INTO institutional_daily VALUES ('2026-07-10', '2330', 'Investment_Trust', 0, 0)"))
            conn.execute(text("INSERT INTO daily_chip VALUES ('2026-07-10', '2330', 'B1', '凱基', 110.0, 150, 50)"))

        with Session(self.engine) as db:
            ratio, d, src = resolve_main_force_ratio(db, "2330", date(2026, 7, 10))
            self.assertEqual(src, "branch")
            self.assertEqual(d, date(2026, 7, 10))
            self.assertAlmostEqual(ratio, 10.0)  # (150-50)/1000 * 100

            # Weekend as_of (2026-07-12 Sunday) still resolves profit_ratio from <= as_of bars
            pr = profit_ratio(db, "2330", date(2026, 7, 12))
            self.assertIsNotNone(pr)
            self.assertGreater(pr, 0.0)

    def test_custodian_weeks_and_staleness_in_chip_strength(self) -> None:
        with self.engine.begin() as conn:
            for d_str, ppl in [("2026-10-22", 1000), ("2026-10-30", 1200), ("2026-11-06", 1080)]:
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, '2330', '17', :p, 100.0, 10000)"),
                    {"d": d_str, "p": ppl},
                )
        with Session(self.engine) as db:
            r1 = custodian_change_rate(db, "2330", date(2026, 11, 10), weeks=1)
            r2 = custodian_change_rate(db, "2330", date(2026, 11, 10), weeks=2)
            self.assertAlmostEqual(r1, -10.0)  # (1080 - 1200) / 1200
            self.assertAlmostEqual(r2, 8.0)    # (1080 - 1000) / 1000

            stale_sum = custodian_change_summary(db, "2330", date(2026, 12, 24))
            self.assertTrue(stale_sum["tdcc_stale"])
            self.assertIsNone(stale_sum["change_rate_pct"])

    def test_institutional_behavior_breaks_on_leading_zero_streak(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 10)
        bars = [
            {"date": d.isoformat(), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 2000}
            for d in days
        ]
        with self.engine.begin() as conn:
            # Trust bought 4 consecutive days on days[2..5], then 0 on days[6..9]
            for d in days[2:6]:
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Investment_Trust', 100000, 0)"),
                    {"d": d.isoformat()},
                )
            for d in days[6:]:
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Investment_Trust', 0, 0)"),
                    {"d": d.isoformat()},
                )
        with Session(self.engine) as db:
            summary = institutional_behavior_summary(db, "2330", days[-1], bars=bars)
        trust_row = next(r for r in summary["institutions"] if r["id"] == "Investment_Trust")
        self.assertEqual(trust_row["net_1d_lots"], 0.0)
        self.assertEqual(trust_row["streak_days"], 0)
        self.assertIsNone(trust_row["streak_side"])
        self.assertIsNotNone(trust_row["net_20d_volume_pct"])

    def test_chip_conclusion_calibration_no_clamp_no_double_count_zero_dealer_stale_tdcc(self) -> None:
        # 1) ±15% clamp differentiates Foreign +3% vs +12%
        inst_3 = {"institutions": [{"id": "Foreign_Investor", "net_5d_volume_pct": 3.0, "net_20d_volume_pct": 3.0}], "signals": []}
        inst_12 = {"institutions": [{"id": "Foreign_Investor", "net_5d_volume_pct": 12.0, "net_20d_volume_pct": 12.0}], "signals": []}
        c3 = chip_conclusion({}, inst_3, {})
        c12 = chip_conclusion({}, inst_12, {})
        self.assertGreater(c12["score"], c3["score"] + 1.0)

        # 2) No double-counting with institutional.signals
        inst_12_sig = {**inst_12, "signals": [{"tone": "positive", "title": "x"}, {"tone": "positive", "title": "y"}]}
        self.assertEqual(chip_conclusion({}, inst_12, {})["score"], chip_conclusion({}, inst_12_sig, {})["score"])

        # 3) Dealer_Self has 0.0 weight
        inst_dealer = {"institutions": [{"id": "Dealer_Self", "net_5d_volume_pct": 15.0, "net_20d_volume_pct": 15.0}], "signals": []}
        self.assertEqual(chip_conclusion({}, inst_dealer, {})["score"], 0.0)

        # 4) Stale TDCC contributes 0.0; fresh symmetric TDCC contributes ±0.8
        stale_chip = {"custodian_change_rate_pct": -5.0, "custodian_stale": True, "custodian": {"tdcc_stale": True}}
        self.assertEqual(chip_conclusion(stale_chip, {}, {})["score"], 0.0)
        fresh_bull = chip_conclusion({"custodian_change_rate_pct": -1.0, "custodian_stale": False}, {}, {})
        fresh_bear = chip_conclusion({"custodian_change_rate_pct": 1.0, "custodian_stale": False}, {}, {})
        self.assertAlmostEqual(fresh_bull["score"], 0.8)
        self.assertAlmostEqual(fresh_bear["score"], -0.8)


class KeyBranchAndClassifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        _create_chip_schema(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_consecutive_trading_day_flip_and_retained_active_5d_dumper_and_no_drift_inflation(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 35)  # ends Friday 2026-07-17
        as_of = days[-1]
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            # Steadily rising stock (+1% every single day!) to test drift-adjusted excess return
            px = 100.0
            for d in days:
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:d, '2330', :o, :h, :l, :c, 5000, :c, 1.0, 70, 60)"),
                    {"d": d.isoformat(), "o": px, "h": px * 1.01, "l": px * 0.99, "c": px},
                )
                px *= 1.01

            # Branch SWING1: buys every Monday, sells every Thursday (3 calendar days <= 4,
            # but 3 trading days != consecutive T+1 -> MUST NOT be counted as overnight flip!)
            for d in days:
                if d.weekday() == 0:
                    conn.execute(
                        text("INSERT INTO daily_chip VALUES (:d, '2330', 'SWING1', '波段測試', 100.0, 200, 0)"),
                        {"d": d.isoformat()},
                    )
                elif d.weekday() == 3:
                    conn.execute(
                        text("INSERT INTO daily_chip VALUES (:d, '2330', 'SWING1', '波段測試', 100.0, 0, 150)"),
                        {"d": d.isoformat()},
                    )

            # Branch DUMPER0: bought +300 early, dumped -300 on as_of -> 180d total_net == 0,
            # MUST still be retained in recent_selling & recent_battle!
            conn.execute(
                text("INSERT INTO daily_chip VALUES (:d, '2330', 'DUMPER0', '歸零大賣', 100.0, 300, 0)"),
                {"d": days[5].isoformat()},
            )
            conn.execute(
                text("INSERT INTO daily_chip VALUES (:d, '2330', 'DUMPER0', '歸零大賣', 130.0, 0, 300)"),
                {"d": as_of.isoformat()},
            )

            # Branch STALE1: bought 3 times 20 days ago, inactive recently -> activity_streak MUST be 0!
            for d in days[2:5]:
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, '2330', 'STALE1', '沉寂分點', 100.0, 100, 0)"),
                    {"d": d.isoformat()},
                )

        with Session(self.engine) as db:
            res = analyze_stock_key_branches(db, "2330", as_of=as_of, use_nature_cache=False)
        by_id = {b["securities_trader_id"]: b for b in res["branches"]}

        # 1) SWING1 Monday->Thursday is NOT a T+1 overnight flip!
        self.assertIn("SWING1", by_id)
        self.assertIsNone(by_id["SWING1"]["overnight_flip_rate"])
        # 2) Drift-adjusted excess return on constant +1%/day stock is ~0%, not inflated!
        if by_id["SWING1"]["edge_t5"] is not None:
            self.assertAlmostEqual(by_id["SWING1"]["edge_t5"], 0.0, places=2)
        self.assertEqual(res["key_branch_count"], 0)

        # 3) DUMPER0 with total_net==0 and recent_5d_net==-300 is retained in recent_selling!
        self.assertIn("DUMPER0", {b["securities_trader_id"] for b in res["recent_selling"]})

        # 4) STALE1 inactive for 30 days has activity_streak == 0!
        self.assertIn("STALE1", by_id)
        self.assertEqual(by_id["STALE1"]["activity_streak"], 0)
        self.assertIsNone(by_id["STALE1"]["activity_streak_side"])

    def test_recent_battle_symmetry_no_buyer_bias(self) -> None:
        rows = [
            {"securities_trader_id": "B1", "securities_trader": "買方", "recent_5d_net": 500, "key_score": 45.0, "battle_quality_score": 40.0, "confidence_score": 25.0},
            {"securities_trader_id": "S1", "securities_trader": "賣方", "recent_5d_net": -500, "key_score": 35.0, "battle_quality_score": 40.0, "confidence_score": 0.0},
        ]
        battle = _build_recent_battle(rows, market_volume_5d=10000.0, coverage_days=5)
        self.assertEqual(battle["winner"], "balanced")
        self.assertEqual(battle["buyers"]["score"], battle["sellers"]["score"])
        self.assertEqual(battle["score_gap"], 0.0)

    def test_key_branch_stocks_concentration_and_min_total_net_and_branch_classifier(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 20)
        as_of = days[-1]
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體'), ('2317', '鴻海', '電子')"))
            # Stock 2330: 5 buyers (+100 each = +500 positive) and 1 seller (-400) -> total_net = +100.
            # Top 3 buyers = +300 -> true concentration = 300/500 = 0.60 (NOT min(1.0, 300/100) = 1.0!).
            for idx in range(5):
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, '2330', :tid, :tn, 100.0, 100, 0)"),
                    {"d": as_of.isoformat(), "tid": f"B{idx}", "tn": f"買{idx}"},
                )
            conn.execute(
                text("INSERT INTO daily_chip VALUES (:d, '2330', 'S1', '大賣', 100.0, 0, 400)"),
                {"d": as_of.isoformat()},
            )
            # Stock 2317: total_net = +20 < min_total_net=50 -> MUST be filtered out!
            conn.execute(
                text("INSERT INTO daily_chip VALUES (:d, '2317', 'B1', '小買', 100.0, 20, 0)"),
                {"d": as_of.isoformat()},
            )
            # Large net-selling broker BIGSELL (avg_vol=200 >= 50 over 12 days) -> NATURE_SWING, NOT NATURE_RETAIL!
            for d in days[:12]:
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, '9999', 'BIGSELL', '大型分點', 100.0, 20, 180)"),
                    {"d": d.isoformat()},
                )
            # Single-pair flipper ONEFLIP (only 1 buy->sell pair + 10 pure buy days) -> NOT NATURE_NEXT_DAY!
            conn.execute(text("INSERT INTO daily_chip VALUES (:d, '9999', 'ONEFLIP', '單次翻轉', 100.0, 100, 0)"), {"d": days[0].isoformat()})
            conn.execute(text("INSERT INTO daily_chip VALUES (:d, '9999', 'ONEFLIP', '單次翻轉', 100.0, 0, 100)"), {"d": days[1].isoformat()})
            for d in days[5:15]:
                conn.execute(text("INSERT INTO daily_chip VALUES (:d, '9999', 'ONEFLIP', '單次翻轉', 100.0, 100, 0)"), {"d": d.isoformat()})

        with Session(self.engine) as db:
            kb = key_branch_stocks(db, as_of, lookback=10, min_total_net=50, use_nature_cache=False)
            self.assertEqual([r["stock_id"] for r in kb], ["2330"])
            self.assertAlmostEqual(kb[0]["top3_concentration"], 0.60, places=4)
            self.assertFalse(kb[0]["below_min_total_net"])

            self.assertEqual(
                classify_branch_from_history(db, "BIGSELL", as_of=as_of, use_nature_cache=False),
                NATURE_SWING,
            )
            self.assertNotEqual(
                classify_branch_from_history(db, "ONEFLIP", as_of=as_of, use_nature_cache=False),
                NATURE_NEXT_DAY,
            )

    def test_swing_main_stocks_uses_true_20d_ma20_and_exposes_net_20d(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 22)
        as_of = days[-1]
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            # First 12 days close = 120, last 10 days close = 100 -> last_close = 105:
            # 10d avg = 100.5 (105 > 100.5 would pass), but true 20d MA20 = 110.25 (105 < 110.25 MUST reject!)
            for idx, d in enumerate(days):
                c = 120.0 if idx < 12 else (105.0 if idx == len(days) - 1 else 100.0)
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:d, '2330', :c, :c, :c, :c, 2000, :c, 0, 50, 50)"),
                    {"d": d.isoformat(), "c": c},
                )
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Foreign_Investor', 500000, 0)"),
                    {"d": d.isoformat()},
                )
        with Session(self.engine) as db:
            # lookback=10 must STILL compare against true 20-day MA20 (110.25) and reject 105.0!
            self.assertEqual(swing_main_stocks(db, as_of, lookback=10, min_net=2000), [])
            # Raise last_close to 115.0 (> true MA20) -> passes and includes net_20d + net_10d!
            db.execute(
                text("UPDATE kline_technical SET close=115.0 WHERE stock_id='2330' AND date=:d"),
                {"d": as_of.isoformat()},
            )
            db.commit()
            res = swing_main_stocks(db, as_of, lookback=10, min_net=2000)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["net_20d"], res[0]["net_10d"])


class ScreeningEngineOverhaulTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        _create_chip_schema(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_high_risk_blocks_collinear_tdcc_without_main_sell_and_blocks_downtrends(self) -> None:
        kline = pd.DataFrame(
            [
                {"stock_id": "3702", "volume": 5000, "close": 110.0, "kd_k": 80.0, "kd_d": 70.0},
                {"stock_id": "1303", "volume": 5000, "close": 85.0, "kd_k": 20.0, "kd_d": 30.0},
                {"stock_id": "9999", "volume": 5000, "close": 120.0, "kd_k": 80.0, "kd_d": 70.0},
            ]
        )
        with Session(self.engine) as db, patch(
            "backend.services.screening_engine.bulk_kline_on_date", return_value=kline
        ), patch(
            "backend.services.screening_engine.bulk_branch_nets",
            return_value={
                "3702": {1: 500.0, 5: 2000.0, 10: 5000.0},   # Main force BUYING!
                "1303": {1: -500.0, 5: -2000.0, 10: -5000.0},
                "9999": {1: -500.0, 5: -2000.0, 10: -5000.0},
            },
        ), patch(
            "backend.services.screening_engine.bulk_institutional_nets", return_value={}
        ), patch(
            "backend.services.screening_engine.bulk_price_change_pct",
            return_value={"3702": 15.0, "1303": -14.8, "9999": 18.0},
        ), patch(
            "backend.services.screening_engine.bulk_custodian_structure",
            return_value={
                sid: {"available": True, "small_people_change": 100, "small_percent_change": 0.5, "tdcc_stale": False}
                for sid in ("3702", "1303", "9999")
            },
        ), patch(
            "backend.services.screening_engine.bulk_custodian_change",
            return_value={
                sid: {"people": 5000, "delta": 200.0, "tdcc_stale": False}
                for sid in ("3702", "1303", "9999")
            },
        ):
            items = screening_high_risk(db, date(2026, 7, 10))
        # Only 9999 qualifies: 3702 rejected (main buying), 1303 rejected (already down -14.8%)!
        self.assertEqual([x["stock_id"] for x in items], ["9999"])
        self.assertEqual(items[0]["required"], 3)
        self.assertEqual(items[0]["score"], 4)

    def test_rising_storm_deduplicates_collinear_tdcc_into_one_vote(self) -> None:
        kline = pd.DataFrame([{"stock_id": "2330", "volume": 2000, "close": 100.0, "kd_k": 60.0, "kd_d": 50.0}])
        with Session(self.engine) as db, patch(
            "backend.services.screening_engine.bulk_kline_on_date", return_value=kline
        ), patch(
            "backend.services.screening_engine.bulk_branch_nets",
            return_value={"2330": {1: 50.0, 5: 100.0, 10: 200.0}},
        ), patch(
            "backend.services.screening_engine.bulk_institutional_nets", return_value={}
        ), patch(
            "backend.services.screening_engine.bulk_branch_factors",
            return_value={"2330": {"max_side": "buy", "max_ratio": 0.05, "top10_balance_ratio": 0.5}},
        ), patch(
            "backend.services.screening_engine.bulk_trust_metrics",
            return_value={"2330": {"available": True, "ratio_2d_pct": 1.0, "two_day_buy": False}},
        ), patch(
            "backend.services.screening_engine.bulk_custodian_structure",
            return_value={"2330": {"available": True, "small_people_change": -50, "tdcc_stale": False}},
        ), patch(
            "backend.services.screening_engine.bulk_custodian_change",
            return_value={"2330": {"people": 1000, "delta": -100.0, "tdcc_stale": False}},
        ):
            # Only TDCC passes (1 combined vote < 2 required) -> MUST NOT qualify!
            self.assertEqual(screening_rising_storm(db, date(2026, 7, 10)), [])

    def test_seven_factors_net_score_and_generate_signal_precedence(self) -> None:
        as_of = date(2026, 7, 10)
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic VALUES ('1102', '亞泥', '水泥')"))
            conn.execute(text("INSERT INTO kline_technical VALUES (:d, '1102', 40, 41, 39, 40, 3000, 42, -0.2, 30, 40)"), {"d": as_of.isoformat()})
            conn.execute(text("INSERT INTO institutional_daily VALUES (:d, '1102', 'Foreign_Investor', 100000, 0)"), {"d": as_of.isoformat()})

        with Session(self.engine) as db:
            # bull=1, bear=4 (net_score=-3) -> MUST be strong_sell, NEVER observe_buy!
            sig_heavy_bear = generate_signal(
                db, "1102", as_of,
                seven_result={"stock_id": "1102", "count_bull": 1, "count_bear": 4},
            )
            self.assertEqual(sig_heavy_bear["signal_type"], "strong_sell")
            self.assertEqual(sig_heavy_bear["net_score"], -3)

            # bull=1, bear=3 (net_score=-2) -> normal_sell, NEVER observe_buy!
            sig_bear = generate_signal(
                db, "1102", as_of,
                seven_result={"stock_id": "1102", "count_bull": 1, "count_bear": 3},
            )
            self.assertEqual(sig_bear["signal_type"], "normal_sell")

            # bull=4, bear=0 -> achievable strong_buy!
            sig_strong_buy = generate_signal(
                db, "1102", as_of,
                seven_result={"stock_id": "1102", "count_bull": 4, "count_bear": 0},
            )
            self.assertEqual(sig_strong_buy["signal_type"], "strong_buy")

    def test_triple_confirmation_rejects_down_black_candle_and_unclamps_score(self) -> None:
        days = _weekdays_ending(date(2026, 7, 17), 95)
        as_of = days[-1]
        group_map = {"2330": "AI先進製程", "2303": "AI先進製程", "2454": "AI先進製程"}
        with self.engine.begin() as conn:
            for sid, name in [("2330", "台積電"), ("2303", "聯電"), ("2454", "聯發科")]:
                conn.execute(text("INSERT INTO stock_basic VALUES (:s, :n, '半導體')"), {"s": sid, "n": name})
                conn.execute(text("INSERT INTO monthly_revenue VALUES ('2026-06-01', :s, 1200, 15.0, 2026, 6)"), {"s": sid})
                conn.execute(text("INSERT INTO quarterly_eps VALUES ('2026-03-31', :s, 2026, 1, 2.0, 2.0)"), {"s": sid})
                for idx, d in enumerate(days):
                    is_last = idx == len(days) - 1
                    if is_last and sid == "2303":
                        # High-volume DOWN black distribution candle (close < prev_close AND close < open)!
                        o, h, lo, c, v = 104.0, 105.0, 98.0, 99.0, 4000
                    elif is_last:
                        o, h, lo, c, v = 101.0, 106.0, 100.0, 105.0, 3200
                    else:
                        o, h, lo, c, v = 99.5, 102.0, 99.0, 100.0, 1800
                    conn.execute(
                        text("INSERT INTO kline_technical VALUES (:d, :s, :o, :h, :l, :c, :v, 100.0, 0.3, 60, 50)"),
                        {"d": d.isoformat(), "s": sid, "o": o, "h": h, "l": lo, "c": c, "v": v},
                    )
                for d in days[-3:]:
                    conn.execute(
                        text("INSERT INTO institutional_daily VALUES (:d, :s, 'Investment_Trust', 200000, 0)"),
                        {"d": d.isoformat(), "s": sid},
                    )
        with Session(self.engine) as db:
            res = screening_triple_confirmation(db, as_of=as_of, pit_strict=True, group_map=group_map)
        sids = [x["stock_id"] for x in res]
        self.assertIn("2330", sids)
        self.assertIn("2454", sids)
        self.assertNotIn("2303", sids)  # Down black candle rejected!
        for item in res:
            self.assertLess(item["ranking_score"], 100.0)
            self.assertGreaterEqual(item["ranking_score"], 60.0)
            self.assertEqual([f["state"] for f in item["factor_states"]], ["pass", "pass", "pass"])
            self.assertTrue(item["pillar_details"]["positive_candle"])


class SignalAlignmentTests(unittest.TestCase):
    def test_signal_alignment_all_conflict_codes_and_aligned_states(self) -> None:
        # 1) Quarantined data
        a_q = build_signal_alignment(
            {"level": "good"}, {}, {"market_view": {"quality_status": "quarantined", "stance": "bearish"}}
        )
        self.assertEqual(a_q["conflict_code"], "quarantined_data")
        self.assertEqual(a_q["severity"], "warning")

        # 2) Exit alert override
        a_ex = build_signal_alignment(
            {"level": "good"},
            {},
            {"decision": "wait_for_signal", "final_decision": "avoid_or_reduce", "exit_alert": {"triggered": True}, "market_view": {"stance": "bullish"}},
        )
        self.assertEqual(a_ex["conflict_code"], "exit_alert_override")
        self.assertEqual(a_ex["severity"], "warning")

        # 3) Distribution candle vs chip
        a_dist = build_signal_alignment(
            {"level": "good"},
            {},
            {"decision": "avoid_or_reduce", "family": "distribution_warning", "is_active_signal": True, "market_view": {"stance": "bearish"}},
        )
        self.assertEqual(a_dist["conflict_code"], "distribution_candle_vs_chip")

        # 4) Chip gate mismatch
        a_gate = build_signal_alignment(
            {"level": "good"},
            {},
            {"decision": "wait_chip_confirmation", "market_view": {"stance": "bullish"}},
        )
        self.assertEqual(a_gate["conflict_code"], "chip_gate_mismatch")

        # 5) Valuation / setup veto
        a_val = build_signal_alignment(
            {"level": "good"},
            {},
            {"final_decision": "wait_integrated_confirmation", "integrated": {"risk_flags": ["估值為昂貴"]}, "market_view": {"stance": "bullish"}},
        )
        self.assertEqual(a_val["conflict_code"], "valuation_or_setup_veto")
        self.assertEqual(a_val["axes"][2]["blocker"], "估值為昂貴")

        # 6) Low-vol / OHLCV vs chip divergence
        a_lv = build_signal_alignment(
            {"level": "good"},
            {"recent_battle": {"winner": "buyers"}},
            {"decision": "wait_for_signal", "market_view": {"stance": "bearish"}},
        )
        self.assertEqual(a_lv["conflict_code"], "low_vol_vs_chip")
        self.assertEqual(a_lv["status"], "diverged")

        # 7) Aligned bullish
        a_ok = build_signal_alignment(
            {"level": "good"},
            {},
            {"decision": "wait_for_signal", "market_view": {"stance": "bullish", "conviction": "medium", "score": 30.0}},
        )
        self.assertEqual(a_ok["status"], "aligned_bullish")
        self.assertEqual(a_ok["conflict_code"], "none")
        self.assertEqual(a_ok["severity"], "none")

        # 8) Low-conviction market_view (conviction="low" or |score| < 15) stays neutral/silent
        a_low_conv = build_signal_alignment(
            {"level": "good"},
            {},
            {"decision": "wait_for_signal", "market_view": {"stance": "bearish", "conviction": "low", "score": -8.0}},
        )
        self.assertEqual(a_low_conv["status"], "neutral")
        self.assertEqual(a_low_conv["conflict_code"], "none")
        self.assertEqual(a_low_conv["severity"], "none")

        # 9) Actionable long decision vs non-low-conviction bearish market_view with neutral chip -> diverged/low_vol_vs_chip
        a_long_vs_bear = build_signal_alignment(
            {"level": "neutral"},
            {},
            {
                "decision": "wait_entry_open",
                "evidence_gate": {"actionable": True},
                "market_view": {"stance": "bearish", "conviction": "medium", "score": -32.0},
            },
        )
        self.assertEqual(a_long_vs_bear["status"], "diverged")
        self.assertEqual(a_long_vs_bear["conflict_code"], "low_vol_vs_chip")
        self.assertEqual(a_long_vs_bear["severity"], "info")

    def test_chip_conclusion_sanitizes_non_finite_inputs(self) -> None:
        # Inf - Inf in recent_battle previously evaluated to NaN and injected +1.2 via max(-1.2, min(1.2, nan))!
        res = chip_conclusion(
            {"custodian_change_rate_pct": float("-inf"), "custodian_stale": False},
            {
                "institutions": [
                    {"id": "Foreign_Investor", "net_5d_volume_pct": float("inf"), "net_20d_volume_pct": float("nan")},
                    {"id": "Investment_Trust", "net_5d_volume_pct": float("-inf"), "net_20d_volume_pct": float("inf")},
                ],
                "signals": [],
            },
            {
                "recent_battle": {
                    "coverage_days": 5,
                    "winner": "sellers",
                    "buyers": {"score": float("inf")},
                    "sellers": {"score": float("inf")},
                },
                "branches": [
                    {"is_key": True, "recent_5d_net": float("inf")},
                    {"is_key": True, "recent_5d_net": float("nan")},
                ],
            },
        )
        self.assertEqual(res["score"], 0.0)
        self.assertEqual(res["level"], "neutral")

    def test_static_export_fallback_payload_includes_signal_alignment(self) -> None:
        from scripts.export_static_api import stock_analysis_fallback_payload

        payload = stock_analysis_fallback_payload("2330", "台積電", {}, {})
        self.assertIn("signal_alignment", payload)
        self.assertEqual(payload["signal_alignment"]["status"], "neutral")
        self.assertEqual(payload["signal_alignment"]["conflict_code"], "none")
        self.assertEqual(len(payload["signal_alignment"]["axes"]), 3)


if __name__ == "__main__":
    unittest.main()
