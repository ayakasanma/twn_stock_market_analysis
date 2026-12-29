from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.database import Base
from backend.services.data_quality import (
    audit_mainforce_history_coverage,
    latest_mainforce_history_audit,
)
from backend.services.data_status import database_status
from scripts.backfill_mainforce import (
    _parse_target_dates,
    backfill_mainforce_batch,
    ensure_miss_audit_table,
)


def _trading_days(end_day: date, count: int) -> list[date]:
    days: list[date] = []
    cur = end_day
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _create_minimal_schema(conn) -> None:
    conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, type TEXT, industry TEXT)"))
    conn.execute(
        text(
            """
            CREATE TABLE kline_technical (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              open REAL, high REAL, low REAL, close REAL, volume INTEGER,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE daily_chip (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              securities_trader_id TEXT NOT NULL,
              securities_trader TEXT,
              price REAL,
              buy INTEGER,
              sell INTEGER,
              PRIMARY KEY (date, stock_id, securities_trader_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE data_quality_audit (
              audit_id TEXT PRIMARY KEY,
              run_at TEXT NOT NULL,
              check_type TEXT NOT NULL,
              rows_checked INTEGER DEFAULT 0,
              affected_count INTEGER DEFAULT 0,
              fixed_count INTEGER DEFAULT 0,
              details_json TEXT
            )
            """
        )
    )


def _seed_market(
    conn,
    *,
    stock_count: int,
    trading_days: list[date],
    covered_counts_by_date: dict[date, int],
    rows_per_covered_stock: int = 8,
    volume: int = 1000,
) -> list[str]:
    stock_ids = [f"{1100 + idx:04d}" for idx in range(stock_count)]
    conn.execute(
        text("INSERT INTO stock_basic (stock_id, name, type, industry) VALUES (:sid, :name, 'twse', 'tech')"),
        [{"sid": sid, "name": f"Stock {sid}"} for sid in stock_ids],
    )
    kline_rows = [
        {
            "d": day.isoformat(),
            "sid": sid,
            "v": volume,
        }
        for day in trading_days
        for sid in stock_ids
    ]
    conn.execute(
        text(
            "INSERT INTO kline_technical (date, stock_id, open, high, low, close, volume) "
            "VALUES (:d, :sid, 100.0, 102.0, 99.0, 101.0, :v)"
        ),
        kline_rows,
    )
    chip_rows = []
    for day in trading_days:
        covered_n = covered_counts_by_date.get(day, stock_count)
        for sid in stock_ids[:covered_n]:
            for b_idx in range(rows_per_covered_stock):
                chip_rows.append(
                    {
                        "d": day.isoformat(),
                        "sid": sid,
                        "tid": f"9{b_idx:03d}",
                        "tname": f"Broker {b_idx}",
                        "buy": 10 + b_idx,
                        "sell": 2,
                    }
                )
    if chip_rows:
        conn.execute(
            text(
                "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                "VALUES (:d, :sid, :tid, :tname, NULL, :buy, :sell)"
            ),
            chip_rows,
        )
    return stock_ids


