from __future__ import annotations

import unittest
from datetime import date, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.data_quality import (
    audit_and_repair_kline_data,
    is_thousand_scale_volume_outlier,
    normalize_mixed_volume_units,
)
from backend.services.public_data_loader import _shares_to_lots, _to_float


class VolumeNormalizationTests(unittest.TestCase):
    def test_official_share_volume_is_converted_at_ingestion_boundary(self):
        self.assertEqual(_shares_to_lots("2,828,168"), 2828)
        self.assertEqual(_shares_to_lots(34_681_999), 34681)
        self.assertEqual(_to_float("1,050.5"), 1050.5)

    def test_isolated_share_value_is_normalized_to_lots(self):
        neighbors = [2029, 2143, 2872, 3104, 2660, 3450]
        self.assertTrue(is_thousand_scale_volume_outlier(2_828_168, neighbors))
        rows = [{"volume": value} for value in [*neighbors, 2_828_168]]
        self.assertEqual(normalize_mixed_volume_units(rows)[-1]["volume"], 2828)

    def test_real_spike_and_consistently_high_volume_are_preserved(self):
        self.assertFalse(is_thousand_scale_volume_outlier(4607, [40, 42, 35, 50, 38, 41]))
        self.assertFalse(
            is_thousand_scale_volume_outlier(
                380_907,
                [300_000, 410_000, 250_000, 390_000, 330_000, 420_000],
            )
        )

    def test_database_audit_repairs_only_high_confidence_mismatch(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date TEXT NOT NULL,
                      stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume INTEGER,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE data_quality_audit (
                      audit_id TEXT PRIMARY KEY, run_at TEXT, check_type TEXT,
                      rows_checked INTEGER, affected_count INTEGER, fixed_count INTEGER,
                      details_json TEXT
                    )
                    """
                )
            )

        start = date(2026, 7, 1)
        volumes = [2029, 2143, 2872, 3104, 2660, 3450, 2_828_168]
        with Session(engine) as db:
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES(:date, '6187', 1000, 1050, 990, 1030, :volume)
                    """
                ),
                [
                    {"date": (start + timedelta(days=idx)).isoformat(), "volume": volume}
                    for idx, volume in enumerate(volumes)
                ],
            )
            db.commit()
            report = audit_and_repair_kline_data(db, fix=True, lookback_days=45)
            latest = db.execute(
                text("SELECT volume FROM kline_technical WHERE stock_id='6187' ORDER BY date DESC LIMIT 1")
            ).scalar()

        self.assertEqual(report["fixed_count"], 1)
        self.assertEqual(latest, 2828)


if __name__ == "__main__":
    unittest.main()
