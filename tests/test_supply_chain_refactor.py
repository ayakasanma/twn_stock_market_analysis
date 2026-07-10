from __future__ import annotations

import json
import unittest
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.industry_taxonomy import (
    alias_to_segment_id,
    build_stock_segment_map,
    load_industry_chain,
    segment_by_id,
)
from backend.services.price_transmission import (
    compute_chokepoint_score,
    compute_transmission,
)
from backend.services.supply_chain_intelligence import classify_trend


class TaxonomyLoadingTests(unittest.TestCase):
    def test_industry_chain_has_segments(self):
        chain = load_industry_chain()
        segments = chain.get("segments") or []
        self.assertGreaterEqual(len(segments), 40)
        sample = segment_by_id().get("mlcc")
        self.assertIsNotNone(sample)
        self.assertIn("upstream", sample)
        self.assertIn("leaders", sample)

    def test_alias_mapping_contains_mlcc(self):
        mapping = alias_to_segment_id()
        self.assertEqual(mapping.get("MLCC"), "mlcc")
        self.assertEqual(mapping.get("被動元件-MLCC"), "mlcc")

    def test_stock_segments_file_exists(self):
        path = Path(__file__).resolve().parents[1] / "backend" / "data" / "stock_segments.json"
        self.assertTrue(path.exists())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(payload.get("stocks") or {}), 300)


class TrendClassificationTests(unittest.TestCase):
    def test_strong_up_trend(self):
        closes = [100 + i * 0.8 for i in range(80)]
        result = classify_trend(closes)
        self.assertIn(result["trend"], {"up", "strong_up"})
        self.assertIsNotNone(result["ret_20d"])
        self.assertGreater(result["ret_20d"], 0)

    def test_strong_down_trend(self):
        closes = [200 - i * 1.2 for i in range(80)]
        result = classify_trend(closes)
        self.assertIn(result["trend"], {"down", "strong_down", "neutral"})
        self.assertLess(result["ret_20d"], 0)

    def test_neutral_on_short_series(self):
        result = classify_trend([100, 101, 102, 103, 104])
        self.assertEqual(result["trend"], "neutral")


class TransmissionRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_segment_map (
                      stock_id TEXT, segment_id TEXT, is_primary INTEGER, source TEXT, updated_at TEXT,
                      PRIMARY KEY(stock_id, segment_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE segment_metrics (
                      segment_id TEXT, date TEXT,
                      revenue_yoy_median REAL, revenue_yoy_accel REAL,
                      tw_momentum_20d REAL, leader_trend_summary TEXT, updated_at TEXT,
                      PRIMARY KEY(segment_id, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE segment_news_signal (
                      segment_id TEXT, date TEXT, hit_count INTEGER, headlines_json TEXT, updated_at TEXT,
                      PRIMARY KEY(segment_id, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_kline (
                      symbol TEXT, date TEXT, close REAL, volume REAL,
                      ret_5d REAL, ret_20d REAL, ret_60d REAL,
                      ma20 REAL, ma60 REAL, drawdown_60d REAL,
                      consecutive_down_weeks INTEGER, trend TEXT, updated_at TEXT,
                      PRIMARY KEY(symbol, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO segment_metrics(segment_id, date, revenue_yoy_median, revenue_yoy_accel,
                      tw_momentum_20d, leader_trend_summary, updated_at)
                    VALUES('copper_foil', '2026-07-10', 18.0, 6.0, 12.0, 'bullish', '2026-07-10')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO segment_news_signal(segment_id, date, hit_count, headlines_json, updated_at)
                    VALUES('copper_foil', '2026-07-10', 2, '[{"title":"銅箔 漲價"}]', '2026-07-10')
                    """
                )
            )

    def test_cost_pressure_with_evidence(self):
        segments = [
            {
                "id": "ccl",
                "name": "CCL銅箔基板",
                "is_primary": True,
                "pricing_power": "規模驅動",
            }
        ]
        with Session(self.engine) as db:
            results = compute_transmission(db, "2383", segments)
        types = {r["type"] for r in results}
        self.assertTrue(types & {"cost_pressure", "pass_through"})
        for row in results:
            self.assertTrue(row.get("evidence"))

    def test_chokepoint_score_bounded(self):
        with Session(self.engine) as db:
            score = compute_chokepoint_score(db, ["copper_foil", "ccl"])
        self.assertGreaterEqual(score["score"], 0)
        self.assertLessEqual(score["score"], 100)
        self.assertTrue(score["evidence"])


class TaxonomyBuildTests(unittest.TestCase):
    def test_build_stock_segment_map_from_curated(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_theme_cache (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT,
                      precise_group TEXT, hot_tags TEXT, updated_at TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
                    VALUES('2327', '國巨', '電子零組件業', '被動元件-MLCC', '[]', '2026-07-10')
                    """
                )
            )
        with Session(engine) as db:
            result = build_stock_segment_map(db)
            self.assertTrue(result["ok"])
            row = db.execute(
                text("SELECT segment_id, is_primary, source FROM stock_segment_map WHERE stock_id='2327'")
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertIn(str(row[0]), {"mlcc", "chip_resistor"})


if __name__ == "__main__":
    unittest.main()