class MainforceHistoryGapAuditTests(unittest.TestCase):
    def test_audit_detects_historical_gaps_even_when_latest_session_is_healthy(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        days = _trading_days(date(2026, 12, 28), 10)
        # Map dates matching the Dec 22/23 live incident shape (skipping Dec 25 holiday).
        dec_28 = date(2026, 12, 28)
        dec_24 = date(2026, 12, 24)
        dec_23 = date(2026, 12, 23)
        dec_22 = date(2026, 12, 22)
        trading = [d for d in days if d != date(2026, 12, 25)]
        covered = {d: 98 for d in trading}
        covered[dec_24] = 97
        covered[dec_23] = 2   # ~2% like 29/1945
        covered[dec_22] = 3   # ~3% like 38/1946
        covered[dec_28] = 98  # latest session healthy

        with engine.begin() as conn:
            _create_minimal_schema(conn)
            _seed_market(
                conn,
                stock_count=100,
                trading_days=trading,
                covered_counts_by_date=covered,
                rows_per_covered_stock=8,
            )

        with Session(engine) as db:
            report = audit_mainforce_history_coverage(db, lookback_sessions=10)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "severe_gap")
        self.assertEqual(report["as_of"], "2026-12-28")
        self.assertEqual(report["incomplete_dates"], ["2026-12-23", "2026-12-22"])
        self.assertEqual(report["severe_gap_dates"], ["2026-12-23", "2026-12-22"])
        self.assertEqual(report["incomplete_session_count"], 2)
        self.assertEqual(report["severe_gap_session_count"], 2)
        self.assertEqual(report["worst_session"]["date"], "2026-12-23")
        self.assertEqual(report["worst_session"]["mainforce_stocks"], 2)
        self.assertEqual(report["worst_session"]["missing_stocks"], 98)
        self.assertEqual(report["worst_session"]["required_stocks"], 95)
        self.assertEqual(report["baseline_mainforce_median"], 98.0)

        by_date = {item["date"]: item for item in report["sessions"]}
        self.assertEqual(by_date["2026-12-28"]["status"], "ok")
        self.assertEqual(by_date["2026-12-24"]["status"], "ok")
        self.assertEqual(by_date["2026-12-23"]["status"], "severe_gap")
        self.assertEqual(by_date["2026-12-22"]["status"], "severe_gap")

    def test_audit_ignores_zero_activity_non_four_digit_and_supports_readonly_and_recording(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d1 = date(2026, 12, 21)
        d2 = date(2026, 12, 22)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            sids = _seed_market(
                conn,
                stock_count=20,
                trading_days=[d1, d2],
                covered_counts_by_date={d1: 20, d2: 2},
                rows_per_covered_stock=2,  # below 8-row density floor for vol=1000
                volume=1000,
            )
            # Add zero-activity rows on d2 for the remaining 18 stocks — must NOT count as coverage!
            conn.execute(
                text(
                    "INSERT INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                    "VALUES (:d, :sid, '9999', 'Empty', NULL, 0, 0)"
                ),
                [{"d": d2.isoformat(), "sid": sid} for sid in sids[2:]],
            )
            # Add a 6-char active ETF and a zero-volume stock — must NOT pollute denominator/numerator.
            conn.execute(text("INSERT INTO stock_basic VALUES ('00981A', 'ETF', 'twse', 'etf')"))
            conn.execute(
                text(
                    "INSERT INTO kline_technical VALUES "
                    "('2026-12-22', '00981A', 10, 11, 9, 10, 5000),"
                    "('2026-12-22', '9999', 10, 11, 9, 10, 0)"
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('9999', 'ZeroVol', 'twse', 'tech')"))
            conn.execute(
                text("INSERT INTO daily_chip VALUES ('2026-12-22', '00981A', '9001', 'B', NULL, 10, 0)")
            )

        with Session(engine) as db:
            # Verify read-only SQLite query_only mode succeeds when record_audit=False.
            db.execute(text("PRAGMA query_only = ON"))
            ro_report = audit_mainforce_history_coverage(db, lookback_sessions=5, record_audit=False)
            db.execute(text("PRAGMA query_only = OFF"))

            by_date = {item["date"]: item for item in ro_report["sessions"]}
            self.assertEqual(by_date["2026-12-22"]["kline_stocks"], 20)
            self.assertEqual(by_date["2026-12-22"]["mainforce_stocks"], 2)
            self.assertEqual(by_date["2026-12-22"]["status"], "severe_gap")
            # d1 has 20/20 meaningful coverage (ok), but only 2 rows/stock (< 8 floor) -> density warning!
            self.assertEqual(by_date["2026-12-21"]["status"], "ok")
            self.assertEqual(by_date["2026-12-21"]["low_density_stocks"], 20)
            self.assertTrue(by_date["2026-12-21"]["density_warning"])
            self.assertIn("2026-12-21", ro_report["density_warning_dates"])
            self.assertIsNone(latest_mainforce_history_audit(db))

            # Recording audit stores check_type='mainforce_history' without touching 'kline' audits.
            audit_mainforce_history_coverage(db, lookback_sessions=5, record_audit=True)
            stored = latest_mainforce_history_audit(db)
            self.assertIsNotNone(stored)
            self.assertEqual(stored["affected_count"], 1)
            self.assertEqual(stored["incomplete_dates"], ["2026-12-22"])

    def test_database_status_surfaces_historical_mainforce_gaps(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        # Ensure auxiliary tables queried by database_status exist.
        from backend.services.db_migrations import run_migrations

        run_migrations(engine)

        dec_21 = date(2026, 12, 21)
        dec_22 = date(2026, 12, 22)
        dec_23 = date(2026, 12, 23)
        dec_24 = date(2026, 12, 24)
        dec_28 = date(2026, 12, 28)
        with engine.begin() as conn:
            _seed_market(
                conn,
                stock_count=20,
                trading_days=[dec_21, dec_22, dec_23, dec_24, dec_28],
                covered_counts_by_date={
                    dec_21: 20,
                    dec_22: 1,
                    dec_23: 1,
                    dec_24: 20,
                    dec_28: 20,
                },
                rows_per_covered_stock=8,
            )

        with Session(engine) as db:
            status = database_status(db)

        mf_cov = status["coverage"]["mainforce"]
        self.assertEqual(mf_cov["recent_incomplete_dates"], ["2026-12-23", "2026-12-22"])
        self.assertEqual(mf_cov["recent_severe_gap_dates"], ["2026-12-23", "2026-12-22"])
        self.assertEqual(mf_cov["recent_incomplete_sessions"], 2)
        self.assertFalse(status["coverage"]["mainforce_history_audit"]["ok"])
        self.assertEqual(status["coverage"]["mainforce_history_audit"]["status"], "severe_gap")

        chip_cat = next(c for c in status["categories"] if c["key"] == "daily_chip")
        self.assertFalse(chip_cat["history_coverage_ok"])
        self.assertEqual(chip_cat["history_ready_days"], 60)
        self.assertEqual(chip_cat["recent_incomplete_sessions"], 2)
        self.assertEqual(chip_cat["recent_incomplete_dates"], ["2026-12-23", "2026-12-22"])


class MainforceBackfillGapRepairTests(unittest.TestCase):
    def test_backfill_prioritizes_recent_gaps_even_when_all_stocks_exceed_60_day_min(self):
        """Reproduces the live bug where covered_days (~63) >= min_days (60) hid 12/22 and 12/23."""
        engine = create_engine("sqlite+pysqlite:///:memory:")
        # 66 trading days ending 2026-12-28 (excluding Dec 25 holiday) -> ~64 covered days/stock!
        raw_days = _trading_days(date(2026, 12, 28), 67)
        trading = [d for d in raw_days if d != date(2026, 12, 25)][-66:]
        dec_22 = date(2026, 12, 22)
        dec_23 = date(2026, 12, 23)
        dec_28 = date(2026, 12, 28)

        covered = {d: 30 for d in trading}
        covered[dec_23] = 1  # severe gap
        covered[dec_22] = 2  # severe gap
        covered[dec_28] = 30  # latest day already 100% covered!

        with engine.begin() as conn:
            _create_minimal_schema(conn)
            sids = _seed_market(
                conn,
                stock_count=30,
                trading_days=trading,
                covered_counts_by_date=covered,
                rows_per_covered_stock=8,
            )

        calls: list[tuple[date, date, list[str]]] = []

        def fake_loader(db, batch_sids, *, start_date, end_date, weekdays_only=True):
            calls.append((start_date, end_date, list(batch_sids)))
            assert start_date == end_date
            d_iso = start_date.isoformat()
            rows = []
            items = []
            for sid in batch_sids:
                for b_idx in range(8):
                    rows.append(
                        {
                            "d": d_iso,
                            "sid": sid,
                            "tid": f"8{b_idx:03d}",
                            "tname": f"Broker {b_idx}",
                            "buy": 5,
                            "sell": 1,
                        }
                    )
                items.append({"stock_id": sid, "date": d_iso, "loaded": 8})
            db.execute(
                text(
                    "INSERT OR REPLACE INTO daily_chip "
                    "(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                    "VALUES (:d, :sid, :tid, :tname, NULL, :buy, :sell)"
                ),
                rows,
            )
            db.commit()
            return {
                "loaded_total": len(rows),
                "tasks_planned": len(batch_sids),
                "tasks_skipped_existing": 0,
                "items": items,
            }

        with Session(engine) as db, patch(
            "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
        ), patch(
            "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
            side_effect=fake_loader,
        ):
            result = backfill_mainforce_batch(
                db,
                limit=5,  # small rotation limit must NOT stop full-session gap repair!
                history_days=60,
                min_days=60,
                miss_cooldown_days=30,
            )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["mode"], "gap_repair")
        self.assertEqual(result["as_of"], "2026-12-28")
        self.assertEqual(result["history_end_date"], "2026-12-27")
        self.assertEqual(result["gap_sessions_detected"], ["2026-12-23", "2026-12-22"])
        self.assertEqual(result["gap_sessions_targeted"], ["2026-12-23", "2026-12-22"])
        self.assertTrue(result["database_mutated"])
        # Newest incomplete session prioritized first, never touching as_of (2026-12-28).
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], dec_23)
        self.assertEqual(calls[0][1], dec_23)
        self.assertEqual(calls[0][2], sids[1:])  # 29 missing stocks
        self.assertEqual(calls[1][0], dec_22)
        self.assertEqual(calls[1][1], dec_22)
        self.assertEqual(calls[1][2], sids[2:])  # 28 missing stocks

        self.assertFalse(result["audit_before"]["ok"])
        self.assertTrue(result["audit_after"]["ok"])
        self.assertEqual(result["audit_after"]["incomplete_dates"], [])
        self.assertEqual(result["gap_repair_summary"][0]["coverage_before"], 1)
        self.assertEqual(result["gap_repair_summary"][0]["coverage_after"], 30)
        self.assertEqual(result["gap_repair_summary"][1]["coverage_before"], 2)
        self.assertEqual(result["gap_repair_summary"][1]["coverage_after"], 30)

    def test_severe_gap_bypasses_stale_cooldown_clears_recovered_and_keeps_same_day_guard(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d1 = date(2026, 12, 21)
        d2 = date(2026, 12, 22)
        d3 = date(2026, 12, 24)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            sids = _seed_market(
                conn,
                stock_count=20,
                trading_days=[d1, d2, d3],
                covered_counts_by_date={d1: 20, d2: 2, d3: 20},
                rows_per_covered_stock=8,
            )

        stale_sid = sids[2]     # stale 5-day-old miss -> must be BYPASSED on severe gap!
        same_day_sid = sids[3]  # recorded TODAY -> skipped unless ignore_cooldown=True!

        with Session(engine) as db:
            ensure_miss_audit_table(db)
            db.execute(
                text(
                    "INSERT INTO mainforce_history_miss (stock_id, date, reason, attempted_at) VALUES "
                    "(:s1, '2026-12-22', 'Sinotrade mainforce table is missing', '2026-12-24'),"
                    "(:s2, '2026-12-22', 'Sinotrade mainforce table is missing', '2026-12-29')"
                ),
                {"s1": stale_sid, "s2": same_day_sid},
            )
            db.commit()

            requested_waves: list[list[str]] = []

            def fake_loader(db_sess, batch_sids, *, start_date, end_date, weekdays_only=True):
                requested_waves.append(list(batch_sids))
                d_iso = start_date.isoformat()
                rows = [
                    {
                        "d": d_iso,
                        "sid": sid,
                        "tid": "9001",
                        "tname": "Broker",
                        "buy": 10,
                        "sell": 0,
                    }
                    for sid in batch_sids
                ]
                db_sess.execute(
                    text(
                        "INSERT OR REPLACE INTO daily_chip "
                        "(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (:d, :sid, :tid, :tname, NULL, :buy, :sell)"
                    ),
                    rows,
                )
                db_sess.commit()
                return {
                    "loaded_total": len(rows),
                    "tasks_planned": len(batch_sids),
                    "tasks_skipped_existing": 0,
                    "items": [{"stock_id": sid, "date": d_iso, "loaded": 1} for sid in batch_sids],
                }

            with patch(
                "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
            ), patch(
                "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
                side_effect=fake_loader,
            ):
                first = backfill_mainforce_batch(
                    db,
                    limit=10,
                    history_days=60,
                    min_days=60,
                    miss_cooldown_days=30,
                )
                self.assertIn(stale_sid, requested_waves[0])
                self.assertNotIn(same_day_sid, requested_waves[0])
                self.assertEqual(first["gap_repair_summary"][0]["cooldown_policy"], "same_day_only")
                self.assertEqual(first["skipped_cooldown_stocks"], 1)
                self.assertEqual(first["misses_cleared"], 1)

                remaining_misses = db.execute(
                    text("SELECT stock_id FROM mainforce_history_miss WHERE date='2026-12-22'")
                ).fetchall()
                self.assertEqual([r[0] for r in remaining_misses], [same_day_sid])

                # Explicit target_dates + ignore_cooldown=True retries even same-day misses!
                second = backfill_mainforce_batch(
                    db,
                    limit=10,
                    history_days=60,
                    min_days=60,
                    miss_cooldown_days=30,
                    target_dates=["2026-12-22"],
                    ignore_cooldown=True,
                )
                self.assertEqual(requested_waves[1], [same_day_sid])
                self.assertEqual(
                    second["gap_repair_summary"][0]["cooldown_policy"],
                    "bypassed_ignore_cooldown",
                )
                self.assertEqual(second["misses_cleared"], 1)
                remaining_after = db.execute(
                    text("SELECT COUNT(*) FROM mainforce_history_miss WHERE date='2026-12-22'")
                ).scalar()
                self.assertEqual(remaining_after, 0)

    def test_explicit_target_dates_rejects_as_of_and_bounds_per_session_stock_limit(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d1 = date(2026, 12, 22)
        d2 = date(2026, 12, 23)
        d3 = date(2026, 12, 28)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            sids = _seed_market(
                conn,
                stock_count=10,
                trading_days=[d1, d2, d3],
                covered_counts_by_date={d1: 1, d2: 1, d3: 10},
            )

        with Session(engine) as db, patch(
            "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
        ):
            with self.assertRaises(ValueError):
                backfill_mainforce_batch(
                    db,
                    limit=10,
                    history_days=60,
                    min_days=60,
                    target_dates=["2026-12-28"],  # equals as_of -> forbidden!
                )
            with self.assertRaises(ValueError):
                _parse_target_dates(["2026-13-99"])

            seen: list[tuple[date, list[str]]] = []

            def fake_loader(_db, batch_sids, *, start_date, end_date, weekdays_only=True):
                seen.append((start_date, list(batch_sids)))
                return {
                    "loaded_total": len(batch_sids),
                    "tasks_planned": len(batch_sids),
                    "tasks_skipped_existing": 0,
                    "items": [{"stock_id": s, "date": start_date.isoformat(), "loaded": 1} for s in batch_sids],
                }

            with patch(
                "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
                side_effect=fake_loader,
            ):
                res = backfill_mainforce_batch(
                    db,
                    limit=2,
                    history_days=60,
                    min_days=60,
                    target_dates=["2026-12-22,2026-12-23"],
                    gap_stock_limit=4,
                )

            self.assertEqual(res["mode"], "explicit_target_dates")
            self.assertEqual(res["gap_sessions_targeted"], ["2026-12-23", "2026-12-22"])
            self.assertEqual(seen, [(d2, sids[1:5]), (d1, sids[1:5])])
            self.assertEqual(res["regular_rotation_stocks"], 0)

    def test_non_severe_incomplete_respects_cooldown_and_falls_through_to_rotation(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d_old = date(2026, 11, 2)
        d_mid = date(2026, 12, 22)
        d_as_of = date(2026, 12, 24)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            # 20 stocks: on d_mid 18/20 (90% -> incomplete, NOT severe_gap since >= 85%).
            # On d_old 19/20 (95% -> ok), stock sids[19] is missing d_old so regular rotation needs it.
            sids = _seed_market(
                conn,
                stock_count=20,
                trading_days=[d_old, d_mid, d_as_of],
                covered_counts_by_date={d_old: 19, d_mid: 18, d_as_of: 20},
            )

        with Session(engine) as db:
            ensure_miss_audit_table(db)
            # Both missing stocks on d_mid have an active 30-day miss from 4 days ago.
            db.execute(
                text(
                    "INSERT INTO mainforce_history_miss (stock_id, date, reason, attempted_at) VALUES "
                    "(:s1, '2026-12-22', 'empty_snapshot', '2026-12-25'),"
                    "(:s2, '2026-12-22', 'empty_snapshot', '2026-12-25')"
                ),
                {"s1": sids[18], "s2": sids[19]},
            )
            db.commit()

            calls: list[tuple[date, date, list[str]]] = []

            def fake_loader(_db, batch_sids, *, start_date, end_date, weekdays_only=True):
                calls.append((start_date, end_date, list(batch_sids)))
                return {
                    "loaded_total": 5,
                    "tasks_planned": len(batch_sids),
                    "tasks_skipped_existing": 0,
                    "items": [{"stock_id": s, "date": start_date.isoformat(), "loaded": 5} for s in batch_sids],
                }

            with patch(
                "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
            ), patch(
                "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
                side_effect=fake_loader,
            ):
                res = backfill_mainforce_batch(
                    db,
                    limit=10,
                    history_days=60,
                    min_days=60,
                    miss_cooldown_days=30,
                )

            # Gap session was detected, cooled-down stocks skipped under standard cooldown,
            # and regular rotation seamlessly ran for sids[19] on d_old!
            self.assertEqual(res["gap_sessions_detected"], ["2026-12-22"])
            self.assertEqual(res["gap_sessions_targeted"], [])
            self.assertEqual(res["gap_repair_summary"][0]["cooldown_policy"], "standard_cooldown")
            self.assertEqual(res["gap_repair_summary"][0]["cooldown_skipped"], 2)
            self.assertEqual(res["mode"], "rotation")
            self.assertEqual(calls, [(d_old, d_old, [sids[19]])])

    def test_mass_outage_suppresses_cooldown_pollution(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d1 = date(2026, 12, 22)
        d2 = date(2026, 12, 24)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            _seed_market(
                conn,
                stock_count=60,
                trading_days=[d1, d2],
                covered_counts_by_date={d1: 0, d2: 60},
            )

        def outage_loader(_db, batch_sids, *, start_date, end_date, weekdays_only=True):
            d_iso = start_date.isoformat()
            items = []
            for idx, sid in enumerate(batch_sids):
                if idx < 55:
                    items.append(
                        {"stock_id": sid, "date": d_iso, "loaded": 0, "error": "Sinotrade mainforce table is missing"}
                    )
                else:
                    items.append({"stock_id": sid, "date": d_iso, "loaded": 8})
            return {
                "loaded_total": 40,
                "tasks_planned": len(batch_sids),
                "tasks_skipped_existing": 0,
                "items": items,
            }

        with Session(engine) as db, patch(
            "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
        ), patch(
            "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
            side_effect=outage_loader,
        ):
            res = backfill_mainforce_batch(
                db,
                limit=60,
                history_days=60,
                min_days=60,
                miss_cooldown_days=30,
            )
            self.assertEqual(res["misses_recorded"], 0)
            self.assertEqual(res["outage_cooldown_suppressed_dates"], ["2026-12-22"])

    def test_audit_only_and_multi_gap_session_and_task_budgeting(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        trading = [
            date(2026, 12, 8),
            date(2026, 12, 9),
            date(2026, 12, 14),
            date(2026, 12, 22),
            date(2026, 12, 23),
            date(2026, 12, 28),
        ]
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            _seed_market(
                conn,
                stock_count=20,
                trading_days=trading,
                covered_counts_by_date={
                    date(2026, 12, 8): 1,
                    date(2026, 12, 9): 1,
                    date(2026, 12, 14): 1,
                    date(2026, 12, 22): 2,
                    date(2026, 12, 23): 1,
                    date(2026, 12, 28): 20,
                },
            )

        with Session(engine) as db, patch(
            "scripts.backfill_mainforce.taipei_today", return_value=date(2026, 12, 29)
        ), patch(
            "scripts.backfill_mainforce.load_sinotrade_daily_chip_history",
        ) as mocked_loader:
            audit = backfill_mainforce_batch(
                db,
                limit=10,
                history_days=60,
                min_days=60,
                audit_only=True,
            )
            self.assertEqual(audit["status"], "audit_only")
            self.assertFalse(audit["database_mutated"])
            self.assertEqual(
                audit["gap_sessions_detected"],
                ["2026-12-23", "2026-12-22", "2026-12-14", "2026-12-09", "2026-12-08"],
            )
            mocked_loader.assert_not_called()

            mocked_loader.side_effect = lambda _db, sids, *, start_date, end_date, weekdays_only=True: {
                "loaded_total": len(sids),
                "tasks_planned": len(sids),
                "tasks_skipped_existing": 0,
                "items": [{"stock_id": s, "date": start_date.isoformat(), "loaded": 1} for s in sids],
            }
            budgeted = backfill_mainforce_batch(
                db,
                limit=10,
                history_days=60,
                min_days=60,
                gap_max_sessions=2,
                gap_max_tasks=25,  # 19 on 12/23 + 6 on 12/22 = 25 total tasks!
            )
            self.assertEqual(budgeted["gap_sessions_targeted"], ["2026-12-23", "2026-12-22"])
            self.assertEqual(budgeted["gap_repair_summary"][0]["stocks_targeted"], 19)
            self.assertEqual(budgeted["gap_repair_summary"][1]["stocks_targeted"], 6)
            self.assertEqual(budgeted["tasks_planned"], 25)

    def test_audit_empty_db_and_historical_universe_growth_without_false_positives(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            _create_minimal_schema(conn)
        with Session(engine) as db:
            empty = audit_mainforce_history_coverage(db, lookback_sessions=10)
            self.assertEqual(empty["status"], "empty_db")
            self.assertTrue(empty["ok"])
            self.assertIsNone(empty["baseline_kline_median"])
            self.assertIsNone(empty["baseline_mainforce_median"])

        # Earlier session had 10 active stocks (all 10 covered = 100%), later session grew to 20 (all 20 covered).
        with engine.begin() as conn:
            sids = [f"{2000 + i:04d}" for i in range(20)]
            conn.execute(
                text("INSERT INTO stock_basic (stock_id, name, type, industry) VALUES (:sid, 'S', 'twse', 'tech')"),
                [{"sid": sid} for sid in sids],
            )
            kline_rows = [
                *[{"d": "2026-12-21", "sid": sid} for sid in sids[:10]],
                *[{"d": "2026-12-22", "sid": sid} for sid in sids],
            ]
            conn.execute(
                text("INSERT INTO kline_technical VALUES (:d, :sid, 10, 11, 9, 10, 500)"),
                kline_rows,
            )
            chip_rows = [
                {"d": row["d"], "sid": row["sid"], "tid": f"9{b:03d}"}
                for row in kline_rows
                for b in range(8)
            ]
            conn.execute(
                text("INSERT INTO daily_chip VALUES (:d, :sid, :tid, 'B', NULL, 10, 2)"),
                chip_rows,
            )
        with Session(engine) as db:
            report = audit_mainforce_history_coverage(db, lookback_sessions=5)
            self.assertTrue(report["ok"])
            self.assertEqual(report["incomplete_dates"], [])
            self.assertEqual(report["sessions_checked"], 2)

    def test_cli_audit_only_and_fail_on_gap_exit_code(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            out_path = Path(tmpdir) / "audit.json"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                _seed_market(
                    conn,
                    stock_count=20,
                    trading_days=[date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 28)],
                    covered_counts_by_date={
                        date(2026, 12, 22): 2,
                        date(2026, 12, 23): 1,
                        date(2026, 12, 28): 20,
                    },
                )
            engine.dispose()

            env = {
                **os.environ,
                "DATABASE_URL": f"sqlite:///{db_path}",
                "SCHEDULER_ENABLED": "false",
                "AUTO_BOOTSTRAP_ETF_ON_START": "false",
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "scripts" / "backfill_mainforce.py"),
                    "--audit-only",
                    "--fail-on-gap",
                    "--gap-lookback-sessions",
                    "10",
                    "--output",
                    str(out_path),
                ],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=proc.stderr or proc.stdout)
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "audit_only")
            self.assertFalse(payload["database_mutated"])
            self.assertEqual(payload["gap_sessions_detected"], ["2026-12-23", "2026-12-22"])

    def test_severe_gap_uses_unrounded_ratio_boundary(self):
        # 2/3 = 0.666666... rounds to 0.6667 at 4 decimals, but is strictly < 0.6667.
        engine = create_engine("sqlite+pysqlite:///:memory:")
        d1 = date(2026, 12, 22)
        with engine.begin() as conn:
            _create_minimal_schema(conn)
            _seed_market(
                conn,
                stock_count=3,
                trading_days=[d1],
                covered_counts_by_date={d1: 2},
                rows_per_covered_stock=8,
            )

        with Session(engine) as db:
            report = audit_mainforce_history_coverage(
                db,
                lookback_sessions=5,
                min_coverage_ratio=0.95,
                severe_gap_ratio=0.6667,
            )

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "severe_gap")
        self.assertEqual(report["severe_gap_dates"], ["2026-12-22"])
        self.assertEqual(report["sessions"][0]["coverage_ratio"], 0.6667)
        self.assertEqual(report["sessions"][0]["status"], "severe_gap")

    def test_database_status_fails_closed_when_mainforce_audit_raises(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        from backend.services.db_migrations import run_migrations

        run_migrations(engine)

        with Session(engine) as db, patch(
            "backend.services.data_status.audit_mainforce_history_coverage",
            side_effect=RuntimeError("simulated audit failure"),
        ):
            status = database_status(db)

        audit = status["coverage"]["mainforce_history_audit"]
        self.assertEqual(audit["status"], "unavailable")
        self.assertFalse(audit["ok"])
        chip_cat = next(c for c in status["categories"] if c["key"] == "daily_chip")
        self.assertFalse(chip_cat["history_coverage_ok"])


if __name__ == "__main__":
    unittest.main()
