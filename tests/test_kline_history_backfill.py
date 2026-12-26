from __future__ import annotations

from datetime import date, timedelta
import unittest
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.database import Base
from backend.services.data_loader import load_kline
from scripts.backfill_kline_history import (
    _session_coverage_is_complete,
    backfill_batch,
    ensure_history_audit_table,
    select_candidates,
)


class FinMindKlineUnitTests(unittest.TestCase):
    def test_finmind_share_volume_is_persisted_as_board_lots(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)

        class FakeApi:
            def taiwan_stock_daily(self, **_kwargs):
                return pd.DataFrame(
                    [
                        {
                            "date": "2026-07-10",
                            "stock_id": "2330",
                            "open": 100,
                            "max": 105,
                            "min": 99,
                            "close": 104,
                            "Trading_Volume": 1_234_000,
                        }
                    ]
                )

        with Session(engine) as db, patch(
            "backend.services.data_loader.get_finmind_api",
            return_value=FakeApi(),
        ):
            self.assertEqual(load_kline(db, "2330", date(2026, 7, 10), date(2026, 7, 10)), 1)
            volume = db.execute(text("SELECT volume FROM kline_technical WHERE stock_id='2330'" )).scalar()

        self.assertEqual(volume, 1234)

    def test_finmind_placeholder_is_retained_but_excluded_from_indicators(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)

        rows = []
        for index in range(20):
            day = index + 1 if index < 10 else index + 2
            close = float(index + 1)
            rows.append(
                {
                    "date": f"2026-01-{day:02d}",
                    "stock_id": "2330",
                    "open": close,
                    "max": close,
                    "min": close,
                    "close": close,
                    "Trading_Volume": 100_000,
                }
            )
        rows.append(
            {
                "date": "2026-01-11",
                "stock_id": "2330",
                "open": 999,
                "max": 999,
                "min": 999,
                "close": 999,
                "Trading_Volume": 0,
            }
        )

        class FakeApi:
            def taiwan_stock_daily(self, **_kwargs):
                return pd.DataFrame(rows)

        with Session(engine) as db:
            load_kline(
                db,
                "2330",
                date(2026, 1, 1),
                date(2026, 1, 21),
                api=FakeApi(),
            )
            latest_ma20 = db.execute(
                text("SELECT ma20 FROM kline_technical WHERE stock_id='2330' AND volume>0 ORDER BY date DESC LIMIT 1")
            ).scalar()
            placeholder = db.execute(
                text("SELECT volume, ma20 FROM kline_technical WHERE stock_id='2330' AND date='2026-01-11'")
            ).fetchone()

        self.assertAlmostEqual(latest_ma20, 10.5)
        self.assertEqual(placeholder[0], 0)
        self.assertIsNone(placeholder[1])


