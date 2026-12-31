from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import backend.models  # noqa: F401  # register all ORM tables on Base.metadata
from backend.database import Base
from backend.services.backtest import backtest_strong_buy, backtest_strong_buy_detailed
from backend.services.db_migrations import run_migrations
from backend.services.branch_classifier import (
    NATURE_ACCUMULATE,
    NATURE_NEXT_DAY,
    NATURE_SWING,
    classify_branch_from_history,
    key_branch_stocks,
    swing_main_stocks,
)
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import (
    etf_recommendations,
    etf_top_holdings_ranking,
    latest_holding_date,
    stock_etf_exposure,
    stock_etf_reverse_lookup,
    stock_flow_ranking,
)
from backend.services.key_branch_analyzer import analyze_stock_key_branches, history_coverage
from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.pattern_ranker import (
    compute_pattern_rankings_pit,
    get_pattern_rankings,
    rebuild_pattern_rank_cache,
)
from backend.services.screening_bulk import (
    bulk_branch_nets,
    bulk_custodian_change,
    bulk_custodian_structure,
    bulk_foreign_trust_series,
    bulk_institutional_nets,
    bulk_kd_cross,
    bulk_price_change_pct,
    bulk_trust_metrics,
)
from backend.services.screening_engine import (
    generate_signal,
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.strategy_lab import ROUND_TRIP_COST_PCT, SLIPPAGE_BPS_PER_SIDE
from backend.services.valuation_engine import (
    _detect_split_quarantine_cutoff_ym,
    _resolve_quarter_key,
    _resolve_revenue_ym,
    _tier_from_price,
    build_monthly_pe,
    estimate_eps,
    evaluate_valuation_pit,
    get_valuation,
    list_valuations,
    rebuild_valuation_snapshot,
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def _open_readonly_session(db_path: Path):
    uri = f"sqlite+pysqlite:///file:{db_path}?mode=ro&immutable=1&uri=true"
    engine = create_engine(uri, connect_args={"uri": True})
    try:
        with Session(engine) as db:
            db.execute(text("PRAGMA query_only=ON"))
            yield db
    finally:
        engine.dispose()


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _expected_tw_net_long(entry_open: float, exit_close: float) -> float:
    slip = SLIPPAGE_BPS_PER_SIDE / 10000.0
    eff_in = entry_open * (1.0 + slip)
    eff_out = exit_close * (1.0 - slip)
    return (eff_out / eff_in - 1.0) * 100.0 - ROUND_TRIP_COST_PCT


class ScreeningAndBacktestPitTests(unittest.TestCase):
    def _build_triple_confirmation_db(
        self,
        as_of: date,
        *,
        minimal_rev_schema: bool = False,
        minimal_eps_schema: bool = False,
    ):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(
                text(
                    "CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL,
                      volume INTEGER, ma20 REAL, ma20_slope_pct REAL,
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
            if minimal_rev_schema:
                conn.execute(
                    text(
                        """
                        CREATE TABLE monthly_revenue (
                          date TEXT, stock_id TEXT, revenue REAL, yoy_pct REAL,
                          PRIMARY KEY (date, stock_id)
                        )
                        """
                    )
                )
            else:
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
            if minimal_eps_schema:
                conn.execute(
                    text(
                        """
                        CREATE TABLE quarterly_eps (
                          date TEXT, stock_id TEXT, eps_basic REAL, eps_diluted REAL,
                          PRIMARY KEY (date, stock_id)
                        )
                        """
                    )
                )
            else:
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

            # Build 95 trading days ending exactly on as_of.
            # Find enough calendar days back to yield >= 95 weekdays ending on as_of.
            days: list[date] = []
            cur = as_of
            while len(days) < 95:
                if cur.weekday() < 5:
                    days.append(cur)
                cur -= timedelta(days=1)
            days.reverse()

            for sid, name in [("2330", "台積電"), ("2303", "聯電"), ("2454", "聯發科")]:
                conn.execute(
                    text("INSERT INTO stock_basic VALUES (:s, :n, '半導體')"),
                    {"s": sid, "n": name},
                )
                for idx, d in enumerate(days):
                    is_last = idx == len(days) - 1
                    close_px = 112.0 if is_last else 100.0
                    high_px = 113.0 if is_last else 102.0
                    vol = 3500 if is_last else 1800
                    conn.execute(
                        text(
                            """
                            INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct)
                            VALUES (:d, :s, :o, :h, :l, :c, :v, 100.0, 0.5)
                            """
                        ),
                        {"d": d.isoformat(), "s": sid, "o": close_px - 1.0, "h": high_px, "l": close_px - 2.0, "c": close_px, "v": vol},
                    )
                # Trust fresh entry in last 3 sessions (shares, /1000 -> lots)
                for d in days[-3:]:
                    conn.execute(
                        text(
                            """
                            INSERT INTO institutional_daily(date, stock_id, name, buy, sell)
                            VALUES (:d, :s, 'Investment_Trust', 500000, 0)
                            """
                        ),
                        {"d": d.isoformat(), "s": sid},
                    )
        return engine

    def test_triple_confirmation_monthly_revenue_filing_lag_and_december_rollover(self):
        # 1) Normal March revenue filing boundary: 2026-04-09 (excluded) vs 2026-04-10 (included).
        as_of_before = date(2026, 4, 9)
        as_of_on = date(2026, 4, 10)
        group_map = {"2330": "AI先進製程", "2303": "AI先進製程", "2454": "AI先進製程"}

        for test_as_of, expect_strict_hit in [(as_of_before, False), (as_of_on, True)]:
            engine = self._build_triple_confirmation_db(test_as_of)
            with engine.begin() as conn:
                for sid in ("2330", "2303", "2454"):
                    conn.execute(
                        text(
                            """
                            INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month)
                            VALUES
                              ('2026-02-01', :s, 1000, -5.0, 2026, 2),
                              ('2026-03-01', :s, 1400, 40.0, 2026, 3)
                            """
                        ),
                        {"s": sid},
                    )
                    conn.execute(
                        text(
                            """
                            INSERT INTO quarterly_eps(date, stock_id, year, quarter, eps_basic, eps_diluted)
                            VALUES ('2025-12-31', :s, 2025, 4, 5.0, 5.0)
                            """
                        ),
                        {"s": sid},
                    )
            with Session(engine) as db:
                legacy = screening_triple_confirmation(db, as_of=test_as_of, pit_strict=False, group_map=group_map)
                strict = screening_triple_confirmation(db, as_of=test_as_of, pit_strict=True, group_map=group_map)
            self.assertEqual(len(legacy), 3)
            if expect_strict_hit:
                self.assertEqual(len(strict), 3)
                self.assertTrue(all(x["fundamental_revenue_date"] == "2026-03-01" for x in strict))
                self.assertTrue(all(x["fundamental_revenue_yoy"] == 40.0 for x in strict))
            else:
                self.assertEqual(strict, [])
            engine.dispose()

        # 2) December rollover (2025-12 -> 2026-01-10) on BOTH full and minimal schemas (no revenue_year/month).
        for minimal in (False, True):
            for test_as_of, expect_hit in [(date(2026, 1, 9), False), (date(2026, 1, 12), True)]:
                engine = self._build_triple_confirmation_db(test_as_of, minimal_rev_schema=minimal)
                with engine.begin() as conn:
                    for sid in ("2330", "2303", "2454"):
                        if minimal:
                            conn.execute(
                                text(
                                    """
                                    INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct)
                                    VALUES
                                      ('2025-11-01', :s, 900, -10.0),
                                      ('2025-12-01', :s, 1500, 35.0)
                                    """
                                ),
                                {"s": sid},
                            )
                        else:
                            conn.execute(
                                text(
                                    """
                                    INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month)
                                    VALUES
                                      ('2025-11-01', :s, 900, -10.0, 2025, 11),
                                      ('2025-12-01', :s, 1500, 35.0, 2025, 12)
                                    """
                                ),
                                {"s": sid},
                            )
                        conn.execute(
                            text(
                                """
                                INSERT INTO quarterly_eps(date, stock_id, year, quarter, eps_basic, eps_diluted)
                                VALUES ('2025-09-30', :s, 2025, 3, 4.0, 4.0)
                                """
                            ),
                            {"s": sid},
                        )
                with Session(engine) as db:
                    strict = screening_triple_confirmation(db, as_of=test_as_of, pit_strict=True, group_map=group_map)
                if expect_hit:
                    self.assertEqual(len(strict), 3)
                    self.assertTrue(all(x["fundamental_revenue_date"] == "2025-12-01" for x in strict))
                else:
                    self.assertEqual(strict, [])
                engine.dispose()

    def test_triple_confirmation_quarterly_eps_statutory_lags(self):
        group_map = {"2330": "AI先進製程", "2303": "AI先進製程", "2454": "AI先進製程"}
        # (prev_q_date, prev_y, prev_q, cur_q_date, cur_y, cur_q, day_before_cutoff, day_on_cutoff)
        cases = [
            ("2025-12-31", 2025, 4, "2026-03-31", 2026, 1, date(2026, 5, 14), date(2026, 5, 15)),
            ("2026-03-31", 2026, 1, "2026-06-30", 2026, 2, date(2026, 8, 13), date(2026, 8, 14)),
            ("2026-06-30", 2026, 2, "2026-09-30", 2026, 3, date(2026, 11, 13), date(2026, 11, 16)),  # Nov 14 is Sat
            ("2025-09-30", 2025, 3, "2025-12-31", 2025, 4, date(2026, 3, 30), date(2026, 3, 31)),
        ]
        for prev_d, prev_y, prev_q, cur_d, cur_y, cur_q, d_before, d_on in cases:
            for test_as_of, expect_hit in [(d_before, False), (d_on, True)]:
                engine = self._build_triple_confirmation_db(test_as_of)
                with engine.begin() as conn:
                    for sid in ("2330", "2303", "2454"):
                        # Always-filed positive revenue (2 months earlier)
                        rev_d = date(test_as_of.year, max(1, test_as_of.month - 2), 1)
                        if test_as_of.month <= 2:
                            rev_d = date(test_as_of.year - 1, 10, 1)
                        conn.execute(
                            text(
                                """
                                INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month)
                                VALUES (:d, :s, 1200, 25.0, :ry, :rm)
                                """
                            ),
                            {"d": rev_d.isoformat(), "s": sid, "ry": rev_d.year, "rm": rev_d.month},
                        )
                        # Prior filed quarter has negative EPS (-1.0); new quarter has +6.0 EPS.
                        conn.execute(
                            text(
                                """
                                INSERT INTO quarterly_eps(date, stock_id, year, quarter, eps_basic, eps_diluted)
                                VALUES
                                  (:pd, :s, :py, :pq, -1.0, -1.0),
                                  (:cd, :s, :cy, :cq, 6.0, 6.0)
                                """
                            ),
                            {"pd": prev_d, "py": prev_y, "pq": prev_q, "cd": cur_d, "cy": cur_y, "cq": cur_q, "s": sid},
                        )
                with Session(engine) as db:
                    res = screening_triple_confirmation(db, as_of=test_as_of, pit_strict=True, group_map=group_map)
                if expect_hit:
                    self.assertEqual(len(res), 3, f"Expected hit on {test_as_of} for {cur_y}Q{cur_q}")
                    self.assertTrue(all(x["fundamental_eps_date"] == cur_d for x in res))
                    # Look-ahead invariance: inserting unfiled future revenue & EPS changes nothing.
                    with engine.begin() as conn:
                        for sid in ("2330", "2303", "2454"):
                            conn.execute(
                                text(
                                    """
                                    INSERT OR REPLACE INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month)
                                    VALUES (:d, :s, 9999, -99.0, :ry, :rm)
                                    """
                                ),
                                {"d": date(test_as_of.year, test_as_of.month, 1).isoformat(), "s": sid, "ry": test_as_of.year, "rm": test_as_of.month},
                            )
                            conn.execute(
                                text(
                                    """
                                    INSERT OR REPLACE INTO quarterly_eps(date, stock_id, year, quarter, eps_basic, eps_diluted)
                                    VALUES ('2027-03-31', :s, 2027, 1, -99.0, -99.0)
                                    """
                                ),
                                {"s": sid},
                            )
                    with Session(engine) as db:
                        res_after = screening_triple_confirmation(db, as_of=test_as_of, pit_strict=True, group_map=group_map)
                    self.assertEqual(res, res_after)
                else:
                    self.assertEqual(res, [], f"Expected exclusion on {test_as_of} before {cur_y}Q{cur_q} filing")
                engine.dispose()

    def test_triple_confirmation_group_map_isolates_from_stock_theme_cache(self):
        as_of = date(2026, 6, 15)
        engine = self._build_triple_confirmation_db(as_of)
        with engine.begin() as conn:
            for sid in ("2330", "2303", "2454"):
                conn.execute(
                    text(
                        """
                        INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month)
                        VALUES ('2026-05-01', :s, 1500, 30.0, 2026, 5)
                        """
                    ),
                    {"s": sid},
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO quarterly_eps(date, stock_id, year, quarter, eps_basic, eps_diluted)
                        VALUES ('2026-03-31', :s, 2026, 1, 5.0, 5.0)
                        """
                    ),
                    {"s": sid},
                )
                # Poison stock_theme_cache with distinct singleton groups (would fail total_n >= 3).
                conn.execute(
                    text("INSERT INTO stock_theme_cache VALUES (:s, :g, '[\"未來標籤\"]')"),
                    {"s": sid, "g": f"singleton_{sid}"},
                )
        injected = {"2330": "靜態半導體群", "2303": "靜態半導體群", "2454": "靜態半導體群"}
        with Session(engine) as db:
            # Without group_map, poisoned singleton groups yield 0 results.
            self.assertEqual(screening_triple_confirmation(db, as_of=as_of, pit_strict=True), [])
            # With injected group_map (and string as_of / as_of=None), stock_theme_cache is ignored.
            res_str = screening_triple_confirmation(db, as_of=as_of.isoformat(), pit_strict=True, group_map=injected)
            res_none = screening_triple_confirmation(db, as_of=None, pit_strict=True, group_map=injected)
        self.assertEqual(len(res_str), 3)
        self.assertEqual(res_str, res_none)
        self.assertTrue(all(x["precise_group"] == "靜態半導體群" for x in res_str))
        self.assertTrue(all("未來標籤" not in x["hot_tags"] for x in res_str))

        # Drop stock_theme_cache completely and confirm identical output.
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE stock_theme_cache"))
        with Session(engine) as db:
            res_no_table = screening_triple_confirmation(db, as_of=as_of, pit_strict=True, group_map=injected)
        self.assertEqual(res_str, res_no_table)
        engine.dispose()

    def test_screening_bulk_strict_recency_rejects_stale_and_preserves_lny_holiday(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        as_of = date(2026, 2, 23)  # First trading day after 12-day Lunar New Year break from 2026-02-11
        pre_lny = date(2026, 2, 11)
        prev_day = date(2026, 2, 10)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, volume INTEGER, close REAL, kd_k REAL, kd_d REAL,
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
                      date DATE, stock_id TEXT, securities_trader_id TEXT, buy INTEGER, sell INTEGER,
                      PRIMARY KEY (date, stock_id, securities_trader_id)
                    )
                    """
                )
            )
            # Stock 2330: active on as_of (2026-02-23) after 12-day LNY gap from 2026-02-11.
            # Stock 2317: stale (latest valid KD/flows on 2026-02-11, plus NULL KD on 2026-02-23).
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, volume, close, kd_k, kd_d) VALUES
                      (:d0, '2330', 1000, 100.0, 40.0, 50.0),
                      (:d1, '2330', 1200, 105.0, 45.0, 50.0),
                      (:d2, '2330', 1500, 115.0, 60.0, 50.0),
                      (:d0, '2317', 1000, 100.0, 40.0, 50.0),
                      (:d1, '2317', 1200, 112.0, 60.0, 50.0),
                      (:d2, '2317', 1200, 112.0, NULL, NULL),
                      (:d0, '2454', 1000, 100.0, 40.0, 50.0),
                      (:d1, '2454', 1000, 115.0, 60.0, 50.0)
                    """
                ),
                {"d0": prev_day.isoformat(), "d1": pre_lny.isoformat(), "d2": as_of.isoformat()},
            )
            # institutional_daily is in shares (2000 - 500 = 1500 shares = 1.5 lots).
            conn.execute(
                text(
                    """
                    INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES
                      (:d1, '2330', 'Foreign_Investor', 2000, 500),
                      (:d2, '2330', 'Foreign_Investor', 3000, 1000),
                      (:d1, '2330', 'Investment_Trust', 5000, 0),
                      (:d2, '2330', 'Investment_Trust', 6000, 0),
                      (:d1, '2317', 'Foreign_Investor', 4000, 0),
                      (:d1, '2317', 'Investment_Trust', 4000, 0),
                      (:d2, '2317', 'Foreign_Investor', 4000, 0),
                      (:d1, '2454', 'Investment_Trust', 5000, 0)
                    """
                ),
                {"d1": pre_lny.isoformat(), "d2": as_of.isoformat()},
            )
            # daily_chip is already in board lots (NOT divided by 1000).
            conn.execute(
                text(
                    """
                    INSERT INTO daily_chip(date, stock_id, securities_trader_id, buy, sell) VALUES
                      (:d1, '2330', 'B1', 100, 20),
                      (:d2, '2330', 'B1', 150, 30),
                      (:d1, '2454', 'B1', 200, 0)
                    """
                ),
                {"d1": pre_lny.isoformat(), "d2": as_of.isoformat()},
            )

        with Session(engine) as db:
            # Institutional nets: /1000 once; 2454 stale excluded under strict_recency=True.
            inst_legacy = bulk_institutional_nets(db, as_of, (1, 2), strict_recency=False)
            inst_strict = bulk_institutional_nets(db, as_of, (1, 2), strict_recency=True)
            self.assertIn("2454", inst_legacy)
            self.assertNotIn("2454", inst_strict)
            self.assertAlmostEqual(inst_strict["2330"][1], 8.0)  # (2000 + 6000)/1000
            self.assertAlmostEqual(inst_strict["2330"][2], 14.5)  # 8.0 + (1500+5000)/1000

            # Branch nets: board lots unchanged; stale 2454 excluded under strict_recency=True.
            br_legacy = bulk_branch_nets(db, as_of, (1, 2), strict_recency=False)
            br_strict = bulk_branch_nets(db, as_of, (1, 2), strict_recency=True)
            self.assertIn("2454", br_legacy)
            self.assertNotIn("2454", br_strict)
            self.assertEqual(br_strict["2330"][1], 120.0)
            self.assertEqual(br_strict["2330"][2], 200.0)

            # Trust metrics: 2330 active across LNY gap kept; stale 2317 & 2454 excluded.
            tr_legacy = bulk_trust_metrics(db, as_of, strict_recency=False)
            tr_strict = bulk_trust_metrics(db, as_of, strict_recency=True)
            self.assertIn("2317", tr_legacy)
            self.assertIn("2330", tr_strict)
            self.assertNotIn("2317", tr_strict)
            self.assertNotIn("2454", tr_strict)
            self.assertTrue(tr_strict["2330"]["two_day_buy"])

            # Foreign/Trust series: independent recency filtering — 2317 has fresh Foreign on as_of, stale Trust!
            fdf_s, tdf_s = bulk_foreign_trust_series(db, as_of, 15, strict_recency=True)
            self.assertIn("2317", set(fdf_s["stock_id"]))
            self.assertNotIn("2317", set(tdf_s["stock_id"]))
            self.assertIn("2330", set(tdf_s["stock_id"]))

            # KD cross: 2317 has NULL kd on as_of -> legacy fires stale golden, strict returns None.
            kd_legacy = bulk_kd_cross(db, as_of, strict_recency=False)
            kd_strict = bulk_kd_cross(db, as_of, strict_recency=True)
            self.assertEqual(kd_legacy["2317"], "golden")
            self.assertIsNone(kd_strict["2317"])
            self.assertEqual(kd_strict["2330"], "golden")

            # Price change pct: halted 2454 missing bar on as_of -> legacy returns +15%, strict returns None.
            chg_legacy = bulk_price_change_pct(db, as_of, 5, strict_recency=False)
            chg_strict = bulk_price_change_pct(db, as_of, 5, strict_recency=True)
            self.assertAlmostEqual(chg_legacy["2454"], 15.0)
            self.assertIsNone(chg_strict["2454"])
            self.assertAlmostEqual(chg_strict["2330"], 15.0)
        engine.dispose()

    def test_screening_bulk_custodian_strict_pit_friday_vs_monday(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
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
            # 3 Friday TDCC snapshots: 06-26, 07-03, 07-10.
            rows = [
                ("2026-06-26", "2330", "1", 1000, 10.0, 10000),
                ("2026-06-26", "2330", "15", 10, 50.0, 50000),
                ("2026-06-26", "2330", "17", 5000, 100.0, 100000),
                ("2026-07-03", "2330", "1", 900, 9.0, 9000),
                ("2026-07-03", "2330", "15", 12, 52.0, 52000),
                ("2026-07-03", "2330", "17", 4800, 100.0, 100000),
                ("2026-07-10", "2330", "1", 1500, 15.0, 15000),
                ("2026-07-10", "2330", "15", 8, 45.0, 45000),
                ("2026-07-10", "2330", "17", 6000, 100.0, 100000),
            ]
            for d, sid, lvl, ppl, pct, unit in rows:
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, :s, :l, :p, :pct, :u)"),
                    {"d": d, "s": sid, "l": lvl, "p": ppl, "pct": pct, "u": unit},
                )

        friday = date(2026, 7, 10)
        monday = date(2026, 7, 13)
        with Session(engine) as db:
            # On Friday 2026-07-10: legacy leaks 07-10 (+600 small_people, +1000 total delta vs 06-26);
            # strict_pit excludes Friday's post-close TDCC release and sees 07-03 vs 06-26!
            s_leg = bulk_custodian_structure(db, friday, strict_pit=False)["2330"]
            s_pit = bulk_custodian_structure(db, friday, strict_pit=True)["2330"]
            self.assertEqual(s_leg["as_of"], "2026-07-10")
            self.assertEqual(s_leg["small_people_change"], 600)
            self.assertEqual(s_pit["as_of"], "2026-07-03")
            self.assertEqual(s_pit["previous_date"], "2026-06-26")
            self.assertEqual(s_pit["small_people_change"], -100)

            c_leg = bulk_custodian_change(db, friday, strict_pit=False)["2330"]
            c_pit = bulk_custodian_change(db, friday, strict_pit=True)["2330"]
            self.assertEqual(c_leg["people"], 6000)
            self.assertEqual(c_leg["delta"], 1000.0)
            self.assertEqual(c_pit["people"], 4800)
            self.assertEqual(c_pit["delta"], -200.0)

            # On Monday 2026-07-13: Friday's 07-10 TDCC snapshot is now legally available under strict_pit=True.
            s_mon = bulk_custodian_structure(db, monday, strict_pit=True)["2330"]
            c_mon = bulk_custodian_change(db, monday, strict_pit=True)["2330"]
            self.assertEqual(s_mon["as_of"], "2026-07-10")
            self.assertEqual(s_mon["small_people_change"], 600)
            self.assertEqual(c_mon["people"], 6000)
        engine.dispose()

    def test_screening_engine_threads_strict_flags_without_breaking_defaults(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        friday = date(2026, 7, 10)
        days = _trading_days(date(2026, 6, 22), 15)
        days = [d for d in days if d <= friday][-12:]
        assert days[-1] == friday

        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, volume INTEGER, close REAL, kd_k REAL, kd_d REAL,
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
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            # Rising price (+20%), KD golden cross on D-1 (stale on Friday because Friday kd is NULL).
            for idx, d in enumerate(days):
                close_px = 100.0 + idx * 2.0
                if idx == len(days) - 3:
                    k, dv = 40.0, 50.0
                elif idx == len(days) - 2:
                    k, dv = 60.0, 50.0
                elif idx == len(days) - 1:
                    k, dv = None, None
                else:
                    k, dv = 45.0, 50.0
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:d, '2330', 2000, :c, :k, :dv)"),
                    {"d": d.isoformat(), "c": close_px, "k": k, "dv": dv},
                )
            # Institutional daily stops at D-1 (stale on Friday): selling for high_risk check.
            for d in days[:-1]:
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Foreign_Investor', 0, 50000)"),
                    {"d": d.isoformat()},
                )
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Investment_Trust', 0, 20000)"),
                    {"d": d.isoformat()},
                )
            # TDCC: 07-03 vs 06-26 decreasing (not risky); Friday 07-10 jumping sharply (risky only if leaked!).
            for d_str, lvl, ppl, pct in [
                ("2026-06-26", "1", 1000, 10.0),
                ("2026-06-26", "17", 5000, 100.0),
                ("2026-07-03", "1", 900, 9.0),
                ("2026-07-03", "17", 4800, 100.0),
                ("2026-07-10", "1", 1500, 15.0),
                ("2026-07-10", "17", 6000, 100.0),
            ]:
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, '2330', :l, :p, :pct, 1000)"),
                    {"d": d_str, "l": lvl, "p": ppl, "pct": pct},
                )

        with Session(engine) as db:
            # High risk: default leaks stale inst selling + Friday TDCC -> hits 4/4 (required == 3).
            hr_default = screening_high_risk(db, friday, use_branch_for_main=False)
            self.assertEqual(len(hr_default), 1)
            self.assertEqual(hr_default[0]["required"], 3)
            # With strict_recency=True, strict_pit=True -> rejects stale inst + Friday TDCC!
            hr_strict = screening_high_risk(
                db, friday, use_branch_for_main=False, strict_recency=True, strict_pit=True
            )
            self.assertEqual(hr_strict, [])

            # Seven factors: default fires stale KD golden + stale foreign/trust consecutive sell.
            sf_default = screening_seven_factors(db, friday, use_branch=False)
            sf_strict = screening_seven_factors(db, friday, use_branch=False, strict_recency=True)
            self.assertEqual(sf_default[0]["kd"], "golden")
            self.assertIsNone(sf_strict[0]["kd"])
            self.assertEqual(sf_strict[0]["f3_f_consec"], 0)

            # generate_signal: with stale positive flows & stale KD, strict_recency=True returns neutral.
            with engine.begin() as conn:
                conn.execute(text("UPDATE institutional_daily SET buy = 300000, sell = 0"))
            sig_default = generate_signal(db, "2330", friday, strict_recency=False)
            sig_strict = generate_signal(db, "2330", friday, strict_recency=True)
            self.assertEqual(sig_default["signal_type"], "normal_buy")
            self.assertEqual(sig_strict["signal_type"], "neutral")

            # rising_storm: default uses stale inst flows (300 lots / 2000 vol = 15% >= 10% + 2d buy) -> passes;
            # strict_recency=True excludes stale D-1 institutional rows!
            rs_default = screening_rising_storm(db, friday, use_branch_for_main=False)
            rs_strict = screening_rising_storm(
                db, friday, use_branch_for_main=False, strict_recency=True, strict_pit=True
            )
            self.assertEqual(len(rs_default), 1)
            self.assertEqual(rs_strict, [])
        engine.dispose()

    def test_backtest_strong_buy_legacy_vs_next_open_costs_limit_lock_and_discontinuity(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        days = _trading_days(date(2026, 7, 1), 12)
        sig_day = days[4]  # signal triggers on days[4]
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL,
                      volume INTEGER, kd_k REAL, kd_d REAL,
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

            stocks = [
                ("2330", "正常股"),
                ("2331", "漲停鎖死股"),
                ("2332", "開高未鎖死股"),
                ("2333", "除權斷層股"),
                ("2334", "零量無效股"),
            ]
            for sid, nm in stocks:
                conn.execute(text("INSERT INTO stock_basic VALUES (:s, :n, '半導體')"), {"s": sid, "n": nm})
                # Seed 5-factor bullish setup ONLY on sig_day (f1+f2 branch + f3 foreign + f4 trust + f7 KD golden).
                for idx, d in enumerate(days):
                    k_val, d_val = (40.0, 50.0) if idx == 3 else ((60.0, 50.0) if idx == 4 else (55.0, 55.0))
                    open_px, high_px, low_px, close_px, vol = 100.0, 102.0, 99.0, 100.0, 2000
                    if idx == 5:  # t+1 entry bar
                        if sid == "2330":
                            open_px, high_px, low_px, close_px = 102.0, 106.0, 101.0, 105.0
                        elif sid == "2331":
                            # Limit-up locked open: open == high == low == 110.0 (>= 100 * 1.095)
                            open_px = high_px = low_px = close_px = 110.0
                        elif sid == "2332":
                            # Gap up +10% but NOT locked (low < high) -> tradable!
                            open_px, high_px, low_px, close_px = 110.0, 110.0, 106.0, 108.0
                        elif sid == "2333":
                            open_px, high_px, low_px, close_px = 102.0, 105.0, 101.0, 103.0
                        elif sid == "2334":
                            vol = 0  # invalid entry bar
                    elif idx == 6:  # t+2
                        if sid == "2333":
                            # +45% raw close jump -> discontinuity quarantine!
                            open_px, high_px, low_px, close_px = 148.0, 150.0, 145.0, 150.0
                        else:
                            open_px, high_px, low_px, close_px = 105.0, 112.0, 104.0, 110.0
                    elif idx >= 7:
                        open_px, high_px, low_px, close_px = 110.0, 113.0, 109.0, 112.0
                    conn.execute(
                        text(
                            "INSERT INTO kline_technical VALUES (:d, :s, :o, :h, :l, :c, :v, :k, :dv)"
                        ),
                        {"d": d.isoformat(), "s": sid, "o": open_px, "h": high_px, "l": low_px, "c": close_px, "v": vol, "k": k_val, "dv": d_val},
                    )
                # 3 consecutive positive foreign+trust days ending on sig_day (days[2], days[3], days[4])
                for d in days[2:5]:
                    conn.execute(
                        text("INSERT INTO institutional_daily VALUES (:d, :s, 'Foreign_Investor', 50000, 0)"),
                        {"d": d.isoformat(), "s": sid},
                    )
                    conn.execute(
                        text("INSERT INTO institutional_daily VALUES (:d, :s, 'Investment_Trust', 50000, 0)"),
                        {"d": d.isoformat(), "s": sid},
                    )
                # Strong branch concentration ONLY on sig_day
                conn.execute(
                    text(
                        """
                        INSERT INTO daily_chip VALUES
                          (:d, :s, 'A', '主力', 100.0, 600, 0),
                          (:d, :s, 'B', '賣方', 100.0, 0, 100)
                        """
                    ),
                    {"d": sig_day.isoformat(), "s": sid},
                )

        with Session(engine) as db:
            # Invalid args raise ValueError.
            with self.assertRaises(ValueError):
                backtest_strong_buy(db, days[0], days[-1], execution_mode="bad_mode")
            with self.assertRaises(ValueError):
                backtest_strong_buy(db, days[0], days[-1], hold_days=0)

            # 1) Legacy close mode: exact 7 keys, enters at sig_day close 100, exits at days[4+2]=days[6] close.
            legacy = backtest_strong_buy(db, days[0], days[-1], hold_days=2, min_volume=1000)
            legacy_2330 = [x for x in legacy if x["stock_id"] == "2330" and x["buy_date"] == sig_day.isoformat()]
            self.assertEqual(len(legacy_2330), 1)
            self.assertEqual(
                set(legacy_2330[0].keys()),
                {"stock_id", "name", "buy_date", "sell_date", "buy_price", "sell_price", "return_pct"},
            )
            self.assertEqual(legacy_2330[0]["buy_price"], 100.0)
            self.assertEqual(legacy_2330[0]["sell_price"], 110.0)
            self.assertEqual(legacy_2330[0]["return_pct"], 10.0)

            # 2) Next-open + costs mode (hold_days=2): enters days[5] open, exits days[6] close.
            skipped: dict[str, int] = {}
            trades = backtest_strong_buy(
                db,
                days[0],
                days[-1],
                hold_days=2,
                min_volume=1000,
                execution_mode="next_open",
                apply_costs=True,
                skipped_out=skipped,
            )
            by_sid = {t["stock_id"]: t for t in trades}
            self.assertEqual(set(by_sid.keys()), {"2330", "2332"})
            self.assertEqual(skipped["limit_locked"], 1)  # 2331
            self.assertEqual(skipped["discontinuity_quarantine"], 1)  # 2333
            self.assertEqual(skipped["invalid_entry"], 1)  # 2334
            expected_2330 = round(_expected_tw_net_long(102.0, 110.0), 2)
            self.assertEqual(by_sid["2330"]["buy_date"], days[5].isoformat())
            self.assertEqual(by_sid["2330"]["sell_date"], days[6].isoformat())
            self.assertEqual(by_sid["2330"]["buy_price"], 102.0)
            self.assertEqual(by_sid["2330"]["sell_price"], 110.0)
            self.assertAlmostEqual(by_sid["2330"]["return_pct"], expected_2330, places=2)

            # 3) hold_days=1 (intraday t+1 open -> t+1 close) via detailed wrapper.
            detailed = backtest_strong_buy_detailed(db, days[0], days[-1], hold_days=1, min_volume=1000)
            t1_2330 = [t for t in detailed["trades"] if t["stock_id"] == "2330"]
            self.assertEqual(len(t1_2330), 1)
            self.assertEqual(t1_2330[0]["buy_date"], days[5].isoformat())
            self.assertEqual(t1_2330[0]["sell_date"], days[5].isoformat())
            self.assertAlmostEqual(t1_2330[0]["return_pct"], round(_expected_tw_net_long(102.0, 105.0), 2), places=2)

            # 4) Calendar-gap discontinuity (>14 cal days between consecutive bars) is quarantined.
            gap_days = [
                date(2026, 8, 3),
                date(2026, 8, 4),
                date(2026, 8, 5),
                date(2026, 8, 6),
                date(2026, 8, 7),
                date(2026, 8, 25),  # 18 calendar-day gap > 14
                date(2026, 8, 26),
            ]
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic VALUES ('2335', '停牌股', '半導體')"))
                for idx, d in enumerate(gap_days):
                    k_v, d_v = (40.0, 50.0) if idx == 3 else ((60.0, 50.0) if idx == 4 else (55.0, 55.0))
                    conn.execute(
                        text("INSERT INTO kline_technical VALUES (:d, '2335', 100, 102, 99, 100, 2000, :k, :dv)"),
                        {"d": d.isoformat(), "k": k_v, "dv": d_v},
                    )
                for d in gap_days[2:5]:
                    conn.execute(text("INSERT INTO institutional_daily VALUES (:d, '2335', 'Foreign_Investor', 50000, 0)"), {"d": d.isoformat()})
                    conn.execute(text("INSERT INTO institutional_daily VALUES (:d, '2335', 'Investment_Trust', 50000, 0)"), {"d": d.isoformat()})
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, '2335', 'A', '主力', 100, 600, 0), (:d, '2335', 'B', '賣方', 100, 0, 100)"),
                    {"d": gap_days[4].isoformat()},
                )
            gap_detail = backtest_strong_buy_detailed(db, gap_days[0], gap_days[-1], hold_days=2, min_volume=1000)
            self.assertEqual([t for t in gap_detail["trades"] if t["stock_id"] == "2335"], [])
            self.assertGreaterEqual(gap_detail["skipped"]["discontinuity_quarantine"], 1)
        engine.dispose()

    def test_backtest_strong_buy_exact_35pct_boundary_not_quarantined(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        days = _trading_days(date(2026, 4, 1), 8)
        sig_day = days[4]
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT, hot_tags TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL,
                      volume INTEGER, kd_k REAL, kd_d REAL,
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

            # (stock_id, base_close, next_open, next_high, next_low, next_close)
            # 3501: 100.0 -> 135.0 (exact +35.0%, float64 135/100-1 = 0.3500000000000001!) -> MUST NOT quarantine
            # 3502: 1.0 -> 1.35 (exact +35.0%) -> MUST NOT quarantine
            # 3503: 100.0 -> 65.0 (exact -35.0%) -> MUST NOT quarantine
            # 3504: 100.0 -> 135.1 (+35.1%) -> MUST quarantine
            # 3505: 100.0 -> 64.9 (-35.1%) -> MUST quarantine
            cases = [
                ("3501", 100.0, 101.0, 135.0, 101.0, 135.0),
                ("3502", 1.0, 1.01, 1.35, 1.01, 1.35),
                ("3503", 100.0, 99.0, 99.0, 65.0, 65.0),
                ("3504", 100.0, 101.0, 135.1, 101.0, 135.1),
                ("3505", 100.0, 99.0, 99.0, 64.9, 64.9),
            ]
            for sid, base_c, n_o, n_h, n_l, n_c in cases:
                conn.execute(text("INSERT INTO stock_basic VALUES (:s, :s, '半導體')"), {"s": sid})
                for idx, d in enumerate(days):
                    k_v, d_v = (40.0, 50.0) if idx == 3 else ((60.0, 50.0) if idx == 4 else (55.0, 55.0))
                    if idx == 5:
                        o, h, l, c = n_o, n_h, n_l, n_c
                    else:
                        o, h, l, c = base_c, base_c * 1.01, base_c * 0.99, base_c
                    conn.execute(
                        text("INSERT INTO kline_technical VALUES (:d, :s, :o, :h, :l, :c, 2500, :k, :dv)"),
                        {"d": d.isoformat(), "s": sid, "o": o, "h": h, "l": l, "c": c, "k": k_v, "dv": d_v},
                    )
                for d in days[2:5]:
                    conn.execute(text("INSERT INTO institutional_daily VALUES (:d, :s, 'Foreign_Investor', 50000, 0)"), {"d": d.isoformat(), "s": sid})
                    conn.execute(text("INSERT INTO institutional_daily VALUES (:d, :s, 'Investment_Trust', 50000, 0)"), {"d": d.isoformat(), "s": sid})
                conn.execute(
                    text("INSERT INTO daily_chip VALUES (:d, :s, 'A', '主力', 100, 600, 0), (:d, :s, 'B', '賣方', 100, 0, 100)"),
                    {"d": sig_day.isoformat(), "s": sid},
                )

        with Session(engine) as db:
            detail = backtest_strong_buy_detailed(
                db, days[0], days[-1], hold_days=1, min_volume=1000, execution_mode="next_open", apply_costs=True
            )
        traded_sids = {t["stock_id"] for t in detail["trades"]}
        self.assertEqual(traded_sids, {"3501", "3502", "3503"})
        self.assertEqual(detail["skipped"]["discontinuity_quarantine"], 2)
        engine.dispose()


class PatternAndBranchPitTests(unittest.TestCase):
    def _build_double_bottom_bars(self, start: date, n_before: int = 65, n_after: int = 15) -> tuple[list[dict], date]:
        """Build deterministic daily OHLCV bars triggering a rule pattern on as_of (a Wednesday)."""
        days = _trading_days(start, n_before + n_after)
        # Ensure days[n_before - 1] is a Wednesday so Thu/Fri sit in the SAME ISO week!
        while days[n_before - 1].weekday() != 2:
            days = _trading_days(days[1], n_before + n_after)
        as_of = days[n_before - 1]

        # Engineer a clean V/W double-bottom breakout ending on as_of:
        # 0..24: steady downtrend 120 -> 100
        # 25..34: first bottom around 88
        # 35..44: bounce to neckline 100
        # 45..54: second bottom around 89
        # 55..63: rally to 99
        # 64 (as_of): breakout close 104 with high volume!
        closes: list[float] = []
        for i in range(n_before):
            if i < 20:
                c = 120.0 - i * 0.9
            elif i < 30:
                c = 102.0 - (i - 19) * 1.4  # trough 88.0 at i=29
            elif i < 40:
                c = 88.0 + (i - 29) * 1.2  # neckline peak 100.0 at i=39
            elif i < 50:
                c = 100.0 - (i - 39) * 1.1  # second trough 89.0 at i=49
            elif i < n_before - 1:
                c = 89.0 + (i - 49) * (10.0 / max(1, (n_before - 1 - 49)))
            else:
                c = 104.0  # breakout on as_of!
            closes.append(round(c, 2))
        for j in range(n_after):
            closes.append(round(104.0 + (j + 1) * 4.5, 2))

        bars: list[dict] = []
        for idx, (d, c) in enumerate(zip(days, closes)):
            o = round(c * 0.992, 2)
            h = round(c * 1.015, 2)
            l = round(c * 0.985, 2)
            vol = 4500 if idx == n_before - 1 else 1500
            bars.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": vol})
        return bars, as_of

    def test_pattern_ranker_rebuild_and_pit_invariance_with_future_bars(self):
        bars, as_of = self._build_double_bottom_bars(date(2025, 1, 2), n_before=65, n_after=15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pattern_pit.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                for b in bars:
                    conn.execute(
                        text(
                            """
                            INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                            VALUES (:d, '2330', :o, :h, :l, :c, :v)
                            """
                        ),
                        {"d": b["date"].isoformat(), "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"], "v": b["volume"]},
                    )
                # Insert a zero-volume future placeholder row too.
                future_zero = (bars[-1]["date"] + timedelta(days=1)).isoformat()
                conn.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', 500, 500, 500, 500, 0)"
                    ),
                    {"d": future_zero},
                )
            engine.dispose()

            # 1) Read-only immutable DB WITHOUT pattern_rank_cache / pattern_rank_history tables!
            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                pit_with_future = compute_pattern_rankings_pit(ro_db, as_of, top_n=200, min_volume=0)
                pit_str_as_of = compute_pattern_rankings_pit(ro_db, as_of.isoformat(), top_n=200, min_volume=0)
                # Non-trading day (Sunday) returns empty sections cleanly.
                sunday = as_of + timedelta(days=(6 - as_of.weekday()))
                pit_sunday = compute_pattern_rankings_pit(ro_db, sunday, top_n=200, min_volume=0)
            self.assertEqual(sha_before, _sha256(db_path))
            self.assertEqual(pit_with_future, pit_str_as_of)
            self.assertGreater(len(pit_with_future["sections"]), 0, "Synthetic double-bottom should detect at least one pattern")
            self.assertEqual(pit_sunday["sections"], [])

            # 2) Future-mutation invariance (including Thu/Fri in SAME ISO week as Wednesday as_of!).
            engine_rw = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine_rw.begin() as conn:
                conn.execute(
                    text("UPDATE kline_technical SET open = 10, high = 12, low = 9, close = 11, volume = 999999 WHERE date > :d"),
                    {"d": as_of.isoformat()},
                )
            with Session(engine_rw) as db:
                pit_mutated_future = compute_pattern_rankings_pit(db, as_of, top_n=200, min_volume=0)
            self.assertEqual(pit_with_future["sections"], pit_mutated_future["sections"])
            self.assertEqual(pit_with_future["weighted_rankings"], pit_mutated_future["weighted_rankings"])
            self.assertEqual(pit_with_future["stock_summary"], pit_mutated_future["stock_summary"])

            # 3) rebuild_pattern_rank_cache on historical as_of MUST write items_written > 0 (fixing :249 bug!).
            with Session(engine_rw) as db:
                rebuilt = rebuild_pattern_rank_cache(db, as_of=as_of, top_n=200, min_volume=0.0)
            self.assertTrue(rebuilt["ok"])
            self.assertGreater(rebuilt["items_written"], 0)
            self.assertEqual(rebuilt["as_of"], as_of.isoformat())

            # 4) Delete all post-as_of bars -> get_pattern_rankings live cache MUST match compute_pattern_rankings_pit bit-for-bit!
            with engine_rw.begin() as conn:
                conn.execute(text("DELETE FROM kline_technical WHERE date > :d"), {"d": as_of.isoformat()})
            with Session(engine_rw) as db:
                live_res = get_pattern_rankings(db, force=True, top_n=200, min_volume=0.0)
                pit_clean = compute_pattern_rankings_pit(db, as_of, top_n=200, min_volume=0.0)
            self.assertEqual(live_res["sections"], pit_clean["sections"])
            self.assertEqual(live_res["weighted_rankings"], pit_clean["weighted_rankings"])
            self.assertEqual(pit_with_future["sections"], pit_clean["sections"])
            self.assertEqual(pit_with_future["weighted_rankings"], pit_clean["weighted_rankings"])
            engine_rw.dispose()

    def test_pattern_backtester_legacy_vs_costs_avoidance_limit_up_discontinuity_and_weighted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pattern_bt.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)

            # First verify persist=False handles missing pattern_rank_history cleanly on read-only DB.
            with _open_readonly_session(db_path) as ro_db:
                empty_res = run_pattern_rank_backtest(ro_db, hold_days=2, apply_costs=True, include_weighted=True, persist=False)
            self.assertIsNone(empty_res["run_id"])
            self.assertEqual(empty_res["summary"]["trade_count"], 0)

            days = _trading_days(date(2026, 7, 1), 6)
            as_of = days[1]  # signal day; days[0] = prev bar, days[2] = t+1, days[3] = t+2
            with engine.begin() as conn:
                # Create pattern_rank_history
                conn.execute(
                    text(
                        """
                        CREATE TABLE pattern_rank_history (
                          as_of TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                          pattern_id TEXT NOT NULL, rank_no INTEGER NOT NULL, stock_id TEXT NOT NULL,
                          name TEXT, confidence REAL, score REAL, last_anchor_date TEXT,
                          close_price REAL, volume REAL, entry_price REAL, target_price REAL,
                          stop_loss REAL, volume_ratio REAL, volume_confirmed INTEGER,
                          source TEXT, pattern_json TEXT, computed_at TEXT,
                          PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
                        )
                        """
                    )
                )
                # Stock A (2330): normal bullish (as_of close=100, t+1 open=100, t+2 close=110 -> +10% gross).
                # Stock B (2331): limit-up locked open (as_of close=100, t+1 o=h=l=c=110).
                # Stock C (2332): discontinuity jump (>35% raw return on t+2).
                # Stock D (2333): bearish pattern (as_of close=100, t+1 open=100, t+2 close=90 -> +10% avoidance).
                series = {
                    "2330": [
                        (days[0], 98, 100, 97, 99),
                        (days[1], 99, 101, 98, 100),
                        (days[2], 100, 106, 99, 105),
                        (days[3], 105, 112, 104, 110),
                    ],
                    "2331": [
                        (days[0], 98, 100, 97, 99),
                        (days[1], 99, 101, 98, 100),
                        (days[2], 110, 110, 110, 110),  # limit-up lock
                        (days[3], 112, 115, 111, 114),
                    ],
                    "2332": [
                        (days[0], 98, 100, 97, 99),
                        (days[1], 99, 101, 98, 100),
                        (days[2], 100, 103, 99, 102),
                        (days[3], 145, 150, 144, 148),  # +45% jump -> discontinuity
                    ],
                    "2333": [
                        (days[0], 102, 103, 100, 101),
                        (days[1], 101, 102, 99, 100),
                        (days[2], 100, 101, 94, 95),
                        (days[3], 95, 96, 89, 90),
                    ],
                }
                for sid, rows in series.items():
                    for d, o, h, l, c in rows:
                        conn.execute(
                            text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d,:s,:o,:h,:l,:c,2000)"),
                            {"d": d.isoformat(), "s": sid, "o": o, "h": h, "l": l, "c": c},
                        )

                hist_rows = [
                    ("D", "bullish", "double_bottom", 1, "2330", "正常多", 0.85, 0.90, 100.0),
                    ("D", "bullish", "cup_handle", 1, "2330", "正常多", 0.80, 0.85, 100.0),
                    ("D", "bullish", "double_bottom", 2, "2331", "漲停鎖", 0.80, 0.85, 100.0),
                    ("D", "bullish", "double_bottom", 3, "2332", "斷層股", 0.78, 0.82, 100.0),
                    ("D", "bearish", "double_top", 1, "2333", "空方股", 0.85, 0.90, 100.0),
                ]
                for tf, direc, pid, rk, sid, nm, conf, sc, cl in hist_rows:
                    pjson = json.dumps({"name_zh": pid, "success_rate": "65%"})
                    conn.execute(
                        text(
                            """
                            INSERT INTO pattern_rank_history(
                              as_of, timeframe, direction, pattern_id, rank_no, stock_id, name,
                              confidence, score, last_anchor_date, close_price, volume, pattern_json, computed_at
                            ) VALUES (:d, :tf, :dir, :pid, :rk, :sid, :nm, :conf, :sc, :d, :cl, 2000, :pj, '2026-07-02')
                            """
                        ),
                        {"d": as_of.isoformat(), "tf": tf, "dir": direc, "pid": pid, "rk": rk, "sid": sid, "nm": nm, "conf": conf, "sc": sc, "cl": cl, "pj": pjson},
                    )
            engine.dispose()

            # Read-only execution with persist=False & SHA-256 unchanged!
            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                res_legacy = run_pattern_rank_backtest(
                    ro_db, hold_days=2, apply_costs=False, include_weighted=False, avoidance_for_bearish=False, persist=False
                )
                res_pit = run_pattern_rank_backtest(
                    ro_db, hold_days=2, apply_costs=True, include_weighted=True, avoidance_for_bearish=True, persist=False
                )
                res_short_cost = run_pattern_rank_backtest(
                    ro_db, hold_days=2, apply_costs=True, include_weighted=False, avoidance_for_bearish=False, persist=False
                )
            self.assertEqual(sha_before, _sha256(db_path))

            # Legacy: all 5 rows trade (no limit-up skip, no discontinuity skip, 0% cost).
            self.assertEqual(res_legacy["summary"]["trade_count"], 5)
            leg_2330 = [t for t in res_legacy["top_trades"] if t["stock_id"] == "2330" and t["pattern_id"] == "double_bottom"][0]
            self.assertAlmostEqual(leg_2330["return_pct"], 10.0, places=4)

            # PIT + costs + avoidance + weighted:
            # 2331 skipped (limit_locked), 2332 skipped (discontinuity_quarantine) -> 3 per-pattern trades (2 for 2330 + 1 for 2333).
            self.assertEqual(res_pit["summary"]["trade_count"], 3)
            self.assertEqual(res_pit["skipped_breakdown"]["limit_locked"], 1)
            self.assertEqual(res_pit["skipped_breakdown"]["discontinuity_quarantine"], 1)
            pit_2330 = [t for t in res_pit["top_trades"] if t["stock_id"] == "2330"][0]
            pit_2333 = [t for t in res_pit["top_trades"] if t["stock_id"] == "2333"][0]
            self.assertAlmostEqual(pit_2330["return_pct"], _expected_tw_net_long(100.0, 110.0), places=3)
            self.assertAlmostEqual(pit_2333["return_pct"], 10.0, places=4)  # zero-cost avoidance
            self.assertEqual(pit_2333["evaluation_mode"], "avoidance")
            bear_group = [g for g in res_pit["groups"] if g["direction"] == "bearish"][0]
            self.assertEqual(bear_group["evaluation_mode"], "avoidance")

            # Short-cost mode (apply_costs=True, avoidance_for_bearish=False) deducts short costs.
            short_2333 = [t for t in res_short_cost["top_trades"] if t["stock_id"] == "2333"][0]
            self.assertLess(short_2333["return_pct"], 10.0)
            self.assertEqual(short_2333["evaluation_mode"], "short_net")

            # Weighted composite evaluated in weighted_groups without inflating per-pattern trade_count!
            w_keys = {(g["timeframe"], g["direction"]) for g in res_pit["weighted_groups"]}
            self.assertIn(("ALL", "bullish"), w_keys)
            self.assertIn(("ALL", "bearish"), w_keys)
            self.assertIn(("D", "bullish"), w_keys)
            self.assertEqual(res_pit["summary"]["trade_count"], 3)

    def test_branch_classifier_and_key_branch_analyzer_pit_no_nature_cache_leak(self):
        days = _trading_days(date(2026, 3, 2), 25)
        as_of = days[14]  # 15 trading days <= as_of, 10 trading days after as_of
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "branch_pit.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)

            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                for idx, d in enumerate(days[:15]):
                    px = 100.0 + idx * 0.5
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d,'2330',:p,:h,:l,:p,3000)"),
                        {"d": d.isoformat(), "p": px, "h": px + 1.0, "l": px - 1.0},
                    )
                    # Branch 9200 buys steadily across 15 days <= as_of -> pure SWING nature (avg_vol >= 50, nunique >= 5, no flip).
                    conn.execute(
                        text(
                            """
                            INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell)
                            VALUES (:d, '2330', '9200', '凱基測試', :p, 120, 10)
                            """
                        ),
                        {"d": d.isoformat(), "p": px},
                    )

            # Capture clean baseline BEFORE poisoning branch_point_nature or adding future daily_chip rows!
            with Session(engine) as db:
                clean_cls = classify_branch_from_history(db, "9200", as_of=as_of, use_nature_cache=False)
                clean_kb = key_branch_stocks(db, as_of=as_of, lookback=10, min_total_net=100, use_nature_cache=False)
                clean_an = analyze_stock_key_branches(db, "2330", as_of=as_of, use_nature_cache=False)
                clean_cov = history_coverage(db, "2330", lookback_days=180, as_of=as_of)

            self.assertEqual(clean_cls, NATURE_SWING)
            self.assertEqual(len(clean_kb), 1)
            self.assertEqual(clean_kb[0]["top_branch_nature"], NATURE_SWING)
            self.assertFalse(clean_kb[0]["next_day_risk"])
            self.assertEqual(clean_cov["days"], 15)
            self.assertEqual(clean_cov["last"], as_of.isoformat())

            # Now POISON branch_point_nature with 'next_day' AND add future daily_chip flipping rows + foreign rename '高盛'!
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO branch_point_nature(securities_trader_id, nature) VALUES ('9200', 'next_day')"))
                for idx, d in enumerate(days[15:]):
                    buy_v, sell_v = (300, 0) if idx % 2 == 0 else (0, 300)
                    conn.execute(
                        text(
                            """
                            INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell)
                            VALUES (:d, '2330', '9200', '高盛測試', 120.0, :b, :s)
                            """
                        ),
                        {"d": d.isoformat(), "b": buy_v, "s": sell_v},
                    )
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d,'2330',120,122,119,121,3000)"),
                        {"d": d.isoformat()},
                    )
            engine.dispose()

            # Verify default use_nature_cache=True still honors cache (backwards compatible).
            engine_chk = create_engine(f"sqlite+pysqlite:///{db_path}")
            with Session(engine_chk) as db:
                default_kb = key_branch_stocks(db, as_of=as_of, lookback=10, min_total_net=100, use_nature_cache=True)
                self.assertEqual(default_kb[0]["top_branch_nature"], NATURE_NEXT_DAY)
                self.assertTrue(default_kb[0]["next_day_risk"])
            engine_chk.dispose()

            # Verify use_nature_cache=False on a STRICTLY READ-ONLY DB is 100% invariant to cache poison & future rows!
            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                pit_cls_no_name = classify_branch_from_history(
                    ro_db, "9200", as_of=as_of, persist=True, use_nature_cache=False
                )
                pit_kb = key_branch_stocks(
                    ro_db, as_of=as_of, lookback=10, min_total_net=100, use_nature_cache=False
                )
                pit_an = analyze_stock_key_branches(
                    ro_db, "2330", as_of=as_of, nature_cache={"9200": "next_day"}, use_nature_cache=False
                )
                pit_cov = history_coverage(ro_db, "2330", lookback_days=180, as_of=as_of)
            self.assertEqual(sha_before, _sha256(db_path))

            self.assertEqual(pit_cls_no_name, NATURE_SWING)  # NOT 'next_day', NOT 'foreign' from future rename!
            self.assertEqual(pit_kb, clean_kb)
            self.assertEqual(pit_an["branches"][0]["nature_tag"], clean_an["branches"][0]["nature_tag"])
            self.assertEqual(pit_an["branches"][0]["key_score"], clean_an["branches"][0]["key_score"])
            self.assertEqual(pit_cov, clean_cov)

            # strict_recency=True rejects stale day when as_of has no daily_chip row.
            stale_day = as_of + timedelta(days=1)
            while stale_day.weekday() >= 5:
                stale_day += timedelta(days=1)
            # Remove future rows >= stale_day on a separate in-memory check via as_of = days[14] vs a non-chip day
            engine_rec = create_engine("sqlite+pysqlite:///:memory:")
            Base.metadata.create_all(engine_rec)
            with engine_rec.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                for d in days[:5]:
                    conn.execute(
                        text("INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES (:d, '2330', '9200', '凱基', 100, 200, 0)"),
                        {"d": d.isoformat()},
                    )
            with Session(engine_rec) as db:
                self.assertEqual(len(key_branch_stocks(db, days[6], lookback=5, min_total_net=100, use_nature_cache=False, strict_recency=False)), 1)
                self.assertEqual(key_branch_stocks(db, days[6], lookback=5, min_total_net=100, use_nature_cache=False, strict_recency=True), [])
            engine_rec.dispose()

    def test_swing_main_stocks_strict_recency_and_strict_pit_custodian(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        friday = date(2026, 4, 10)
        days = _trading_days(date(2026, 3, 2), 30)
        days = [d for d in days if d <= friday][-22:]
        assert days[-1] == friday

        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER,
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
                    CREATE TABLE custodian_shareholders (
                      date DATE, stock_id TEXT, holding_shares_level TEXT, people INTEGER,
                      PRIMARY KEY (date, stock_id, holding_shares_level)
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體'), ('2317', '鴻海', '其他電子')"))

            # 2330 trades up to friday; 2317 stops 8 trading sessions early (stale!).
            for sid, sub_days in [("2330", days), ("2317", days[:-8])]:
                for idx, d in enumerate(sub_days):
                    px = 100.0 + idx * 0.5
                    conn.execute(
                        text("INSERT INTO kline_technical VALUES (:d, :s, :p, :h, :l, :p, 1000)"),
                        {"d": d.isoformat(), "s": sid, "p": px, "h": px + 1.0, "l": px - 1.0},
                    )
                    # 200,000 shares/day = 200 lots/day -> >= 2000 lots over lookback
                    conn.execute(
                        text("INSERT INTO institutional_daily VALUES (:d, :s, 'Foreign_Investor', 250000, 0)"),
                        {"d": d.isoformat(), "s": sid},
                    )
            # Friday TDCC snapshots for 2330: 03-27=1000, 04-03=900 (-100), 04-10=1200 (+300).
            for d_str, ppl in [("2026-03-27", 1000), ("2026-04-03", 900), ("2026-04-10", 1200)]:
                conn.execute(
                    text("INSERT INTO custodian_shareholders VALUES (:d, '2330', '17', :p)"),
                    {"d": d_str, "p": ppl},
                )

        with Session(engine) as db:
            res_default = swing_main_stocks(db, friday, lookback=20, min_net=2000)
            res_strict_rec = swing_main_stocks(db, friday, lookback=20, min_net=2000, strict_recency=True)
            res_strict_both = swing_main_stocks(
                db, friday, lookback=20, min_net=2000, strict_recency=True, strict_pit=True
            )
        self.assertEqual({r["stock_id"] for r in res_default}, {"2330", "2317"})
        d2330 = [r for r in res_default if r["stock_id"] == "2330"][0]
        self.assertEqual(d2330["custodian_change"], 300)  # 04-10 - 04-03

        self.assertEqual([r["stock_id"] for r in res_strict_rec], ["2330"])
        self.assertEqual([r["stock_id"] for r in res_strict_both], ["2330"])
        self.assertEqual(res_strict_both[0]["custodian_change"], -100)  # 04-03 - 03-27 (excludes Friday TDCC!)
        engine.dispose()

    def test_swing_main_stocks_strict_recency_rejects_stale_institutional_with_fresh_kline(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        as_of = date(2026, 7, 10)
        days = [d for d in _trading_days(date(2026, 6, 1), 35) if d <= as_of][-25:]
        assert days[-1] == as_of

        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date DATE, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER,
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
                    CREATE TABLE custodian_shareholders (
                      date DATE, stock_id TEXT, holding_shares_level TEXT, people INTEGER,
                      PRIMARY KEY (date, stock_id, holding_shares_level)
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體'), ('2454', '聯發科', '半導體')"))

            # Both stocks have FRESH uptrending kline_technical ending on as_of.
            # 2330 also has fresh institutional_daily ending on as_of;
            # 2454 has institutional_daily ONLY on the first 10 days (stale by 15 trading sessions!).
            for sid in ("2330", "2454"):
                for idx, d in enumerate(days):
                    px = 100.0 + idx * 0.5
                    conn.execute(
                        text("INSERT INTO kline_technical VALUES (:d, :s, :p, :h, :l, :p, 1000)"),
                        {"d": d.isoformat(), "s": sid, "p": px, "h": px + 1.0, "l": px - 1.0},
                    )
            for d in days:
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2330', 'Foreign_Investor', 300000, 0)"),
                    {"d": d.isoformat()},
                )
            for d in days[:10]:
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:d, '2454', 'Foreign_Investor', 300000, 0)"),
                    {"d": d.isoformat()},
                )

        with Session(engine) as db:
            res_default = swing_main_stocks(db, as_of, lookback=20, min_net=2000, strict_recency=False)
            res_strict = swing_main_stocks(db, as_of, lookback=20, min_net=2000, strict_recency=True)
        self.assertEqual({r["stock_id"] for r in res_default}, {"2330", "2454"})
        self.assertEqual([r["stock_id"] for r in res_strict], ["2330"])
        engine.dispose()

    def test_key_branch_stocks_empty_stock_ids_null_trader_and_future_only_kline_analyzer(self):
        as_of = date(2026, 6, 15)
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
            # Insert valid daily_chip with NULL securities_trader on as_of!
            conn.execute(
                text(
                    """
                    INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell)
                    VALUES (:d, '2330', '9200', NULL, 120.0, 500, 0)
                    """
                ),
                {"d": as_of.isoformat()},
            )
            # Insert kline_technical ONLY on a FUTURE date (> as_of) so kline <= as_of is empty!
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-06-20', '2330', 130.0, 132.0, 129.0, 131.0, 3000)
                    """
                )
            )

        with Session(engine) as db:
            # Explicit empty stock_ids=[] or whitespace-only list MUST return [] (never full-market scan!).
            self.assertEqual(
                key_branch_stocks(db, as_of=as_of, lookback=10, min_total_net=100, stock_ids=[], use_nature_cache=False),
                [],
            )
            self.assertEqual(
                key_branch_stocks(db, as_of=as_of, lookback=10, min_total_net=100, stock_ids=["  ", ""], use_nature_cache=False),
                [],
            )
            # NULL securities_trader MUST NOT silently drop the stock in groupby!
            kb_null = key_branch_stocks(db, as_of=as_of, lookback=10, min_total_net=100, use_nature_cache=False)
            self.assertEqual(len(kb_null), 1)
            self.assertEqual(kb_null[0]["stock_id"], "2330")
            self.assertEqual(kb_null[0]["top_branch_name"], "")

            # analyze_stock_key_branches with only future kline_technical MUST return clean dict with current_close=None!
            an = analyze_stock_key_branches(db, "2330", as_of=as_of, use_nature_cache=False)
            self.assertEqual(an["stock_id"], "2330")
            self.assertEqual(an["as_of"], as_of.isoformat())
            self.assertIsNone(an["current_close"])
            self.assertEqual(an["branches_total"], 1)
        engine.dispose()

    def test_pattern_ranker_bars_by_stock_date_normalization(self):
        # Need >= 210 trading days so weekly aggregation also has >= 40 bars and exercises aggregate_kline_bars(daily_all, "W")!
        bars, as_of = self._build_double_bottom_bars(date(2024, 6, 3), n_before=220, n_after=5)
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)

        canonical_bars = [{**b, "date": b["date"].isoformat()} for b in bars]
        date_obj_bars = [{**b, "date": b["date"]} for b in bars]
        datetime_obj_bars = [
            {**b, "date": datetime(b["date"].year, b["date"].month, b["date"].day, 13, 30)}
            for b in bars
        ]
        timestamp_bars = [{**b, "date": pd.Timestamp(b["date"])} for b in bars]
        iso_ts_bars = [{**b, "date": f"{b['date'].isoformat()}T00:00:00"} for b in bars]

        universe = [("2330", "台積電")]
        with Session(engine) as db:
            ref = compute_pattern_rankings_pit(
                db, as_of, top_n=200, min_volume=0, bars_by_stock={"2330": canonical_bars}, universe=universe
            )
            self.assertGreater(len(ref["sections"]), 0)
            for label, variant in (
                ("date", date_obj_bars),
                ("datetime", datetime_obj_bars),
                ("Timestamp", timestamp_bars),
                ("iso_timestamp", iso_ts_bars),
            ):
                orig_first_type = type(variant[0]["date"])
                res = compute_pattern_rankings_pit(
                    db, as_of, top_n=200, min_volume=0, bars_by_stock={"2330": variant}, universe=universe
                )
                self.assertEqual(res["sections"], ref["sections"], f"Mismatch for {label}")
                self.assertEqual(res["weighted_rankings"], ref["weighted_rankings"], f"Weighted mismatch for {label}")
                # Caller's input dicts must not be mutated in place.
                self.assertIs(type(variant[0]["date"]), orig_first_type)
        engine.dispose()

    def test_pattern_backtester_exact_35pct_boundary_and_long_presignal_suspension_gap(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        as_of = date(2026, 4, 6)
        next_day = date(2026, 4, 7)

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE pattern_rank_history (
                      as_of TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                      pattern_id TEXT NOT NULL, rank_no INTEGER NOT NULL, stock_id TEXT NOT NULL,
                      name TEXT, confidence REAL, score REAL, last_anchor_date TEXT,
                      close_price REAL, volume REAL, entry_price REAL, target_price REAL,
                      stop_loss REAL, volume_ratio REAL, volume_confirmed INTEGER,
                      source TEXT, pattern_json TEXT, computed_at TEXT,
                      PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
                    )
                    """
                )
            )
            # 1) 4001: exact +35.0% in-window (100.0 -> 135.0) -> NOT quarantined
            # 2) 4002: exact +35.0% in-window (1.0 -> 1.35) AND exact +35.0% pre-signal (1.0 -> 1.35) -> NOT quarantined
            # 3) 4003: +35.1% in-window (100.0 -> 135.1) -> quarantined
            # 4) 4004: 36-day pre-signal suspension gap before min_as_of (2026-03-01 -> 2026-04-06) -> quarantined!
            # 5) 4005: 120-day pre-signal suspension gap before min_as_of (2025-12-07 -> 2026-04-06) -> quarantined!
            # 6) 4006: exact 14-day pre-signal gap (2026-03-23 -> 2026-04-06) -> NOT quarantined
            kline_rows = [
                ("2026-04-03", "4001", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-06", "4001", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-07", "4001", 101.0, 135.0, 101.0, 135.0),
                ("2026-04-03", "4002", 1.0, 1.02, 0.99, 1.0),
                ("2026-04-06", "4002", 1.01, 1.35, 1.01, 1.35),
                ("2026-04-07", "4002", 1.36, 1.8225, 1.36, 1.8225),
                ("2026-04-03", "4003", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-06", "4003", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-07", "4003", 101.0, 135.1, 101.0, 135.1),
                ("2026-03-01", "4004", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-06", "4004", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-07", "4004", 101.0, 103.0, 100.0, 102.0),
                ("2025-12-07", "4005", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-06", "4005", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-07", "4005", 101.0, 103.0, 100.0, 102.0),
                ("2026-03-23", "4006", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-06", "4006", 99.0, 101.0, 98.0, 100.0),
                ("2026-04-07", "4006", 101.0, 103.0, 100.0, 102.0),
            ]
            for d_s, sid, o, h, l, c in kline_rows:
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d,:s,:o,:h,:l,:c,2000)"),
                    {"d": d_s, "s": sid, "o": o, "h": h, "l": l, "c": c},
                )
            pjson = json.dumps({"name_zh": "double_bottom", "success_rate": "65%"})
            for rk, (sid, cl) in enumerate(
                [("4001", 100.0), ("4002", 1.35), ("4003", 100.0), ("4004", 100.0), ("4005", 100.0), ("4006", 100.0)],
                start=1,
            ):
                conn.execute(
                    text(
                        """
                        INSERT INTO pattern_rank_history(
                          as_of, timeframe, direction, pattern_id, rank_no, stock_id, name,
                          confidence, score, last_anchor_date, close_price, volume, pattern_json, computed_at
                        ) VALUES (:d, 'D', 'bullish', 'double_bottom', :rk, :sid, :sid, 0.85, 0.90, :d, :cl, 2000, :pj, '2026-04-06')
                        """
                    ),
                    {"d": as_of.isoformat(), "rk": rk, "sid": sid, "cl": cl, "pj": pjson},
                )

        with Session(engine) as db:
            res = run_pattern_rank_backtest(
                db, hold_days=1, apply_costs=True, include_weighted=False, avoidance_for_bearish=True, persist=False
            )
        traded_sids = {t["stock_id"] for t in res["top_trades"]}
        self.assertEqual(res["summary"]["trade_count"], 3)
        self.assertEqual(traded_sids, {"4001", "4002", "4006"})
        self.assertEqual(res["skipped_breakdown"]["discontinuity_quarantine"], 3)  # 4003, 4004, 4005
        self.assertEqual(next_day.isoformat(), res["top_trades"][0]["entry_date"])
        engine.dispose()


class ValuationEtfEntryPitTests(unittest.TestCase):
    def _create_valuation_fixture(self, db_path: Path | None = None):
        url = f"sqlite+pysqlite:///{db_path}" if db_path else "sqlite+pysqlite:///:memory:"
        engine = create_engine(url)
        Base.metadata.create_all(engine)
        run_migrations(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS stock_theme_cache (
                      stock_id TEXT PRIMARY KEY,
                      name TEXT,
                      industry TEXT,
                      precise_group TEXT,
                      hot_tags TEXT,
                      updated_at TEXT
                    )
                    """
                )
            )
        return engine

    def test_evaluate_valuation_pit_blocks_current_and_future_monthly_pe(self):
        as_of = date(2026, 7, 15)
        engine = self._create_valuation_fixture()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
            conn.execute(
                text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', '2330', 100, 102, 99, 100.0, 2000)")
            )
            for qd, y, q in [
                ("2025-06-30", 2025, 2),
                ("2025-09-30", 2025, 3),
                ("2025-12-31", 2025, 4),
                ("2026-03-31", 2026, 1),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            # 20 valid historical months strictly < '2026-07'
            for m_idx in range(20):
                yr = 2024 + (m_idx // 12)
                mo = (m_idx % 12) + 1
                ym = f"{yr:04d}-{mo:02d}"
                pe_val = 10.0 + m_idx * 0.5
                conn.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2330', :c, 8.0, :pe)"),
                    {"ym": ym, "c": pe_val * 8.0, "pe": pe_val},
                )

        with Session(engine) as db:
            clean = evaluate_valuation_pit(db, as_of)["2330"]

        # Poison current incomplete month '2026-07' and future month '2026-08'!
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES
                      ('2026-07', '2330', 1560.0, 8.0, 195.0),
                      ('2026-08', '2330', 1592.0, 8.0, 199.0)
                    """
                )
            )
        with Session(engine) as db:
            poisoned = evaluate_valuation_pit(db, as_of)["2330"]

        self.assertEqual(clean["status"], "ok_own_pe")
        self.assertEqual(clean["months_covered"], 20)
        self.assertEqual(poisoned["months_covered"], 20)
        for key in ("tier", "valuation_tier", "price_b1", "price_b2", "price_b3", "price_b4", "price_b5", "anchor_values", "fair_price"):
            self.assertEqual(clean[key], poisoned[key], f"Mismatch on {key}")
        engine.dispose()

    def test_evaluate_valuation_pit_enforces_monthly_revenue_10th_of_next_month_lag(self):
        engine = self._create_valuation_fixture()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
            for d_str in ("2026-01-09", "2026-01-10", "2026-05-09", "2026-05-10"):
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', 100, 102, 99, 100.0, 2000)"),
                    {"d": d_str},
                )
            # Strong EPS acceleration signals (so adding 3-month rev_avg_yoy >= 60 upgrades forecast_method to revenue_run_rate!)
            for qd, y, q, eps in [
                ("2024-12-31", 2024, 4, 1.0),
                ("2025-03-31", 2025, 1, 1.0),
                ("2025-06-30", 2025, 2, 1.0),
                ("2025-09-30", 2025, 3, 2.0),
                ("2025-12-31", 2025, 4, 3.0),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', :e, :y, :q, 'mops')"),
                    {"d": qd, "e": eps, "y": y, "q": q},
                )
            # Monthly revenues:
            # 2025-10 (yoy=10), 2025-11 (yoy=10), 2025-12 (yoy=180, filed 2026-01-10!)
            # 2026-02 (yoy=40), 2026-03 (yoy=40), 2026-04 (yoy=160, filed 2026-05-10!)
            for d_str, ry, rm, yoy in [
                ("2025-10-01", 2025, 10, 10.0),
                ("2025-11-01", 2025, 11, 10.0),
                ("2025-12-01", 2025, 12, 180.0),
                ("2026-02-01", 2026, 2, 40.0),
                ("2026-03-01", 2026, 3, 40.0),
                ("2026-04-01", 2026, 4, 160.0),
            ]:
                conn.execute(
                    text("INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES (:d, '2330', 1000, :yoy, :ry, :rm)"),
                    {"d": d_str, "yoy": yoy, "ry": ry, "rm": rm},
                )

        with Session(engine) as db:
            # Dec -> Jan rollover boundary:
            est_jan9 = estimate_eps(db, "2330", date(2026, 1, 9), pit_strict=True)
            est_jan10 = estimate_eps(db, "2330", date(2026, 1, 10), pit_strict=True)
            self.assertIsNone(est_jan9["revenue_avg_yoy"])  # only 2 filed months (Oct, Nov)
            self.assertAlmostEqual(est_jan10["revenue_avg_yoy"], (10.0 + 10.0 + 180.0) / 3.0, places=4)

            # April revenue boundary: May 9 excludes April (avg uses Dec/Feb/Mar or earlier), May 10 includes April (avg=80% -> upgrades!).
            val_may9 = evaluate_valuation_pit(db, date(2026, 5, 9))["2330"]
            val_may10 = evaluate_valuation_pit(db, date(2026, 5, 10))["2330"]
            est_may9 = estimate_eps(db, "2330", date(2026, 5, 9), pit_strict=True)
            est_may10 = estimate_eps(db, "2330", date(2026, 5, 10), pit_strict=True)
            self.assertAlmostEqual(est_may9["revenue_avg_yoy"], (180.0 + 40.0 + 40.0) / 3.0, places=4)
            self.assertAlmostEqual(est_may10["revenue_avg_yoy"], (40.0 + 40.0 + 160.0) / 3.0, places=4)
            # Confirm 2026-04 (yoy=160) NOT in May 9 but IS in May 10:
            self.assertNotAlmostEqual(val_may9["forecast_eps"], val_may10["forecast_eps"], places=4)
            self.assertGreater(val_may9["forecast_eps"], val_may10["forecast_eps"])  # (180+40+40)/3=86.67 > (160+40+40)/3=80.0
        engine.dispose()

    def test_evaluate_valuation_pit_enforces_quarterly_eps_filing_lag(self):
        engine = self._create_valuation_fixture()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
            for d_str in ("2026-03-30", "2026-03-31", "2026-05-14", "2026-05-15"):
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', 100, 102, 99, 100.0, 2000)"),
                    {"d": d_str},
                )
            for qd, y, q, eps in [
                ("2024-12-31", 2024, 4, 1.0),
                ("2025-03-31", 2025, 1, 2.0),
                ("2025-06-30", 2025, 2, 2.0),
                ("2025-09-30", 2025, 3, 2.0),
                ("2025-12-31", 2025, 4, 2.0),
                ("2026-03-31", 2026, 1, 50.0),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', :e, :y, :q, 'mops')"),
                    {"d": qd, "e": eps, "y": y, "q": q},
                )
        with Session(engine) as db:
            # 2025Q4 boundary (Mar 30 vs Mar 31):
            v_mar30 = evaluate_valuation_pit(db, date(2026, 3, 30))["2330"]
            v_mar31 = evaluate_valuation_pit(db, date(2026, 3, 31))["2330"]
            self.assertAlmostEqual(v_mar30["ttm_eps"], 7.0)
            self.assertAlmostEqual(v_mar31["ttm_eps"], 8.0)

            # 2026Q1 boundary (May 14 vs May 15):
            v_may14 = evaluate_valuation_pit(db, date(2026, 5, 14))["2330"]
            v_may15 = evaluate_valuation_pit(db, date(2026, 5, 15))["2330"]
            self.assertAlmostEqual(v_may14["ttm_eps"], 8.0)
            self.assertAlmostEqual(v_may15["ttm_eps"], 56.0)
        engine.dispose()

    def test_evaluate_valuation_pit_filters_capital_snapshot_and_consensus_by_as_of(self):
        engine = self._create_valuation_fixture()
        as_of = date(2026, 7, 15)
        with engine.begin() as conn:
            # Target 3363 (negative EPS -> ok_peer_ps) + 8 peers in same precise_group.
            # Target 2330 (positive EPS + consensus with 2 before as_of and 1 after as_of).
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
            conn.execute(text("INSERT INTO stock_theme_cache(stock_id, precise_group) VALUES ('2330', '晶圓代工')"))
            conn.execute(
                text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', '2330', 1000, 1010, 990, 1000, 2000), ('2026-08-02', '2330', 1000, 1010, 990, 1000, 2000)")
            )
            for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 10.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )
            # 3 approved consensus estimates for target_year=2027, one published in future (2026-08-01).
            for eid, inst, pub, eps_est in [
                ("e1", "InstA", "2026-06-01", 80.0),
                ("e2", "InstB", "2026-06-15", 85.0),
                ("e3", "InstC", "2026-08-01", 90.0),
            ]:
                conn.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(
                          estimate_id, stock_id, target_year, eps, institution,
                          source_url, published_at, discovered_at, review_status, updated_at
                        ) VALUES (
                          :eid, '2330', 2027, :eps, :inst,
                          'https://example.com/report', :pub, :pub, 'approved', :pub
                        )
                        """
                    ),
                    {"eid": eid, "eps": eps_est, "inst": inst, "pub": pub},
                )

            # Peer P/S group ('光通訊') with 9 stocks (3363 + 8 peers), all with 12 filed monthly revenue rows.
            ps_sids = ["3363"] + [f"337{i}" for i in range(8)]
            for idx, sid in enumerate(ps_sids):
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :s, '通信網路業')"), {"s": sid})
                conn.execute(text("INSERT INTO stock_theme_cache(stock_id, precise_group) VALUES (:s, '光通訊')"), {"s": sid})
                close_px = 50.0 + idx * 10.0
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', :s, :c, :c, :c, :c, 2000)"),
                    {"s": sid, "c": close_px},
                )
                # 12 filed monthly revenue rows (2025-07 .. 2026-06; 2026-06 filed 2026-07-10 <= 2026-07-15)
                for m_off in range(12):
                    yr = 2025 + ((6 + m_off) // 12)
                    mo = ((6 + m_off) % 12) + 1
                    conn.execute(
                        text("INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES (:d, :s, 100000.0, 5.0, :ry, :rm)"),
                        {"d": f"{yr:04d}-{mo:02d}-01", "s": sid, "ry": yr, "rm": mo},
                    )
                # Capital snapshot: 100M shares on 2026-06-01; for 3363 add FUTURE 200M shares on 2026-08-01!
                conn.execute(
                    text(
                        """
                        INSERT INTO stock_capital_snapshot(
                          stock_id, date, issued_common_shares, source_name, source_url, updated_at
                        ) VALUES (:s, '2026-06-01', 100000000.0, 'mops', 'https://mops.twse.com.tw', '2026-06-01')
                        """
                    ),
                    {"s": sid},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot(
                      stock_id, date, issued_common_shares, source_name, source_url, updated_at
                    ) VALUES ('3363', '2026-08-01', 200000000.0, 'mops', 'https://mops.twse.com.tw', '2026-08-01')
                    """
                )
            )

        with Session(engine) as db:
            # On 2026-07-15: consensus has only 2 sources (not recommended -> TTM=40.0); 3363 uses 100M shares (NOT 200M!).
            pit_jul = evaluate_valuation_pit(db, as_of)
            self.assertEqual(pit_jul["2330"]["forecast_method"], "ttm")
            self.assertAlmostEqual(pit_jul["2330"]["forecast_eps"], 40.0)
            self.assertEqual(pit_jul["3363"]["status"], "ok_peer_ps")
            # Peer pool invariance: filtering stock_ids=['3363'] gives identical ok_peer_ps result!
            pit_filtered = evaluate_valuation_pit(db, as_of, stock_ids=["3363"])
            self.assertEqual(pit_filtered["3363"]["price_anchors"], pit_jul["3363"]["price_anchors"])
            self.assertEqual(pit_filtered["3363"]["status"], "ok_peer_ps")

            # Verify deleting the future 2026-08-01 capital snapshot changes nothing on 2026-07-15!
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM stock_capital_snapshot WHERE date > '2026-07-15'"))
            pit_jul_clean = evaluate_valuation_pit(db, as_of)
            self.assertEqual(pit_jul["3363"]["price_anchors"], pit_jul_clean["3363"]["price_anchors"])

            # On 2026-08-02: all 3 consensus rows are eligible -> switches to analyst_consensus (median=85.0)!
            pit_aug = evaluate_valuation_pit(db, date(2026, 8, 2))
            self.assertEqual(pit_aug["2330"]["forecast_method"], "analyst_consensus")
            self.assertAlmostEqual(pit_aug["2330"]["forecast_eps"], 85.0)
        engine.dispose()

    def test_evaluate_valuation_pit_readonly_immutable_and_empty_monthly_pe_fallback(self):
        as_of = date(2026, 7, 15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "val_ro.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                # Seed 25 months of daily K-lines (2024-06..2026-07) and quarterly EPS, leaving monthly_pe EMPTY!
                for qd, y, q in [
                    ("2023-06-30", 2023, 2),
                    ("2023-09-30", 2023, 3),
                    ("2023-12-31", 2023, 4),
                    ("2024-03-31", 2024, 1),
                    ("2024-06-30", 2024, 2),
                    ("2024-09-30", 2024, 3),
                    ("2024-12-31", 2024, 4),
                    ("2025-03-31", 2025, 1),
                    ("2025-06-30", 2025, 2),
                    ("2025-09-30", 2025, 3),
                    ("2025-12-31", 2025, 4),
                    ("2026-03-31", 2026, 1),
                ]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.5, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                for m_idx in range(26):
                    yr = 2024 + ((5 + m_idx) // 12)
                    mo = ((5 + m_idx) % 12) + 1
                    close_px = 100.0 + m_idx * 4.0
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :c, :c, :c, :c, 2000)"),
                        {"d": f"{yr:04d}-{mo:02d}-15", "c": close_px},
                    )
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                res = evaluate_valuation_pit(ro_db, as_of)
                snap_count = ro_db.execute(text("SELECT COUNT(*) FROM valuation_snapshot")).fetchone()[0]
            self.assertEqual(sha_before, _sha256(db_path))
            self.assertEqual(snap_count, 0)

            v = res["2330"]
            self.assertEqual(v["status"], "ok_own_pe")
            self.assertGreaterEqual(v["months_covered"], 20)
            self.assertEqual(v["valuation_tier"], v["tier"])
            self.assertIsNotNone(v["tier_rank"])
            self.assertAlmostEqual(v["forward_eps"], 10.0)
            self.assertAlmostEqual(v["current_price"], 200.0)
            self.assertAlmostEqual(v["forward_pe"], 20.0)
            self.assertEqual(len(v["anchor_prices"]), 6)
            self.assertAlmostEqual(v["fair_price"], round((v["price_b2"] + v["price_b3"]) / 2.0, 2))

        # Minimal schema without volume column on kline_technical and without stock_theme_cache (injected group_map).
        min_engine = create_engine("sqlite+pysqlite:///:memory:")
        with min_engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, PRIMARY KEY (date, stock_id))"))
            conn.execute(text("CREATE TABLE quarterly_eps (date TEXT, stock_id TEXT, eps_basic REAL, PRIMARY KEY (date, stock_id))"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
            for m_idx in range(26):
                yr = 2024 + ((5 + m_idx) // 12)
                mo = ((5 + m_idx) % 12) + 1
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:d, '2330', :c)"),
                    {"d": f"{yr:04d}-{mo:02d}-15", "c": 100.0 + m_idx * 4.0},
                )
            for qd in ("2023-06-30", "2023-09-30", "2023-12-31", "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31"):
                conn.execute(text("INSERT INTO quarterly_eps VALUES (:d, '2330', 2.5)"), {"d": qd})
        with Session(min_engine) as db:
            min_res = evaluate_valuation_pit(db, as_of, group_map={"2330": "晶圓代工"})["2330"]
        self.assertEqual(min_res["status"], "ok_own_pe")
        self.assertEqual(min_res["theme_source"], "injected_group_map")
        min_engine.dispose()

    def test_etf_rankings_and_recommendations_pit_invariance(self):
        engine = self._create_valuation_fixture()
        as_of = date(2026, 7, 15)
        days = _trading_days(date(2026, 6, 1), 35)
        hist_days = [d for d in days if d <= as_of][-22:]
        assert hist_days[-1] == as_of

        with engine.begin() as conn:
            conn.execute(text("INSERT INTO etf_basic(etf_id, name, issuer, is_active) VALUES ('00980A', '主動科技ETF', '野村', 1)"))
            conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體'), ('2317', '鴻海', '其他電子')"))
            for idx, d in enumerate(hist_days):
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :c, :c, :c, :c, 3000), (:d, '2317', :c2, :c2, :c2, :c2, 3000)"),
                    {"d": d.isoformat(), "c": 100.0 + idx * 1.0, "c2": 50.0 + idx * 0.5},
                )
            # ETF holdings on 2026-07-14 and 2026-07-15
            conn.execute(
                text(
                    """
                    INSERT INTO etf_holdings(etf_id, date, stock_id, stock_name, weight_pct, shares) VALUES
                      ('00980A', '2026-07-14', '2330', '台積電', 40.0, 100000),
                      ('00980A', '2026-07-14', '2317', '鴻海', 30.0, 200000),
                      ('00980A', '2026-07-15', '2330', '台積電', 45.0, 150000),
                      ('00980A', '2026-07-15', '2317', '鴻海', 25.0, 150000)
                    """
                )
            )

        decisions = {
            "2330": {"market_view": {"stance": "bullish", "score": 40.0, "quality_status": "usable"}},
            "2317": {"market_view": {"stance": "bullish", "score": 25.0, "quality_status": "usable"}},
        }
        with Session(engine) as db:
            clean_rec = etf_recommendations(db, strategy_decisions=decisions, as_of=as_of)
            clean_flow = stock_flow_ranking(db, days=1, only_active=True, as_of=as_of)
            clean_top = etf_top_holdings_ranking(db, only_active=True, as_of=as_of)
            clean_rev = stock_etf_reverse_lookup(db, "2330", as_of=as_of)
            clean_exp = stock_etf_exposure(db, "2330", as_of=as_of)
            self.assertEqual(clean_rec["items"][0]["freshness"], "current")
            self.assertEqual(latest_holding_date(db, as_of=as_of), "2026-07-15")

        # Insert drastically altered FUTURE rows on 2026-07-16..2026-07-20!
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO etf_basic(etf_id, name, issuer, is_active) VALUES ('00999A', '未來ETF', '未來', 1)"))
            for d_str in ("2026-07-16", "2026-07-17", "2026-07-20"):
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', 999, 999, 999, 999, 3000), (:d, '2317', 5, 5, 5, 5, 3000)"),
                    {"d": d_str},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO etf_holdings(etf_id, date, stock_id, stock_name, weight_pct, shares) VALUES
                      ('00980A', '2026-07-20', '2317', '鴻海', 90.0, 999999),
                      ('00999A', '2026-07-20', '2330', '台積電', 80.0, 500000)
                    """
                )
            )

        with Session(engine) as db:
            pit_rec = etf_recommendations(db, strategy_decisions=decisions, as_of=as_of)
            pit_flow = stock_flow_ranking(db, days=1, only_active=True, as_of=as_of)
            pit_top = etf_top_holdings_ranking(db, only_active=True, as_of=as_of)
            pit_rev = stock_etf_reverse_lookup(db, "2330", as_of=as_of)
            pit_exp = stock_etf_exposure(db, "2330", as_of=as_of)
            # Default as_of=None still reads latest 2026-07-20 (backwards compatible).
            live_rec = etf_recommendations(db, strategy_decisions=decisions)
            live_top = etf_top_holdings_ranking(db, only_active=True)

        self.assertEqual(pit_rec, clean_rec)
        self.assertEqual(pit_flow, clean_flow)
        self.assertEqual(pit_top, clean_top)
        self.assertEqual(pit_rev, clean_rev)
        self.assertEqual(pit_exp, clean_exp)
        self.assertEqual(pit_rec["items"][0]["freshness"], "current")
        self.assertEqual(live_rec["as_of"], "2026-07-20")
        self.assertEqual(live_top["as_of"], "2026-07-20")
        engine.dispose()

    def test_build_entry_signals_uses_injected_valuation_map_disables_nature_cache_and_readonly_invariance(self):
        days = _trading_days(date(2026, 6, 1), 35)
        as_of = days[24]
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "entry_pit.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                for idx, d in enumerate(days[:25]):
                    px = 100.0 + idx * 0.2
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) VALUES (:d, '2330', :p, :h, :l, :p, 2000, :p, 0.3)"),
                        {"d": d.isoformat(), "p": px, "h": px + 1.0, "l": px - 1.0},
                    )
                    conn.execute(
                        text("INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (:d, '2330', 'Foreign_Investor', 50000, 0)"),
                        {"d": d.isoformat()},
                    )
                    conn.execute(
                        text("INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES (:d, '2330', '9200', '凱基測試', :p, 120, 10)"),
                        {"d": d.isoformat(), "p": px},
                    )
                conn.execute(text("INSERT INTO etf_basic(etf_id, name, issuer, is_active) VALUES ('00980A', '主動ETF', '野村', 1)"))
                conn.execute(text("INSERT INTO etf_holdings(etf_id, date, stock_id, stock_name, weight_pct, shares) VALUES ('00980A', :d, '2330', '台積電', 10.0, 50000)"), {"d": as_of.isoformat()})
                # Poison valuation_snapshot with future tier '瘋狂' (-12 pts) and branch_point_nature with 'next_day' (-8 pts)!
                conn.execute(
                    text("INSERT INTO valuation_snapshot(stock_id, as_of, tier, status, forecast_eps) VALUES ('2330', '2026-12-30', '瘋狂', 'ok_own_pe', 5.0)")
                )
                conn.execute(text("INSERT INTO branch_point_nature(securities_trader_id, nature) VALUES ('9200', 'next_day')"))

            pit_val_injected = {
                "2330": {
                    "valuation_tier": "特價",
                    "status": "ok_own_pe",
                    "forward_eps": 25.0,
                    "cycle_tier": "便宜",
                    "forecast_high_eps": 28.0,
                    "forecast_confidence": "medium",
                }
            }
            with Session(engine) as db:
                clean_res = build_entry_signals(
                    db,
                    stock_ids=["2330"],
                    as_of=as_of,
                    valuation_map=pit_val_injected,
                    use_nature_cache=False,
                    group_map={"2330": "晶圓代工"},
                )
                empty_val_res = build_entry_signals(
                    db,
                    stock_ids=["2330"],
                    as_of=as_of,
                    valuation_map={},
                    use_nature_cache=False,
                )
                legacy_res = build_entry_signals(db, stock_ids=["2330"], as_of=as_of)

            item_clean = clean_res["items"][0]
            self.assertEqual(item_clean["valuation_tier"], "特價")
            self.assertEqual(item_clean["score_breakdown"]["valuation"], 20.0)
            self.assertEqual(item_clean["forecast_eps"], 25.0)
            self.assertIsNotNone(item_clean["key_branch"])
            self.assertFalse(item_clean["key_branch"]["next_day_risk"])
            self.assertEqual(item_clean["key_branch"]["top_branch_nature"], NATURE_ACCUMULATE)

            # Empty valuation_map={} MUST NOT fall back to poisoned valuation_snapshot!
            item_empty = empty_val_res["items"][0]
            self.assertEqual(item_empty["valuation_tier"], "未知")
            self.assertEqual(item_empty["score_breakdown"]["valuation"], 0.0)

            # Default legacy call reads valuation_snapshot ('瘋狂', -12) and branch_point_nature ('next_day').
            item_leg = legacy_res["items"][0]
            self.assertEqual(item_leg["valuation_tier"], "瘋狂")
            self.assertEqual(item_leg["score_breakdown"]["valuation"], -12.0)
            self.assertTrue(item_leg["key_branch"]["next_day_risk"])

            # Now append future rows across ALL tables and verify total look-ahead invariance on read-only immutable DB!
            with engine.begin() as conn:
                for idx, d in enumerate(days[25:]):
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume, ma20, ma20_slope_pct) VALUES (:d, '2330', 50, 52, 49, 50, 9999, 80, -2.0)"),
                        {"d": d.isoformat()},
                    )
                    conn.execute(
                        text("INSERT INTO institutional_daily(date, stock_id, name, buy, sell) VALUES (:d, '2330', 'Foreign_Investor', 0, 999999)"),
                        {"d": d.isoformat()},
                    )
                    b, s = (500, 0) if idx % 2 == 0 else (0, 500)
                    conn.execute(
                        text("INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) VALUES (:d, '2330', '9200', '高盛', 50, :b, :s)"),
                        {"d": d.isoformat(), "b": b, "s": s},
                    )
                conn.execute(text("INSERT INTO etf_basic(etf_id, name, issuer, is_active) VALUES ('00999A', '未來ETF', '未來', 1)"))
                conn.execute(text("INSERT INTO etf_holdings(etf_id, date, stock_id, stock_name, weight_pct, shares) VALUES ('00999A', :d, '2330', '台積電', 50, 999999)"), {"d": days[26].isoformat()})
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                ro_res = build_entry_signals(
                    ro_db,
                    stock_ids=["2330"],
                    as_of=as_of.isoformat(),
                    valuation_map=pit_val_injected,
                    use_nature_cache=False,
                    group_map={"2330": "晶圓代工"},
                )
            self.assertEqual(sha_before, _sha256(db_path))
            self.assertEqual(ro_res, clean_res)

    def test_estimate_eps_minimal_schema_without_forward_eps_estimate_table(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "minimal_eps.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
                conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, PRIMARY KEY (date, stock_id))"))
                conn.execute(text("CREATE TABLE quarterly_eps (date TEXT, stock_id TEXT, eps_basic REAL, PRIMARY KEY (date, stock_id))"))
                conn.execute(text("CREATE TABLE monthly_revenue (date TEXT, stock_id TEXT, revenue REAL, yoy_pct REAL, PRIMARY KEY (date, stock_id))"))
                conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體')"))
                conn.execute(text("INSERT INTO kline_technical VALUES ('2026-01-09', '2330', 100.0), ('2026-01-10', '2330', 100.0)"))
                for qd, eps in [
                    ("2024-12-31", 1.0),
                    ("2025-03-31", 1.5),
                    ("2025-06-30", 2.0),
                    ("2025-09-30", 2.5),
                ]:
                    conn.execute(text("INSERT INTO quarterly_eps VALUES (:d, '2330', :e)"), {"d": qd, "e": eps})
                for rd, yoy in [
                    ("2025-10-01", 10.0),
                    ("2025-11-01", 20.0),
                    ("2025-12-01", 90.0),  # filed 2026-01-10
                ]:
                    conn.execute(text("INSERT INTO monthly_revenue VALUES (:d, '2330', 1000.0, :y)"), {"d": rd, "y": yoy})
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                est_jan9 = estimate_eps(ro_db, "2330", date(2026, 1, 9), pit_strict=True)
                est_jan10 = estimate_eps(ro_db, "2330", date(2026, 1, 10), pit_strict=True)
            self.assertEqual(sha_before, _sha256(db_path))

            self.assertIsNone(est_jan9["consensus"])
            self.assertIsNone(est_jan9["revenue_avg_yoy"])
            self.assertAlmostEqual(est_jan9["ttm"], 7.0)
            self.assertIsNone(est_jan10["consensus"])
            self.assertAlmostEqual(est_jan10["revenue_avg_yoy"], (10.0 + 20.0 + 90.0) / 3.0, places=4)

    def test_evaluate_valuation_pit_deterministic_updated_at_and_partial_monthly_pe_fallback(self):
        as_of = date(2026, 7, 15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "val_partial_pe.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry) VALUES
                          ('2330', '台積電', '半導體'),
                          ('2317', '鴻海', '其他電子'),
                          ('9999', '單月股', '半導體')
                        """
                    )
                )
                # Unrelated stock 9999 has 1 historical row in monthly_pe (< as_of_ym), making monthly_pe non-empty!
                conn.execute(
                    text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES ('2026-06', '9999', 100.0, 5.0, 20.0)")
                )
                # 2317 already has 22 valid historical rows in monthly_pe (>= MIN_PE_MONTHS) -> MUST remain untouched!
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', '2317', 120, 122, 119, 120.0, 2000)")
                )
                for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2317', 2.0, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                for m_idx in range(22):
                    yr = 2024 + ((8 + m_idx) // 12)
                    mo = ((8 + m_idx) % 12) + 1
                    pe_val = 10.0 + m_idx * 0.4
                    conn.execute(
                        text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2317', :c, 8.0, :pe)"),
                        {"ym": f"{yr:04d}-{mo:02d}", "c": pe_val * 8.0, "pe": pe_val},
                    )

                # 2330 has 0 historical rows < as_of_ym in monthly_pe (only poisoned current/future rows!)
                # PLUS 25 historical months of kline_technical & quarterly_eps -> MUST trigger per-stock in-memory fallback!
                conn.execute(
                    text(
                        """
                        INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES
                          ('2026-07', '2330', 1950.0, 10.0, 195.0),
                          ('2026-08', '2330', 1990.0, 10.0, 199.0)
                        """
                    )
                )
                for qd, y, q in [
                    ("2023-06-30", 2023, 2),
                    ("2023-09-30", 2023, 3),
                    ("2023-12-31", 2023, 4),
                    ("2024-03-31", 2024, 1),
                    ("2024-06-30", 2024, 2),
                    ("2024-09-30", 2024, 3),
                    ("2024-12-31", 2024, 4),
                    ("2025-03-31", 2025, 1),
                    ("2025-06-30", 2025, 2),
                    ("2025-09-30", 2025, 3),
                    ("2025-12-31", 2025, 4),
                    ("2026-03-31", 2026, 1),
                ]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.5, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                for m_idx in range(26):
                    yr = 2024 + ((5 + m_idx) // 12)
                    mo = ((5 + m_idx) % 12) + 1
                    close_px = 100.0 + m_idx * 4.0
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :c, :c, :c, :c, 2000)"),
                        {"d": f"{yr:04d}-{mo:02d}-15", "c": close_px},
                    )
            engine.dispose()

            class _WallClockT1(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 27, 10, 0, 0)

            class _WallClockT2(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 27, 10, 0, 5)

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                with patch("backend.services.valuation_engine.datetime", _WallClockT1):
                    subset_res = evaluate_valuation_pit(ro_db, as_of, stock_ids=["2330"])
                with patch("backend.services.valuation_engine.datetime", _WallClockT2):
                    full_res = evaluate_valuation_pit(ro_db, as_of)
            self.assertEqual(sha_before, _sha256(db_path))

            # Deterministic updated_at == as_of.isoformat() -> exact dict equality independent of wall clock!
            self.assertEqual(subset_res["2330"]["updated_at"], as_of.isoformat())
            self.assertEqual(full_res["2330"]["updated_at"], as_of.isoformat())
            self.assertEqual(subset_res["2330"], full_res["2330"])

            # Per-stock fallback populated 2330 cleanly while preserving 2317's 22 monthly_pe rows untouched!
            self.assertEqual(full_res["2330"]["status"], "ok_own_pe")
            self.assertGreaterEqual(full_res["2330"]["months_covered"], 24)
            self.assertEqual(full_res["2317"]["status"], "ok_own_pe")
            self.assertEqual(full_res["2317"]["months_covered"], 22)

    def test_evaluate_valuation_pit_four_quarter_contiguity_gap_and_pe_implied_readonly(self):
        as_of = date(2026, 3, 30)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_4q.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO stock_basic(stock_id, name, industry) VALUES
                          ('2330', '三季缺口股', '半導體業'),
                          ('2317', '跳季缺口股', '其他電子業'),
                          ('8358', '推估污染股', '電子零組件業')
                        """
                    )
                )
                for sid in ("2330", "2317", "8358"):
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-03-30', :s, 100, 101, 99, 100.0, 2000)"),
                        {"s": sid},
                    )
                # 2330: only 3 filed quarters on 2026-03-30 (2025Q1..Q3); 2025Q4 files on 2026-03-31!
                for qd, y, q in [("2025-03-31", 2025, 1), ("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.0, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                # 2317: 4 filed rows, but missing 2025Q1 (gap between 2024Q4 and 2025Q2)
                for qd, y, q in [("2024-09-30", 2024, 3), ("2024-12-31", 2024, 4), ("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2317', 2.0, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                # 8358: 4 contiguous quarters, all tainted as pe_implied -> MUST be ignored!
                for qd, y, q in [("2024-12-31", 2024, 4), ("2025-03-31", 2025, 1), ("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '8358', 5.0, :y, :q, 'pe_implied')"),
                        {"d": qd, "y": y, "q": q},
                    )
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                clean = evaluate_valuation_pit(ro_db, as_of)
            self.assertEqual(sha_before, _sha256(db_path))
            self.assertIsNone(clean["2330"]["ttm_eps"])
            self.assertIsNone(clean["2317"]["ttm_eps"])
            self.assertIsNone(clean["8358"]["ttm_eps"])

            # Poison future unfiled 2025Q4 (avail_after=2026-03-31 > 2026-03-30) -> output must remain byte-identical!
            engine2 = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine2.begin() as conn:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES ('2025-12-31', '2330', 99.0, 2025, 4, 'mops')")
                )
            engine2.dispose()

            sha_after_poison = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                poisoned = evaluate_valuation_pit(ro_db, as_of)
            self.assertEqual(sha_after_poison, _sha256(db_path))
            self.assertEqual(poisoned["2330"], clean["2330"])

    def test_evaluate_valuation_pit_leave_one_out_peer_pool_and_industry_normalization_readonly(self):
        as_of = date(2026, 7, 15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_loo.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                for i in range(13):
                    sid = f"61{i:02d}"
                    raw_ind = "24" if i % 2 == 0 else "半導體業"
                    conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES (:s, :s, :ind)"), {"s": sid, "ind": raw_ind})
                    px = 120.0 if i == 0 else (100.0 + i * 15.0)
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', :s, :p, :p, :p, :p, 2000)"),
                        {"s": sid, "p": px},
                    )
                    for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                        conn.execute(
                            text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, :s, 2.5, :y, :q, 'mops')"),
                            {"d": qd, "s": sid, "y": y, "q": q},
                        )
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                full_a = evaluate_valuation_pit(ro_db, as_of)
                sub_a = evaluate_valuation_pit(ro_db, as_of, stock_ids=["6100"])
            self.assertEqual(sha_before, _sha256(db_path))
            self.assertEqual(full_a["6100"]["status"], "ok_peer_pe")
            self.assertEqual(full_a["6100"]["peer_count"], 12)
            self.assertEqual(sub_a["6100"], full_a["6100"])

            # Mutate subject 6100 close so its own PE jumps to 190x (in pool) and 250x (>=200, outside pool):
            # subject's LOO peer_count & anchor_values MUST remain 100% identical!
            for close_px in (1900.0, 2500.0):
                engine2 = create_engine(f"sqlite+pysqlite:///{db_path}")
                with engine2.begin() as conn:
                    conn.execute(
                        text("UPDATE kline_technical SET open=:p, high=:p, low=:p, close=:p WHERE stock_id='6100'"),
                        {"p": close_px},
                    )
                engine2.dispose()
                with _open_readonly_session(db_path) as ro_db:
                    full_mut = evaluate_valuation_pit(ro_db, as_of)
                self.assertEqual(full_mut["6100"]["status"], "ok_peer_pe")
                self.assertEqual(full_mut["6100"]["peer_count"], 12)
                self.assertEqual(full_mut["6100"]["anchor_values"], full_a["6100"]["anchor_values"])

            # Deleting 1 peer leaves 11 OTHER peers (< MIN_INDUSTRY_PEERS=12) -> insufficient_peers
            engine3 = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine3.begin() as conn:
                conn.execute(text("DELETE FROM stock_basic WHERE stock_id='6112'"))
                conn.execute(text("DELETE FROM kline_technical WHERE stock_id='6112'"))
                conn.execute(text("DELETE FROM quarterly_eps WHERE stock_id='6112'"))
            engine3.dispose()
            with _open_readonly_session(db_path) as ro_db:
                full_11 = evaluate_valuation_pit(ro_db, as_of)
            self.assertEqual(full_11["6100"]["status"], "insufficient_peers")

    def test_evaluate_valuation_pit_daily_market_valuation_pit_cutoff_and_minimal_schema_readonly(self):
        as_of = date(2026, 7, 15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_dmv.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體業')"))
                conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-15', '2330', 1000, 1010, 990, 1000, 3000)"))
                for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                    conn.execute(text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 15.0, :y, :q, 'mops')"), {"d": qd, "y": y, "q": q})
                for idx in range(22):
                    yr = 2024 + ((8 + idx) // 12)
                    mo = ((8 + idx) % 12) + 1
                    conn.execute(text("INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) VALUES (:ym, '2330', 900, 50, :pe)"), {"ym": f"{yr:04d}-{mo:02d}", "pe": 12.0 + idx * 0.5})
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at) VALUES ('2026-07-15', '2330', 17.5, 5.2, 1.9, 'twse_openapi', '2026-07-15')")
                )
            engine.dispose()

            sha_clean = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                clean = evaluate_valuation_pit(ro_db, as_of)["2330"]
            self.assertEqual(sha_clean, _sha256(db_path))
            self.assertAlmostEqual(clean["pb_ratio"], 5.2, places=4)
            self.assertAlmostEqual(clean["dividend_yield"], 1.9, places=4)
            self.assertAlmostEqual(clean["official_pe"], 17.5, places=4)

            # Append future as_of + 1d poison row
            engine2 = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine2.begin() as conn:
                conn.execute(
                    text("INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at) VALUES ('2026-07-16', '2330', 99.0, 99.0, 50.0, 'twse_openapi', '2026-07-16')")
                )
            engine2.dispose()

            sha_poison = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                poisoned = evaluate_valuation_pit(ro_db, as_of)["2330"]
            self.assertEqual(sha_poison, _sha256(db_path))
            self.assertEqual(poisoned, clean)

        # Minimal schema without daily_market_valuation / convertible_bond_snapshot / catalyst_scenario
        min_engine = create_engine("sqlite+pysqlite:///:memory:")
        with min_engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
            conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, PRIMARY KEY (date, stock_id))"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('2330', '台積電', '24')"))
            conn.execute(text("INSERT INTO kline_technical VALUES ('2026-07-15', '2330', 1000.0)"))
        with Session(min_engine) as db:
            res_min = evaluate_valuation_pit(db, as_of)["2330"]
        self.assertIsNone(res_min["pb_ratio"])
        self.assertIsNone(res_min["pb_reference"])
        self.assertEqual(res_min["quality_flags"], [])
        min_engine.dispose()

    def test_evaluate_valuation_pit_split_quarantine_ignores_future_splits_readonly(self):
        as_of = date(2026, 7, 15)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_split.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體業')"))
                for qd, y, q in [
                    ("2023-06-30", 2023, 2), ("2023-09-30", 2023, 3), ("2023-12-31", 2023, 4), ("2024-03-31", 2024, 1),
                    ("2024-06-30", 2024, 2), ("2024-09-30", 2024, 3), ("2024-12-31", 2024, 4), ("2025-03-31", 2025, 1),
                    ("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1),
                ]:
                    conn.execute(text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.5, :y, :q, 'mops')"), {"d": qd, "y": y, "q": q})
                for m_idx in range(26):
                    yr = 2024 + ((5 + m_idx) // 12)
                    mo = ((5 + m_idx) % 12) + 1
                    px = 100.0 + m_idx * 4.0
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', :p, :p, :p, :p, 2000)"),
                        {"d": f"{yr:04d}-{mo:02d}-15", "p": px},
                    )
            engine.dispose()

            sha_clean = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                clean = evaluate_valuation_pit(ro_db, as_of)["2330"]
            self.assertEqual(sha_clean, _sha256(db_path))
            self.assertEqual(clean["status"], "ok_own_pe")
            self.assertGreaterEqual(clean["months_covered"], 24)
            self.assertNotIn("split_discontinuity_quarantined", clean["quality_flags"])

            # Append a -50% split AFTER as_of (2026-07-20) -> historical as_of MUST remain 100% invariant!
            engine2 = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine2.begin() as conn:
                conn.execute(
                    text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-07-20', '2330', 100, 100, 100, 100.0, 2000)")
                )
            engine2.dispose()

            sha_future_split = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                after_future_split = evaluate_valuation_pit(ro_db, as_of)["2330"]
                # Evaluate on 2026-07-25 (AFTER the split): NOW pre-split months ARE quarantined!
                on_post_split = evaluate_valuation_pit(ro_db, date(2026, 7, 25))["2330"]
            self.assertEqual(sha_future_split, _sha256(db_path))
            self.assertEqual(after_future_split, clean)
            self.assertIn("split_discontinuity_quarantined", on_post_split["quality_flags"])
            self.assertEqual(on_post_split["months_covered"], 0)

    def test_evaluate_valuation_pit_downside_eps_and_contiguous_revenue_pit_readonly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_downside.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體業')"))
                for d_s in ("2026-06-09", "2026-06-10"):
                    conn.execute(
                        text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES (:d, '2330', 100, 102, 99, 100.0, 2000)"),
                        {"d": d_s},
                    )
                for qd, y, q, ev in [
                    ("2025-03-31", 2025, 1, 2.5),
                    ("2025-06-30", 2025, 2, 2.5),
                    ("2025-09-30", 2025, 3, 2.5),
                    ("2025-12-31", 2025, 4, 2.5),
                    ("2026-03-31", 2026, 1, 1.0),  # sharp QoQ/YoY drop (-60%)
                ]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', :e, :y, :q, 'mops')"),
                        {"d": qd, "e": ev, "y": y, "q": q},
                    )
                # 2026-02..04 positive/mild rev; 2026-05 severe -60% rev filed on 2026-06-10!
                for d_s, ry, rm, yoy in [
                    ("2026-02-01", 2026, 2, 5.0),
                    ("2026-03-01", 2026, 3, -5.0),
                    ("2026-04-01", 2026, 4, -5.0),
                    ("2026-05-01", 2026, 5, -60.0),
                ]:
                    conn.execute(
                        text("INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES (:d, '2330', 1000, :yoy, :ry, :rm)"),
                        {"d": d_s, "yoy": yoy, "ry": ry, "rm": rm},
                    )
            engine.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                pit_jun9 = evaluate_valuation_pit(ro_db, date(2026, 6, 9))["2330"]
                pit_jun10 = evaluate_valuation_pit(ro_db, date(2026, 6, 10))["2330"]
            self.assertEqual(sha_before, _sha256(db_path))

            # On June 9, May revenue (-60%) is NOT yet filed -> revenue_avg_yoy uses Feb/Mar/Apr (-1.67%)
            self.assertAlmostEqual(pit_jun9["revenue_avg_yoy"], -1.67, places=2)
            # On June 10, May revenue (-60%) IS filed -> revenue_avg_yoy drops to (-5 - 5 - 60)/3 = -23.33%
            self.assertAlmostEqual(pit_jun10["revenue_avg_yoy"], -23.33, places=2)
            self.assertLess(pit_jun10["forecast_eps"], pit_jun10["ttm_eps"])
            self.assertIn("earnings_deceleration", pit_jun10["quality_flags"])

            # Appending future 2026-06 (-90%) revenue must leave June 9 & June 10 outputs byte-identical!
            engine2 = create_engine(f"sqlite+pysqlite:///{db_path}")
            with engine2.begin() as conn:
                conn.execute(
                    text("INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES ('2026-06-01', '2330', 500, -90.0, 2026, 6)")
                )
            engine2.dispose()

            with _open_readonly_session(db_path) as ro_db:
                pit_jun9_after = evaluate_valuation_pit(ro_db, date(2026, 6, 9))["2330"]
                pit_jun10_after = evaluate_valuation_pit(ro_db, date(2026, 6, 10))["2330"]
            self.assertEqual(pit_jun9_after, pit_jun9)
            self.assertEqual(pit_jun10_after, pit_jun10)

    def test_resolve_revenue_ym_and_quarter_key_honor_explicit_reject_corrupt_and_fallback_null(self):
        # Explicit valid (year, month) honored even when different from row date
        self.assertEqual(_resolve_revenue_ym(date(2026, 6, 10), 2026, 5), (2026, 5))
        self.assertEqual(_resolve_revenue_ym(date(2026, 5, 1), 2026, 6), (2026, 6))
        # Missing values fall back cleanly to row date
        self.assertEqual(_resolve_revenue_ym(date(2026, 5, 1), None, None), (2026, 5))
        self.assertEqual(_resolve_revenue_ym(date(2026, 5, 1), "", "  "), (2026, 5))
        self.assertEqual(_resolve_revenue_ym(date(2026, 5, 1), float("nan"), float("nan")), (2026, 5))
        # Explicit corrupt/out-of-range values rejected (None)
        for bad_y, bad_m in [
            (9999, 12),
            (2026, 13),
            (2026, 0),
            ("bad", 5),
            (float("inf"), 5),
            (True, 5),
        ]:
            self.assertIsNone(_resolve_revenue_ym(date(2026, 5, 1), bad_y, bad_m))

        # _resolve_quarter_key: explicit valid honored, missing falls back, corrupt rejected
        self.assertEqual(_resolve_quarter_key(date(2026, 5, 15), 2026, 1), (2026, 1))
        self.assertEqual(_resolve_quarter_key(date(2026, 3, 31), None, None), (2026, 1))
        self.assertEqual(_resolve_quarter_key(date(2026, 3, 31), float("nan"), ""), (2026, 1))
        for bad_y, bad_q in [
            (9999, 4),
            (2026, 5),
            (2026, 0),
            ("bad", 1),
            (float("inf"), 1),
            (False, 1),
        ]:
            self.assertIsNone(_resolve_quarter_key(date(2026, 3, 31), bad_y, bad_q))

        # End-to-end PIT: future-period revenue_month=6 with date='2026-05-01' & overflow 9999 rows are blocked!
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pit_corrupt_rev_eps.db"
            engine = self._create_valuation_fixture(db_path)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體業')"))
                conn.execute(text("INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES ('2026-06-15', '2330', 100, 100, 100, 100, 2000)"))
                for qd, y, q in [("2025-06-30", 2025, 2), ("2025-09-30", 2025, 3), ("2025-12-31", 2025, 4), ("2026-03-31", 2026, 1)]:
                    conn.execute(
                        text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', 2.5, :y, :q, 'mops')"),
                        {"d": qd, "y": y, "q": q},
                    )
                # Corrupt overflow year=9999 EPS row MUST be ignored (NOT converted to 2025Q1/2025Q4!)
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES ('2026-01-15', '2330', 500.0, 9999, 4, 'mops')")
                )
                for d_s, ry, rm, yoy in [
                    ("2026-03-01", 2026, 3, 10.0),
                    ("2026-04-01", 2026, 4, 10.0),
                    ("2026-05-01", 2026, 5, 10.0),
                ]:
                    conn.execute(
                        text("INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES (:d, '2330', 1000, :yoy, :ry, :rm)"),
                        {"d": d_s, "yoy": yoy, "ry": ry, "rm": rm},
                    )
                # Poison future-period (2026-06, filed 2026-07-10 > 2026-06-15) stored under date='2026-05-02'
                # AND corrupt overflow revenue_year=9999 stored under date='2026-05-03'
                conn.execute(
                    text(
                        "INSERT INTO monthly_revenue(date, stock_id, revenue, yoy_pct, revenue_year, revenue_month) VALUES "
                        "('2026-05-02', '2330', 999999, 999.0, 2026, 6), "
                        "('2026-05-03', '2330', 999999, 888.0, 9999, 12)"
                    )
                )
            engine.dispose()

            with _open_readonly_session(db_path) as ro_db:
                res = evaluate_valuation_pit(ro_db, date(2026, 6, 15))["2330"]
            self.assertAlmostEqual(res["ttm_eps"], 10.0, places=4)
            self.assertAlmostEqual(res["revenue_avg_yoy"], 10.0, places=4)

    def test_build_monthly_pe_clamps_partial_month_as_of_blocking_lookahead_and_false_staleness(self):
        engine = self._create_valuation_fixture()
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES "
                    "('2330', '台積電', '半導體業'), ('2317', '鴻海', '其他電子業')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES "
                    "('2026-05-08', '2330', 80, 80, 80, 80, 2000), "
                    "('2026-05-08', '2317', 80, 80, 80, 80, 2000)"
                )
            )
            # 2330: 2025Q1..Q4 = 2.0 each (TTM=8.0) + unfiled 2026Q1 = 10.0 (avail_after=2026-05-15)
            for qd, y, q, ev in [
                ("2025-03-31", 2025, 1, 2.0),
                ("2025-06-30", 2025, 2, 2.0),
                ("2025-09-30", 2025, 3, 2.0),
                ("2025-12-31", 2025, 4, 2.0),
                ("2026-03-31", 2026, 1, 10.0),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2330', :e, :y, :q, 'mops')"),
                    {"d": qd, "e": ev, "y": y, "q": q},
                )
            # 2317: 2024Q3..2025Q2 = 2.0 each (TTM=8.0; 2Q behind 2025Q4 -> valid on 2026-05-10, stale on 2026-05-15)
            for qd, y, q in [
                ("2024-09-30", 2024, 3),
                ("2024-12-31", 2024, 4),
                ("2025-03-31", 2025, 1),
                ("2025-06-30", 2025, 2),
            ]:
                conn.execute(
                    text("INSERT INTO quarterly_eps(date, stock_id, eps_basic, year, quarter, source) VALUES (:d, '2317', 2.0, :y, :q, 'mops')"),
                    {"d": qd, "y": y, "q": q},
                )

        with Session(engine) as db:
            build_monthly_pe(db, years=5, as_of=date(2026, 5, 10))
            may10_rows = {
                r[0]: (r[1], r[2])
                for r in db.execute(
                    text("SELECT stock_id, ttm_eps, pe FROM monthly_pe WHERE ym='2026-05'")
                ).fetchall()
            }
            self.assertAlmostEqual(may10_rows["2330"][0], 8.0, places=4)
            self.assertAlmostEqual(may10_rows["2330"][1], 10.0, places=4)
            self.assertAlmostEqual(may10_rows["2317"][0], 8.0, places=4)
            self.assertAlmostEqual(may10_rows["2317"][1], 10.0, places=4)

            build_monthly_pe(db, years=5, as_of=date(2026, 5, 15))
            may15_rows = {
                r[0]: (r[1], r[2])
                for r in db.execute(
                    text("SELECT stock_id, ttm_eps, pe FROM monthly_pe WHERE ym='2026-05'")
                ).fetchall()
            }
            self.assertAlmostEqual(may15_rows["2330"][0], 16.0, places=4)
            self.assertAlmostEqual(may15_rows["2330"][1], 5.0, places=4)
            self.assertIsNone(may15_rows["2317"][0])
            self.assertIsNone(may15_rows["2317"][1])
        engine.dispose()

    def test_split_quarantine_integer_close_list_valuations_readonly_no_theme_and_nonpositive_close_pe(self):
        # 1. Integer close column -50% split caught in _detect_split_quarantine_cutoff_ym
        int_eng = create_engine("sqlite+pysqlite:///:memory:")
        with int_eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE kline_technical (date TEXT NOT NULL, stock_id TEXT NOT NULL, close INTEGER, PRIMARY KEY (date, stock_id))"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES ('2025-06-10', '2454', 100), ('2025-07-10', '2454', 50)"
                )
            )
        with Session(int_eng) as db:
            cutoffs = _detect_split_quarantine_cutoff_ym(
                db, date(2026, 7, 15), years=5, has_kline_volume=False
            )
        self.assertEqual(cutoffs, {"2454": "2025-07"})
        int_eng.dispose()

        # 2. list_valuations runs strictly read-only without stock_theme_cache & rejects current_close <= 0 for current_pe
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ro_no_theme.db"
            ro_src = create_engine(f"sqlite+pysqlite:///{db_path}")
            with ro_src.begin() as conn:
                conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"))
                conn.execute(
                    text(
                        """
                        CREATE TABLE valuation_snapshot (
                          stock_id TEXT PRIMARY KEY, as_of TEXT, current_close REAL,
                          annual_eps_est REAL, forecast_eps REAL, tier TEXT, status TEXT, band_metric TEXT
                        )
                        """
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO stock_basic VALUES "
                        "('2330', '台積電', ' 24 '), "
                        "('2317', '零收盤', '24'), "
                        "('2454', '負收盤', '24')"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO valuation_snapshot VALUES "
                        "('2330', '2026-07-10', 1000.0, 50.0, 50.0, '合理', 'ok_own_pe', 'pe'), "
                        "('2317', '2026-07-10', 0.0, 10.0, 10.0, '合理', 'ok_own_pe', 'pe'), "
                        "('2454', '2026-07-10', -100.0, 10.0, 10.0, '合理', 'ok_own_pe', 'pe')"
                    )
                )
            ro_src.dispose()

            sha_before = _sha256(db_path)
            with _open_readonly_session(db_path) as ro_db:
                items = list_valuations(ro_db, industry="半導體業")
                det_zero = get_valuation(ro_db, "2317", date(2026, 7, 10))
                det_neg = get_valuation(ro_db, "2454", date(2026, 7, 10))
            self.assertEqual(sha_before, _sha256(db_path))

            by_sid = {x["stock_id"]: x for x in items}
            self.assertEqual(set(by_sid.keys()), {"2330", "2317", "2454"})
            self.assertAlmostEqual(by_sid["2330"]["current_pe"], 20.0, places=4)
            self.assertIsNone(by_sid["2317"]["current_pe"])
            self.assertIsNone(by_sid["2454"]["current_pe"])
            self.assertIsNone(det_zero["snapshot"]["current_pe"])
            self.assertIsNone(det_neg["snapshot"]["current_pe"])

    def test_r3_get_valuation_catalyst_consensus_sync_negative_close_tier_and_integer_pe_sort(self):
        # R3-3a: Live snapshot at 2026-04-20 (curated 3363 catalyst published 2026-04-20) queried at historical as_of=2026-04-01
        engine = self._create_valuation_fixture()
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES ('3363', '上詮', '半導體業')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-04-20', '3363', 200, 200, 200, 200, 2000)"
                )
            )
        with Session(engine) as db:
            rebuild_valuation_snapshot(db, date(2026, 4, 20))
            det_apr20 = get_valuation(db, "3363", as_of=date(2026, 4, 20))
            det_apr01 = get_valuation(db, "3363", as_of=date(2026, 4, 1))
        self.assertTrue(det_apr20["has_catalyst"])
        self.assertTrue(det_apr20["snapshot"]["has_catalyst"])
        self.assertEqual(len(det_apr20["catalyst_scenarios"]), 1)
        self.assertFalse(det_apr01["has_catalyst"])
        self.assertFalse(det_apr01["snapshot"]["has_catalyst"])
        self.assertEqual(det_apr01["catalyst_scenarios"], [])
        engine.dispose()

        # R3-3b: Legacy snapshot with NULL has_catalyst / has_consensus reconciled with live DB tables
        leg_eng = self._create_valuation_fixture()
        with leg_eng.begin() as conn:
            conn.execute(
                text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('3363', '上詮', '半導體業')")
            )
            conn.execute(
                text(
                    "INSERT INTO valuation_snapshot("
                    "  stock_id, as_of, current_close, annual_eps_est, forecast_eps, "
                    "  status, tier, band_metric, anchor_values_json, has_catalyst, has_consensus"
                    ") VALUES ("
                    "  '3363', '2026-04-20', -100.0, 10.0, 10.0, "
                    "  'ok_own_pe', '未知', 'pe', '[10, 12, 14, 16, 18, 20]', NULL, NULL"
                    ")"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO catalyst_scenario("
                    "  scenario_id, stock_id, title, review_status, published_at, diluted_shares, asp, fx_rate, attribution_ratio, net_margin, updated_at"
                    ") VALUES ('cat1', '3363', 'CPO', 'approved', '2026-04-20', 100000000, 10, 32, 1, 0.2, '2026-04-20')"
                )
            )
            for idx, (inst, eps_v) in enumerate([("高盛證券", 10.0), ("瑞銀證券", 11.0), ("花旗證券", 12.0)], start=1):
                conn.execute(
                    text(
                        "INSERT INTO forward_eps_estimate("
                        "  estimate_id, stock_id, target_year, eps, institution, source_url, published_at, discovered_at, review_status, updated_at"
                        ") VALUES (:eid, '3363', 2026, :eps, :inst, 'https://example.com', '2026-04-10', '2026-04-10', 'approved', '2026-04-10')"
                    ),
                    {"eid": f"est_{idx}", "eps": eps_v, "inst": inst},
                )
        with Session(leg_eng) as db:
            det_leg = get_valuation(db, "3363", as_of=date(2026, 4, 20))
        self.assertTrue(det_leg["has_catalyst"])
        self.assertTrue(det_leg["snapshot"]["has_catalyst"])
        self.assertEqual(len(det_leg["catalyst_scenarios"]), 1)
        self.assertTrue(det_leg["has_consensus"])
        self.assertTrue(det_leg["snapshot"]["has_consensus"])
        self.assertEqual(det_leg["consensus"]["source_count"], 3)
        # R3-4: Negative current_close=-100.0 must yield scenario tier == '未知' (never '特價')
        self.assertTrue(det_leg["scenario_valuations"])
        for sc in det_leg["scenario_valuations"]:
            self.assertEqual(sc["tier"], "未知")
            self.assertIsNone(sc["current_pe"])
        leg_eng.dispose()

        # R3-4b / DEF-R3-1: Direct _tier_from_price non-positive / non-finite guards +
        # get_valuation() P/S scenario tier must return '未知' (never leak poisoned '特價')
        # when current_close is 0.0, -100.0, 9e999 (+Inf), or NULL.
        sample_bounds = [10.0, 20.0, 30.0, 40.0, 50.0]
        for bad_px in (0.0, -100.0, float("nan"), float("inf"), float("-inf")):
            self.assertEqual(_tier_from_price(bad_px, sample_bounds), "未知")
        self.assertEqual(_tier_from_price(15.0, sample_bounds), "便宜")

        ps_eng = self._create_valuation_fixture()
        with ps_eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry) VALUES "
                    "('6101', '零價PS', '半導體業'), "
                    "('6102', '負價PS', '半導體業'), "
                    "('6103', '無窮PS', '半導體業'), "
                    "('6104', '空值PS', '半導體業'), "
                    "('6105', '正常PS', '半導體業')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO valuation_snapshot("
                    "  stock_id, as_of, current_close, status, tier, band_metric, "
                    "  anchor_values_json, price_anchors_json, peer_count"
                    ") VALUES "
                    "('6101', '2026-04-20', 0.0, 'ok_peer_ps', '特價', 'ps', '[1,2,3,4,5,6]', '[10,20,30,40,50,60]', 12), "
                    "('6102', '2026-04-20', -100.0, 'ok_peer_ps', '特價', 'ps', '[1,2,3,4,5,6]', '[10,20,30,40,50,60]', 12), "
                    "('6103', '2026-04-20', 9e999, 'ok_peer_ps', '特價', 'ps', '[1,2,3,4,5,6]', '[10,20,30,40,50,60]', 12), "
                    "('6104', '2026-04-20', NULL, 'ok_peer_ps', '特價', 'ps', '[1,2,3,4,5,6]', '[10,20,30,40,50,60]', 12), "
                    "('6105', '2026-04-20', 15.0, 'ok_peer_ps', '便宜', 'ps', '[1,2,3,4,5,6]', '[10,20,30,40,50,60]', 12)"
                )
            )
        with Session(ps_eng) as db:
            for sid in ("6101", "6102", "6103", "6104"):
                det_ps = get_valuation(db, sid, as_of=date(2026, 4, 20))
                self.assertEqual(len(det_ps["scenario_valuations"]), 1, sid)
                self.assertEqual(det_ps["scenario_valuations"][0]["band_metric"], "ps", sid)
                self.assertEqual(det_ps["scenario_valuations"][0]["tier"], "未知", sid)
                self.assertIsNone(det_ps["scenario_valuations"][0]["current_pe"], sid)
                if sid in ("6103", "6104"):
                    self.assertIsNone(det_ps["snapshot"]["current_close"], sid)
            det_ps_ok = get_valuation(db, "6105", as_of=date(2026, 4, 20))
            self.assertEqual(len(det_ps_ok["scenario_valuations"]), 1)
            self.assertEqual(det_ps_ok["scenario_valuations"][0]["tier"], "便宜")
        ps_eng.dispose()

        # R3-5: list_valuations(sort='current_pe', direction='desc') uses REAL float division on INTEGER columns
        int_eng = create_engine("sqlite+pysqlite:///:memory:")
        with int_eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE valuation_snapshot ("
                    "  stock_id TEXT PRIMARY KEY, as_of TEXT, current_close INTEGER, "
                    "  annual_eps_est INTEGER, forecast_eps INTEGER, tier TEXT, status TEXT, band_metric TEXT"
                    ")"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO stock_basic VALUES ('2001', '甲', '24'), ('2002', '乙', '24')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO valuation_snapshot VALUES "
                    "('2001', '2026-07-10', 100, 7, 7, '合理', 'ok_own_pe', 'pe'), "
                    "('2002', '2026-07-10', 104, 7, 7, '合理', 'ok_own_pe', 'pe')"
                )
            )
        with Session(int_eng) as db:
            desc_items = list_valuations(db, sort="current_pe", direction="desc")
            asc_items = list_valuations(db, sort="current_pe", direction="asc")
        self.assertEqual([x["stock_id"] for x in desc_items], ["2002", "2001"])
        self.assertEqual([x["stock_id"] for x in asc_items], ["2001", "2002"])
        self.assertAlmostEqual(desc_items[0]["current_pe"], 104.0 / 7.0, places=4)
        self.assertAlmostEqual(desc_items[1]["current_pe"], 100.0 / 7.0, places=4)
        int_eng.dispose()


if __name__ == "__main__":
    unittest.main()
