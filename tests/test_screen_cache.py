import unittest
from datetime import date

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.screen_cache import invalidate_dates, invalidate_range


class ScreenCacheInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        with self.engine.begin() as db:
            db.execute(
                text(
                    "CREATE TABLE screen_result_cache ("
                    "screen_type TEXT, as_of TEXT, params_hash TEXT, "
                    "payload_json TEXT, updated_at TEXT)"
                )
            )
            db.execute(
                text(
                    "INSERT INTO screen_result_cache "
                    "(screen_type, as_of, params_hash, payload_json, updated_at) "
                    "VALUES (:t, :d, :h, '[]', 'now')"
                ),
                [
                    {"t": "rising", "d": "2026-09-01", "h": "before"},
                    {"t": "rising", "d": "2026-09-02", "h": "inside-start"},
                    {"t": "rising", "d": "2026-09-03", "h": "inside-end"},
                    {"t": "rising", "d": "2026-09-04", "h": "after"},
                ],
            )

    def tearDown(self):
        self.engine.dispose()

    def test_inclusive_range_keeps_outside_dates(self):
        with Session(self.engine) as db:
            deleted = invalidate_range(db, date(2026, 9, 2), date(2026, 9, 3))
            rows = db.execute(
                text("SELECT as_of FROM screen_result_cache ORDER BY as_of")
            ).scalars().all()
        self.assertEqual(deleted, 2)
        self.assertEqual(rows, ["2026-09-01", "2026-09-04"])

    def test_inverted_range_is_noop(self):
        with Session(self.engine) as db:
            deleted = invalidate_range(db, date(2026, 9, 4), date(2026, 9, 2))
            count = db.execute(text("SELECT COUNT(*) FROM screen_result_cache")).scalar()
        self.assertEqual(deleted, 0)
        self.assertEqual(count, 4)

    def test_invalidate_dates_removes_only_exact_out_of_range_fallback_date(self):
        # A TPEx exact-date request can write the most recent prior session
        # (2026-08-31), outside the requested 2026-09-01..09-04 window.
        fallback_date = date(2026, 8, 31)
        with Session(self.engine) as db:
            db.execute(
                text(
                    "INSERT INTO screen_result_cache "
                    "(screen_type, as_of, params_hash, payload_json, updated_at) "
                    "VALUES ('rising', :date, 'tpex-fallback', '[]', 'now')"
                ),
                {"date": fallback_date.isoformat()},
            )
            deleted = invalidate_dates(db, {fallback_date})
            rows = db.execute(
                text("SELECT as_of FROM screen_result_cache ORDER BY as_of")
            ).scalars().all()
        self.assertEqual(deleted, 1)
        self.assertEqual(rows, ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"])
