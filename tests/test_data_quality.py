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
from backend.services.public_data_loader import _recompute_kline_indicators, _shares_to_lots, _to_float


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

    def test_indicator_recompute_excludes_zero_volume_placeholders(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                      date TEXT NOT NULL, stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume INTEGER,
                      kd_k REAL, kd_d REAL, boll_upper REAL, boll_mid REAL,
                      boll_lower REAL, ma20 REAL, ma20_slope_pct REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            valid_rows = []
            for index in range(20):
                day_offset = index if index < 10 else index + 1
                close = float(index + 1)
                valid_rows.append(
                    {
                        "date": (date(2026, 1, 1) + timedelta(days=day_offset)).isoformat(),
                        "close": close,
                    }
                )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES (:date, '2330', :close, :close, :close, :close, 100)
                    """
                ),
                valid_rows,
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES ('2026-01-11', '2330', 999, 999, 999, 999, 0)
                    """
                )
            )

        with Session(engine) as db:
            _recompute_kline_indicators(db, ["2330"])
            latest_ma20 = db.execute(
                text(
                    """
                    SELECT ma20 FROM kline_technical
                    WHERE stock_id='2330' AND volume>0
                    ORDER BY date DESC LIMIT 1
                    """
                )
            ).scalar()

        self.assertAlmostEqual(latest_ma20, 10.5)


if __name__ == "__main__":
    unittest.main()
