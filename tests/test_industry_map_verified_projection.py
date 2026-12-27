from __future__ import annotations

import json
from pathlib import Path
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.company_profile import (
    company_profile_for_stock,
    ensure_company_profile_cache_table,
    rebuild_company_profile_cache,
)
from backend.services.industry_taxonomy import (
    build_stock_segment_map,
    ensure_stock_segment_map_table,
    segment_capital_flows,
    supply_chain_map_payload,
)
from backend.services.supply_chain_intelligence import (
    ensure_global_indicator_kline_table,
    supply_chain_snapshot,
)


class IndustryMapVerifiedProjectionTests(unittest.TestCase):
    def _create_base_engine(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_basic (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, type TEXT
                    )
                    """
                )
            )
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
                    CREATE TABLE kline_technical (
                      date TEXT, stock_id TEXT, close REAL, volume INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE institutional_daily (
                      date TEXT, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_snapshot (
                      date TEXT, symbol TEXT, name TEXT, price REAL, change_pct REAL,
                      currency TEXT, market_time TEXT, headlines_json TEXT, updated_at TEXT,
                      PRIMARY KEY (date, symbol)
                    )
                    """
                )
            )
        return engine

    def test_supply_chain_map_payload_projects_verified_curated_only_and_strips_unverified_metadata(self):
        engine = self._create_base_engine()
        with Session(engine) as db:
            ensure_stock_segment_map_table(db)
            ensure_company_profile_cache_table(db)

            db.execute(
                text(
                    """
                    INSERT INTO stock_basic VALUES
                      ('2330', '台積電', '半導體業', 'twse'),
                      ('5483', '中美晶', '半導體業', 'tpex'),
                      ('3014', '聯陽', '半導體業', 'twse'),
                      ('2458', '義隆', '半導體業', 'twse'),
                      ('9001', '未附來源股', '半導體業', 'twse'),
                      ('9002', '待補證據股', '半導體業', 'twse'),
                      ('9003', '低信心股', '半導體業', 'twse'),
                      ('2646', '星宇航空', '航運業', 'twse'),
                      ('2489', '瑞軒', '光電業', 'twse')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache VALUES
                      ('2330', '台積電', '半導體業', '晶圓代工', '["半導體-綜合概念"]', '2026-12-27'),
                      ('5483', '中美晶', '半導體業', '矽晶圓', '[]', '2026-12-27'),
                      ('3014', '聯陽', '半導體業', '高速介面IC', '[]', '2026-12-27'),
                      ('2458', '義隆', '半導體業', '感測與人機介面IC', '[]', '2026-12-27'),
                      ('9001', '未附來源股', '半導體業', '晶圓代工', '[]', '2026-12-27'),
                      ('9002', '待補證據股', '半導體業', '晶圓代工', '[]', '2026-12-27'),
                      ('9003', '低信心股', '半導體業', '晶圓代工', '[]', '2026-12-27'),
                      ('2646', '星宇航空', '航運業', '航運', '[]', '2026-12-27'),
                      ('2489', '瑞軒', '光電業', '光電', '[]', '2026-12-27')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_segment_map(
                      stock_id, segment_id, is_primary, source, product_role,
                      confidence, review_status, sources_json, updated_at
                    ) VALUES
                      ('2330', 'semiconductor_foundry', 1, 'curated', '先進邏輯晶圓代工龍頭', 0.98, 'verified_primary', '[{"title":"TSMC","url":"https://www.tsmc.com"}]', '2026-12-27'),
                      ('5483', 'semiconductor_foundry', 0, 'curated', '透過子公司間接持股曝險', 0.78, 'verified_secondary', '[{"title":"SAS","url":"https://www.saswafer.com"}]', '2026-12-27'),
                      ('3014', 'high_speed_interface_ic', 1, 'curated', '高速介面與 I/O 控制 IC 供應商', 0.9, 'verified_primary', '[{"title":"ITE","url":"https://www.ite.com.tw"}]', '2026-12-27'),
                      ('2458', 'sensor_hmi_ic', 1, 'curated', '筆電觸控板與觸控螢幕 IC 廠', 0.92, 'verified_primary', '[{"title":"ELAN","url":"https://www.emc.com.tw"}]', '2026-12-27'),
                      ('9001', 'semiconductor_foundry', 0, 'curated', '缺少合法來源', 0.95, 'verified_primary', '[{"title":"Bad","url":"javascript:alert(1)"}]', '2026-12-27'),
                      ('9002', 'semiconductor_foundry', 0, 'curated', '歷史未覆核列', 0.65, 'needs_primary_evidence', '[]', '2026-12-27'),
                      ('9003', 'semiconductor_foundry', 0, 'curated', '低信心列', 0.69, 'verified_secondary', '[{"title":"Low","url":"https://example.com/low"}]', '2026-12-27'),
                      ('2646', 'semiconductor_foundry', 1, 'keyword_fallback', '', 0.35, 'automatic_unverified', '[]', '2026-12-27'),
                      ('2489', 'semiconductor_foundry', 0, 'aistockmap_reference', '外部候選', 0.55, 'external_unverified', '[]', '2026-12-27')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO company_profile_cache(stock_id, profile_json, themes_json, source_status, updated_at)
                    VALUES
                      (:sid1, :p1, :t1, 'curated', '2026-12-27'),
                      (:sid2, :p2, :t2, 'reference', '2026-12-27'),
                      (:sid3, :p3, :t3, 'taxonomy_fallback', '2026-12-27')
                    """
                ),
                {
                    "sid1": "2330",
                    "p1": json.dumps(
                        {
                            "positioning": "全球先進邏輯晶圓代工領導廠商",
                            "summary": "專注先進邏輯與特殊製程晶圓代工服務。",
                            "products": ["晶圓代工", "先進封裝"],
                            "sources": [{"title": "TSMC IR", "url": "https://investor.tsmc.com"}],
                            "external_reference_summary": "【外部參考，未逐檔覆核】AI 摘要",
                            "external_reference_notice": "未逐檔覆核",
                            "external_reference_classifications": [{"name": "AI 晶片", "exposure": "高"}],
                            "tpex_reference_classifications": [{"code": "1001", "path_label": "半導體業"}],
                            "tpex_reference_total": 1,
                        },
                        ensure_ascii=False,
                    ),
                    "t1": json.dumps(
                        [
                            {
                                "name": "CoWoS 先進封裝",
                                "status": "confirmed_product_exposure",
                                "note": "年報揭露先進封裝擴產。",
                                "sources": [{"title": "TSMC IR", "url": "https://investor.tsmc.com"}],
                            },
                            {
                                "name": "半導體-綜合概念",
                                "status": "market_narrative_watch",
                                "note": "市場題材觀察標籤",
                                "sources": [],
                            },
                            {
                                "name": "離線外部題材",
                                "status": "confirmed_product_exposure",
                                "source_kind": "user_supplied_offline_snapshot",
                                "sources": [{"title": "x", "url": "https://example.com"}],
                            },
                        ],
                        ensure_ascii=False,
                    ),
                    "sid2": "3014",
                    "p2": json.dumps(
                        {
                            "positioning": "產業定位待覆核",
                            "summary": "【外部參考，未逐檔覆核】聯陽提供高速介面 IC。",
                            "products": ["AI 參考標籤"],
                            "status": "external_reference_unverified",
                            "reference_summary": "聯陽提供高速介面 IC。",
                            "reference_notice": "未逐檔覆核",
                            "reference_classifications": [{"name": "高速傳輸", "exposure": "高"}],
                            "tpex_reference_classifications": [{"code": "2001", "path_label": "IC 設計"}],
                            "sources": [],
                        },
                        ensure_ascii=False,
                    ),
                    "t2": "[]",
                    "sid3": "2458",
                    "p3": json.dumps(
                        {
                            "positioning": "業務定位待補",
                            "summary": "義隆（2458）目前依公開市場資料歸屬於「觸控IC」；未覆核題材不視為已實現營收。",
                            "products": ["交易所分類"],
                            "sources": [],
                        },
                        ensure_ascii=False,
                    ),
                    "t3": "[]",
                },
            )
            # Add market K-line/institutional data for both 2330 (>=0.8) and 5483 (0.78)
            # to verify signal/capital-flow gate stays strictly >= 0.8.
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-12-26', '2330', 1000, 1000),
                      ('2026-12-26', '5483', 200, 5000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO institutional_daily VALUES
                      ('2026-12-26', '2330', 'Foreign_Investor', 20000, 10000),
                      ('2026-12-26', '5483', 'Foreign_Investor', 900000, 0)
                    """
                )
            )
            db.commit()

            payload = supply_chain_map_payload(db)
            flows = segment_capital_flows(db, days=5)
            cached_tsmc = company_profile_for_stock(db, "2330")

        segments = {seg["id"]: seg for seg in payload["segments"]}
        foundry = segments["semiconductor_foundry"]
        self.assertEqual([item["stock_id"] for item in foundry["stocks"]], ["2330", "5483"])
        self.assertEqual(foundry["display_stock_count"], 2)
        self.assertEqual(foundry["stock_count"], 2)
        # DB diagnostic counters remain intact for governance & audit compatibility.
        self.assertEqual(foundry["mapped_stock_count"], 7)
        self.assertEqual(foundry["curated_stock_count"], 5)
        self.assertEqual(foundry["verified_stock_count"], 2)  # 2330 + 9001 pass SQL non-empty sources_json & >=0.8
        self.assertEqual(foundry["candidate_stock_count"], 2)  # 2646 + 2489
        self.assertEqual(foundry["evidence_coverage"], {"verified": 2, "total": 2, "ratio": 1.0})

        # Signal/capital-flow gate remains strictly >= 0.8: 5483 (0.78) is displayed on map
        # but excluded from segment_capital_flows().
        self.assertEqual(flows["semiconductor_foundry"]["stock_count_with_data"], 1)
        self.assertAlmostEqual(flows["semiconductor_foundry"]["institutional_net_million"], 10.0)

        tsmc = next(item for item in foundry["stocks"] if item["stock_id"] == "2330")
        self.assertEqual(tsmc["profile"]["summary"], "專注先進邏輯與特殊製程晶圓代工服務。")
        self.assertEqual(tsmc["profile"]["positioning"], "全球先進邏輯晶圓代工領導廠商")
        self.assertFalse(
            any(
                key.startswith(("external_reference_", "tpex_reference_", "reference_"))
                for key in tsmc["profile"]
            )
        )
        self.assertEqual([theme["name"] for theme in tsmc["themes"]], ["CoWoS 先進封裝"])

        # Underlying company_profile_cache is NEVER mutated by map projection.
        self.assertIn("external_reference_summary", cached_tsmc["profile"])
        self.assertIn("tpex_reference_classifications", cached_tsmc["profile"])

        # Reference & taxonomy_fallback summaries never leak unverified copy onto the Industry Map.
        ite = segments["high_speed_interface_ic"]["stocks"][0]
        self.assertEqual(ite["stock_id"], "3014")
        self.assertEqual(ite["profile"]["summary"], "高速介面與 I/O 控制 IC 供應商")
        self.assertEqual(ite["profile"]["positioning"], "高速介面與 I/O 控制 IC 供應商")
        self.assertEqual(ite["profile"]["products"], [])
        self.assertFalse(any(key.startswith(("external_reference_", "tpex_reference_", "reference_")) for key in ite["profile"]))

        elan = segments["sensor_hmi_ic"]["stocks"][0]
        self.assertEqual(elan["stock_id"], "2458")
        self.assertEqual(elan["profile"]["summary"], "筆電觸控板與觸控螢幕 IC 廠")
        self.assertEqual(elan["profile"]["positioning"], "筆電觸控板與觸控螢幕 IC 廠")
        self.assertEqual(elan["profile"]["products"], [])

        serialized = json.dumps(
            [stock for seg in payload["segments"] for stock in seg["stocks"]],
            ensure_ascii=False,
        )
        for forbidden in ("外部參考", "未逐檔覆核", "未覆核", "待覆核", "待補證據", "外部候選", "market_narrative_watch"):
            self.assertNotIn(forbidden, serialized)

    def test_db_isolation_and_per_stock_supply_chain_snapshot_remain_intact(self):
        engine = self._create_base_engine()
        with Session(engine) as db:
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic VALUES
                      ('1101', '台泥', '水泥工業', 'twse'),
                      ('6257', '矽格', '半導體業', 'twse')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache VALUES
                      ('1101', '台泥', '水泥工業', '水泥工業-其他', '["碳權"]', '2026-12-27'),
                      ('6257', '矽格', '半導體業', '半導體-其他', '["封測"]', '2026-12-27')
                    """
                )
            )
            ensure_global_indicator_kline_table(db)
            db.commit()

            build_stock_segment_map(db)
            rebuild_company_profile_cache(db)
            map_payload = supply_chain_map_payload(db)

            # 1101 is non-curated: MUST NOT appear in Industry Map projected stocks,
            # yet MUST remain intact in stock_segment_map, company_profile_cache, and /analysis snapshot.
            projected_by_id = {
                stock["stock_id"]: stock
                for seg in map_payload["segments"]
                for stock in seg["stocks"]
            }
            self.assertNotIn("1101", projected_by_id)
            self.assertIn("6257", projected_by_id)
            self.assertFalse(
                any(
                    key.startswith(("external_reference_", "tpex_reference_", "reference_"))
                    for key in projected_by_id["6257"]["profile"]
                )
            )
            self.assertFalse(
                any(theme.get("status") == "market_narrative_watch" for theme in projected_by_id["6257"]["themes"])
            )

            db_sources_1101 = {
                str(row[0])
                for row in db.execute(
                    text("SELECT source FROM stock_segment_map WHERE stock_id='1101'")
                ).fetchall()
            }
            self.assertIn("keyword_fallback", db_sources_1101)
            self.assertIn("aistockmap_reference", db_sources_1101)

            profile_1101 = company_profile_for_stock(db, "1101")
            self.assertEqual(profile_1101["source_status"], "reference")
            self.assertIn("外部參考", profile_1101["profile"]["summary"])
            self.assertTrue(profile_1101["profile"].get("tpex_reference_classifications"))

            snapshot_1101 = supply_chain_snapshot(db, "1101")
            self.assertEqual(snapshot_1101["profile_source_status"], "reference")
            self.assertGreaterEqual(snapshot_1101["external_reference_candidate_count"], 1)

            snapshot_6257 = supply_chain_snapshot(db, "6257")
            self.assertEqual(snapshot_6257["profile_source_status"], "curated")
            self.assertTrue(snapshot_6257["company_profile"].get("tpex_reference_classifications"))

    def test_industry_map_frontend_removes_all_review_and_candidate_copy(self):
        root = Path(__file__).resolve().parents[1]
        industry_map_vue = (root / "frontend" / "src" / "views" / "IndustryMap.vue").read_text(encoding="utf-8")
        flow_graph_vue = (root / "frontend" / "src" / "components" / "IndustryFlowGraph.vue").read_text(encoding="utf-8")
        home_vue = (root / "frontend" / "src" / "views" / "Home.vue").read_text(encoding="utf-8")

        forbidden_terms = (
            "覆核",
            "待補證據",
            "外部候選",
            "候選",
            "瓶頸待證",
            "業務定位待補",
            "尚待補充第一方證據",
            "external_reference_summary",
            "external_reference_classifications",
            "tpex_reference_classifications",
        )
        for term in forbidden_terms:
            self.assertNotIn(term, industry_map_vue, f"IndustryMap.vue still contains {term!r}")
            self.assertNotIn(term, flow_graph_vue, f"IndustryFlowGraph.vue still contains {term!r}")

        self.assertIn('verification_service: "分析／驗證服務"', industry_map_vue)
        self.assertIn("!segmentIndex.value[id].is_abstract", industry_map_vue)
        self.assertNotIn("經覆核環節", home_vue)
        self.assertIn("同一家公司可屬多個產業環節", home_vue)


if __name__ == "__main__":
    unittest.main()