class ProgressiveKlineCandidateTests(unittest.TestCase):
    @staticmethod
    def _candidate_engine():
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      stock_id TEXT, date TEXT, open REAL, high REAL, low REAL,
                      close REAL, volume INTEGER
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_basic VALUES ('1111'), ('2222')"))
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('1111', '2026-07-10', 10, 11, 9, 10, 100),
                      ('2222', '2026-07-10', 20, 21, 19, 20, 100)
                    """
                )
            )
        return engine

    def test_completed_recent_listing_does_not_starve_rotation(self):
        engine = self._candidate_engine()
        with Session(engine) as db:
            ensure_history_audit_table(db)
            db.execute(
                text(
                    """
                    INSERT INTO kline_history_backfill VALUES
                      ('1111', 'finmind_taiwan_stock_price', '2016-01-01', '2026-07-10', 1, 1,
                       'recent_listing_complete', '2026-07-13')
                    """
                )
            )
            db.commit()
            candidates = select_candidates(db, limit=10, target_bars=2520)

        self.assertEqual(candidates, ["2222"])

    def test_unattempted_stock_is_selected_before_failed_retry(self):
        engine = self._candidate_engine()
        with Session(engine) as db:
            ensure_history_audit_table(db)
            db.execute(
                text(
                    """
                    INSERT INTO kline_history_backfill VALUES
                      ('1111', 'finmind_taiwan_stock_price', '2016-01-01', '2026-07-10', 1, 1,
                       'failed', '2026-07-13')
                    """
                )
            )
            db.commit()
            candidates = select_candidates(db, limit=1, target_bars=2520)

        self.assertEqual(candidates, ["2222"])

    def test_unattempted_stocks_prioritize_larger_history_opportunity(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE stock_basic "
                    "(stock_id TEXT PRIMARY KEY, list_date TEXT)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      stock_id TEXT, date TEXT, open REAL, high REAL, low REAL,
                      close REAL, volume INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic VALUES
                      ('1111', '2025-01-02'),
                      ('2222', '2000-01-02'),
                      ('3333', NULL)
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('1111', '2025-01-02', 10, 11, 9, 10, 100),
                      ('2222', '2000-01-02', 20, 21, 19, 20, 100),
                      ('3333', '1998-01-02', 30, 31, 29, 30, 100)
                    """
                )
            )

        with Session(engine) as db:
            candidates = select_candidates(db, limit=3, target_bars=2520)

        self.assertEqual(candidates, ["3333", "2222", "1111"])

    def test_retry_order_remains_oldest_attempt_first(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE stock_basic "
                    "(stock_id TEXT PRIMARY KEY, list_date TEXT)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      stock_id TEXT, date TEXT, open REAL, high REAL, low REAL,
                      close REAL, volume INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic VALUES
                      ('1111', '1990-01-02'),
                      ('2222', '2025-01-02')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('1111', '1990-01-02', 10, 11, 9, 10, 100),
                      ('2222', '2025-01-02', 20, 21, 19, 20, 100)
                    """
                )
            )

        with Session(engine) as db:
            ensure_history_audit_table(db)
            db.execute(
                text(
                    """
                    INSERT INTO kline_history_backfill VALUES
                      ('1111', 'finmind_taiwan_stock_price', '2016-01-01', '2026-07-10', 1, 1,
                       'failed', '2026-07-13'),
                      ('2222', 'finmind_taiwan_stock_price', '2016-01-01', '2026-07-10', 1, 1,
                       'failed', '2026-07-01')
                    """
                )
            )
            db.commit()
            candidates = select_candidates(db, limit=2, target_bars=2520)

        self.assertEqual(candidates, ["2222", "1111"])


class KlineHistoryCompletenessTests(unittest.TestCase):
    @staticmethod
    def _backfill_engine(*, list_date: date):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, list_date, type)
                    VALUES ('1111', 'Target', :list_date, 'twse'),
                           ('9999', 'Calendar peer', '2000-01-01', 'twse')
                    """
                ),
                {"list_date": list_date.isoformat()},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-07-10', '9999', 10, 11, 9, 10, 100)
                    """
                )
            )
        # The second symbol supplies a tiny market-calendar fixture only; keep
        # it out of the candidate rotation so each test exercises 1111.
        with Session(engine) as db:
            ensure_history_audit_table(db)
            db.execute(
                text(
                    """
                    INSERT INTO kline_history_backfill VALUES
                      ('9999', 'finmind_taiwan_stock_price', '2016-01-01', '2026-07-10', 1, 1,
                       'recent_listing_complete', '2026-07-13')
                    """
                )
            )
            db.commit()
        return engine

    def test_extremely_sparse_recent_listing_response_stays_partial(self):
        engine = self._backfill_engine(list_date=date(2024, 1, 2))

        def sparse_load(db, stock_id, _start, end, *, api=None):
            self.assertEqual(stock_id, "1111")
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2024-01-02', :sid, 10, 11, 9, 10, 100),
                           (:end, :sid, 12, 13, 11, 12, 100)
                    """
                ),
                {"sid": stock_id, "end": end.isoformat() if isinstance(end, date) else str(end)},
            )
            db.commit()
            return 2

        with Session(engine) as db, patch(
            "scripts.backfill_kline_history.get_finmind_api",
            return_value=object(),
        ), patch(
            "scripts.backfill_kline_history.load_kline",
            side_effect=sparse_load,
        ), patch(
            "scripts.backfill_kline_history._recompute_kline_indicators",
        ):
            result = backfill_batch(db, limit=1, target_bars=2520, years=10)
            audit_status = db.execute(
                text("SELECT status FROM kline_history_backfill WHERE stock_id='1111'")
            ).scalar()

        self.assertEqual(result["items"][0]["status"], "partial_retry")
        self.assertEqual(audit_status, "partial_retry")

    def test_dense_recent_listing_can_complete_below_target_bars(self):
        listing_date = date(2026, 6, 1)
        engine = self._backfill_engine(list_date=listing_date)

        def dense_load(db, stock_id, _start, end, *, api=None):
            rows = []
            current = listing_date
            while current <= end:
                if current.weekday() < 5:
                    rows.append(
                        {
                            "date": current.isoformat(),
                            "sid": stock_id,
                            "open": 10.0,
                            "high": 11.0,
                            "low": 9.0,
                            "close": 10.0,
                            "volume": 100,
                        }
                    )
                current += timedelta(days=1)
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES (:date, :sid, :open, :high, :low, :close, :volume)
                    """
                ),
                rows,
            )
            db.commit()
            return len(rows)

        with Session(engine) as db, patch(
            "scripts.backfill_kline_history.get_finmind_api",
            return_value=object(),
        ), patch(
            "scripts.backfill_kline_history.load_kline",
            side_effect=dense_load,
        ), patch(
            "scripts.backfill_kline_history._recompute_kline_indicators",
        ):
            result = backfill_batch(db, limit=1, target_bars=2520, years=10)

        self.assertEqual(result["items"][0]["status"], "recent_listing_complete")

    def test_long_sparse_range_does_not_count_as_complete(self):
        self.assertFalse(
            _session_coverage_is_complete(
                valid_rows=1280,
                start_date=date(2016, 7, 13),
                end_date=date(2026, 7, 10),
                market_sessions=[],
            )
        )

    def test_short_broad_market_closure_uses_actual_sessions(self):
        # The broad-market calendar, not raw weekdays, is authoritative for a
        # short closure such as Lunar New Year.
        sessions = [date(2026, 2, 13), date(2026, 2, 23)]
        self.assertTrue(
            _session_coverage_is_complete(
                valid_rows=2,
                start_date=sessions[0],
                end_date=sessions[-1],
                market_sessions=sessions,
            )
        )

if __name__ == "__main__":
    unittest.main()
