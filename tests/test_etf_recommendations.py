from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.etf_holdings_loader import etf_recommendations
from scripts.export_incremental_static import load_base_manifest, merge_manifest


class EtfRecommendationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        self.db = Session(self.engine)
        self.db.execute(
            text(
                """
                CREATE TABLE etf_basic(
                  etf_id TEXT PRIMARY KEY, name TEXT, issuer TEXT, is_active INTEGER
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                CREATE TABLE etf_holdings(
                  date TEXT, etf_id TEXT, stock_id TEXT, stock_name TEXT,
                  weight_pct REAL, shares REAL
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                CREATE TABLE kline_technical(
                  stock_id TEXT, date TEXT, open REAL, high REAL, low REAL,
                  close REAL, volume REAL
                )
                """
            )
        )
        self.db.execute(
            text("INSERT INTO etf_basic VALUES('00999A','主動台灣科技','測試',1)")
        )
        self.db.execute(
            text("INSERT INTO etf_basic VALUES('0056','元大高股息','元大',0)")
        )
        self.db.execute(
            text(
                """
                INSERT INTO etf_holdings VALUES
                  ('2026-07-15','00999A','2330','台積電',60,1000),
                  ('2026-07-15','00999A','2454','聯發科',40,1000),
                  ('2026-06-01','0056','9999','未知股',100,1000)
                """
            )
        )
        start = date(2026, 6, 25)
        for offset in range(21):
            current = start + timedelta(days=offset)
            self.db.execute(
                text(
                    """
                    INSERT INTO kline_technical
                    (stock_id,date,open,high,low,close,volume)
                    VALUES(:sid,:date,:open,:high,:low,:close,1000)
                    """
                ),
                {
                    "sid": "2330",
                    "date": current.isoformat(),
                    "open": 100 + offset,
                    "high": 102 + offset,
                    "low": 99 + offset,
                    "close": 101 + offset,
                },
            )
            self.db.execute(
                text(
                    """
                    INSERT INTO kline_technical
                    (stock_id,date,open,high,low,close,volume)
                    VALUES(:sid,:date,:open,:high,:low,:close,1000)
                    """
                ),
                {
                    "sid": "2454",
                    "date": current.isoformat(),
                    "open": 80 + offset,
                    "high": 82 + offset,
                    "low": 79 + offset,
                    "close": 81 + offset,
                },
            )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_ranking_uses_underlying_market_view_and_penalizes_stale_low_coverage(self):
        decisions = {
            "2330": {"market_view": {"stance": "bullish", "score": 55, "quality_status": "usable"}},
            "2454": {"market_view": {"stance": "bullish", "score": 35, "quality_status": "usable"}},
            "9999": {"market_view": {}},
        }
        payload = etf_recommendations(
            self.db,
            strategy_decisions=decisions,
            strategy_as_of="2026-07-15",
        )
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["market_context"]["decision_count"], 2)
        self.assertEqual(payload["items"][0]["etf_id"], "00999A")
        self.assertEqual(payload["items"][0]["theme"], "科技成長")
        self.assertEqual(payload["items"][0]["freshness"], "current")
        self.assertEqual(payload["items"][0]["bullish_weight_pct"], 100.0)
        self.assertIn(payload["items"][0]["action"], {"優先布局", "分批觀察"})
        self.assertEqual(payload["items"][1]["etf_id"], "0056")
        self.assertEqual(payload["items"][1]["action"], "資料待補")
        self.assertIn("持股揭露落後盤面", payload["items"][1]["risk_flags"][0])
        self.assertIn("不等同投資人申購資金流", payload["methodology"])


class IncrementalManifestTests(unittest.TestCase):
    def test_incremental_merge_preserves_full_assets_and_records_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            static_dir = Path(tmp)
            manifest = {
                "exported_stock_count": 1976,
                "required_stock_asset_count": 4,
                "analysis_fallback_count": 0,
                "analysis_fallback_allowed": 20,
                "urls": [
                    {"url": "/api/stocks/8358/analysis", "file": "analysis.json", "source": "computed"}
                ],
            }
            (static_dir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            loaded = load_base_manifest(static_dir, min_stock_count=1800)
            merge_manifest(
                static_dir,
                loaded,
                [
                    {
                        "url": "/api/etf/recommendations",
                        "file": "api_etf_recommendations.json",
                        "source": "computed",
                    }
                ],
                kind="etf",
                details={"as_of": "2026-07-15", "recommendation_count": 20},
            )
            updated = json.loads((static_dir / "_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["count"], 2)
            self.assertEqual(updated["urls"][0]["url"], "/api/stocks/8358/analysis")
            self.assertEqual(updated["urls"][1]["url"], "/api/etf/recommendations")
            self.assertEqual(updated["etf_patch_recommendation_count"], 20)

    def test_incremental_export_rejects_unvalidated_base_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            static_dir = Path(tmp)
            (static_dir / "_manifest.json").write_text(
                json.dumps(
                    {
                        "exported_stock_count": 10,
                        "required_stock_asset_count": 0,
                        "analysis_fallback_count": 0,
                        "urls": [],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "universe"):
                load_base_manifest(static_dir, min_stock_count=1800)


if __name__ == "__main__":
    unittest.main()
