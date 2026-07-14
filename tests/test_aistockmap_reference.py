from __future__ import annotations

import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.aistockmap_reference import (
    load_aistockmap_reference,
    profile_and_themes,
    segment_candidates,
)
from backend.services.company_profile import company_profile_for_stock, rebuild_company_profile_cache
from backend.services.industry_taxonomy import build_stock_segment_map, segment_by_id
from backend.services.price_transmission import transmission_for_stock
from backend.services.supply_chain_intelligence import supply_chain_snapshot
from backend.services.strategy_lab import _with_theme_opportunity
from backend.services.tpex_industry_reference import classifications_for_stock, load_tpex_industry_reference
from scripts.build_aistockmap_reference import TOPIC_SEGMENT_MAP, _stable_company_summary


class AiStockMapReferenceDataTests(unittest.TestCase):
    def test_snapshot_is_complete_explicitly_unverified_and_taxonomy_safe(self):
        path = Path(__file__).resolve().parents[1] / "backend" / "data" / "aistockmap_reference.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["counts"]["topics"], 89)
        self.assertEqual(payload["counts"]["stocks"], 733)
        self.assertEqual(payload["counts"]["memberships"], 1067)
        self.assertGreaterEqual(payload["counts"]["summaries"], 630)
        self.assertEqual(payload["counts"]["quarantined_name_conflicts"], 3)
        self.assertEqual(set(payload["topics"]), set(TOPIC_SEGMENT_MAP))
        self.assertEqual(payload["policy"]["verification"], "external_reference_unverified")
        self.assertFalse(payload["policy"]["signal_eligible"])
        valid_segments = set(segment_by_id())
        self.assertTrue(
            all(
                segment_id in valid_segments
                for topic in payload["topics"].values()
                for segment_id in topic["segment_ids"]
            )
        )
        summaries = {
            stock_id: str(stock.get("summary") or "")
            for stock_id, stock in payload["stocks"].items()
            if stock.get("summary")
        }
        denylist = {
            "quarter": re.compile(r"(?<![A-Za-z0-9])Q[1-4](?!\d)", re.IGNORECASE),
            "investment_context": re.compile(
                r"EPS|ASP|FactSet|法人|法說|管理層|市場共識|市場點名|受惠|長線需求|"
                r"訂單能見度|預估|預測|預期|預計|營收|獲利|淨利|稅前|稅後|"
                r"每股|單季|年[增減]|季[增減]|YoY|MoM",
                re.IGNORECASE,
            ),
            "amount": re.compile(r"\d[\d,.\-–~～ ]{0,20}(?:億|萬)?\s*(?:美元|美金|元)"),
            "ratio": re.compile(r"\d+(?:\.\d+)?\s*[%％倍]"),
        }
        for label, pattern in denylist.items():
            offenders = [stock_id for stock_id, summary in summaries.items() if pattern.search(summary)]
            self.assertEqual(offenders, [], f"{label}: {offenders[:10]}")
        for stock_id, summary in summaries.items():
            for opening, closing in (("(", ")"), ("（", "）"), ("[", "]"), ("【", "】")):
                self.assertEqual(summary.count(opening), summary.count(closing), stock_id)
            self.assertIsNone(re.match(r"^[）)\]】,，;；:：]", summary), stock_id)
        self.assertTrue(
            all(
                not segment_by_id()[segment_id].get("is_abstract")
                for topic in payload["topics"].values()
                for segment_id in topic["segment_ids"]
            )
        )
        serialized = path.read_text(encoding="utf-8")
        for forbidden_key in ("ai_summary", "market_position_rationale", "target_price"):
            self.assertNotIn(f'"{forbidden_key}":', serialized)
        self.assertTrue(
            all(
                "summary" not in membership
                for stock in payload["stocks"].values()
                for membership in stock.get("memberships") or []
            )
        )

    def test_summary_sanitizer_keeps_business_context_but_drops_market_forecasts(self):
        summary = _stable_company_summary(
            "公司提供高速連接器與光通訊模組，服務資料中心客戶。"
            "2026 年營收預估成長 35%，目標價上看 120 元。"
            "法人估值區間 22-29.07 元、稅前淨利翻倍。"
            "管理層預計 Q3 量產，ASP 4,050 美元、年增 30%。"
            "核心能力涵蓋精密製造、訊號完整性設計與量產測試。"
        )
        self.assertIn("高速連接器", summary)
        self.assertIn("精密製造", summary)
        self.assertNotIn("2026", summary)
        self.assertNotIn("目標價", summary)
        self.assertNotIn("35%", summary)
        self.assertNotIn("29.07", summary)
        self.assertNotIn("淨利", summary)
        self.assertNotIn("Q3", summary)
        self.assertNotIn("ASP", summary)
        self.assertNotIn("美元", summary)
        self.assertEqual(_stable_company_summary("），主因急單湧現，核心產品需求暴增。"), "")

    def test_runtime_helpers_keep_reference_below_verified_signal_gate(self):
        profile, themes = profile_and_themes("1101")
        candidates = segment_candidates("1101")
        self.assertEqual(profile["status"], "external_reference_unverified")
        self.assertFalse(profile["reference_verified"])
        self.assertIn("未逐檔覆核", profile["summary"])
        self.assertEqual(themes, [])
        self.assertTrue(profile["reference_classifications"])
        self.assertTrue(candidates)
        self.assertTrue(all(candidate["confidence"] < 0.8 for candidate in candidates))

        base_view = {
            "stance": "bearish",
            "score": -10.0,
            "coverage_ratio": 0.5,
            "drivers": [],
            "missing_factors": [],
            "quality_status": "usable",
        }
        unverified_theme = [{
            "name": "離線候選題材",
            "status": "market_narrative_watch",
            "confidence": 1.0,
            "source_kind": "user_supplied_offline_snapshot",
        }]
        self.assertEqual(_with_theme_opportunity(base_view, unverified_theme), base_view)

    def test_changed_stock_name_is_quarantined_at_runtime(self):
        profile, themes = profile_and_themes("4953", "緯致")
        self.assertEqual(profile, {})
        self.assertEqual(themes, [])
        self.assertEqual(segment_candidates("4953", "緯致"), [])

    def test_tpex_hierarchy_reference_is_compact_and_signal_ineligible(self):
        payload = load_tpex_industry_reference()
        self.assertEqual(payload["counts"]["stocks"], 1745)
        self.assertEqual(payload["counts"]["memberships"], 5071)
        self.assertEqual(payload["counts"]["industries"], 410)
        self.assertFalse(payload["policy"]["signal_eligible"])
        result = classifications_for_stock("1101", "台泥")
        self.assertGreaterEqual(result["total"], 5)
        self.assertTrue(all(not row["verified"] for row in result["rows"]))
        self.assertTrue(any("水泥" in row["path_label"] for row in result["rows"]))

    def test_chart_hides_formal_signal_cards_while_external_candidate_is_selected(self):
        chart = (
            Path(__file__).resolve().parents[1] / "frontend" / "src" / "views" / "ChartAnalysis.vue"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'v-if="!activeSupplyView.reference_only && supplyChain.transmission?.length"',
            chart,
        )
        self.assertIn(
            'v-if="!activeSupplyView.reference_only && supplyChain.chokepoint"',
            chart,
        )


class AiStockMapReferenceIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        load_aistockmap_reference.cache_clear()
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE stock_basic (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, type TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE stock_theme_cache (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT,
                      precise_group TEXT, hot_tags TEXT, updated_at TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO stock_basic VALUES
                      ('1101', '台泥', '水泥工業', 'twse'),
                      ('6257', '矽格', '半導體業', 'twse')
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache VALUES
                      ('1101', '台泥', '水泥工業', '水泥工業-其他', '[]', '2026-07-13'),
                      ('6257', '矽格', '半導體業', '半導體-其他', '[]', '2026-07-13')
                    """
                )
            )

    def test_reference_profile_is_exposed_with_unverified_themes(self):
        with Session(self.engine) as db:
            result = rebuild_company_profile_cache(db)
            company = company_profile_for_stock(db, "1101")
        self.assertEqual(result["sources"]["reference"], 1)
        self.assertEqual(company["source_status"], "reference")
        self.assertIn("外部參考", company["profile"]["summary"])
        self.assertTrue(company["profile"]["reference_classifications"])
        self.assertTrue(company["profile"]["tpex_reference_classifications"])
        self.assertEqual(company["themes"], [])

    def test_reference_segments_expand_map_without_becoming_verified(self):
        with Session(self.engine) as db:
            result = build_stock_segment_map(db)
            rows = db.execute(
                text(
                    """
                    SELECT segment_id, is_primary, source, confidence, review_status, sources_json
                    FROM stock_segment_map WHERE stock_id='1101'
                    ORDER BY is_primary DESC, segment_id
                    """
                )
            ).fetchall()
            precise_group = db.execute(
                text("SELECT precise_group FROM stock_theme_cache WHERE stock_id='1101'")
            ).scalar_one()
            curated_sources = db.execute(
                text("SELECT DISTINCT source FROM stock_segment_map WHERE stock_id='6257'")
            ).scalars().all()
        self.assertEqual(result["reference_stocks"], 1)
        self.assertGreaterEqual(result["reference_rows"], 1)
        self.assertEqual(sum(int(row[1]) for row in rows), 1)
        primary = next(row for row in rows if row[1])
        self.assertEqual(primary[2], "keyword_fallback")
        self.assertEqual(precise_group, segment_by_id()[primary[0]]["name"])
        reference_rows = [row for row in rows if row[2] == "aistockmap_reference"]
        self.assertTrue(reference_rows)
        self.assertTrue(all(not row[1] for row in reference_rows))
        self.assertTrue(all(float(row[3]) < 0.8 for row in reference_rows))
        self.assertTrue(all(row[4] == "external_unverified" for row in reference_rows))
        self.assertTrue(all(row[5] == "[]" for row in reference_rows))
        self.assertEqual(curated_sources, ["curated"])

    def test_display_only_memberships_never_drive_transmission_or_active_primary(self):
        candidate = {
            "id": "green_energy_environmental",
            "name": "綠能環工",
            "is_primary": False,
            "source": "aistockmap_reference",
            "review_status": "external_unverified",
        }
        formal = {
            "id": "basic_materials",
            "name": "基礎材料",
            "is_primary": True,
            "source": "keyword_fallback",
            "review_status": "automatic_unverified",
        }
        with (
            patch("backend.services.price_transmission.get_stock_segments", return_value=[candidate, formal]),
            patch("backend.services.price_transmission.compute_transmission", return_value=[]) as compute,
            patch(
                "backend.services.price_transmission.compute_chokepoint_score",
                return_value={"status": "insufficient"},
            ),
        ):
            transmission_for_stock(None, "1301")
        passed_segments = compute.call_args.args[2]
        self.assertEqual([row["id"] for row in passed_segments], ["basic_materials"])

        theme = {
            "name": "台塑",
            "industry": "塑膠工業",
            "precise_group": "塑膠工業-其他",
            "tags": [],
        }
        raw_view = {
            "segment_id": candidate["id"],
            "stage": "中游",
            "position": candidate["name"],
            "pricing_power": "偏強",
            "pricing_power_level": "strong",
            "pricing_logic": "should not leak",
            "upstream": {"segments": [], "stocks": []},
            "peers": {"segments": [], "stocks": []},
            "downstream": {"segments": [], "stocks": []},
            "global_leaders": [{"symbol": "X"}],
            "metrics": {"signal": "bullish"},
            "events": [{"title": "event"}],
        }
        with (
            patch("backend.services.supply_chain_intelligence._theme_row", return_value=theme),
            patch("backend.services.supply_chain_intelligence.get_stock_segments", return_value=[candidate]),
            patch("backend.services.supply_chain_intelligence._build_segment_view", return_value=raw_view),
            patch(
                "backend.services.supply_chain_intelligence.transmission_for_stock",
                return_value=([], {"status": "insufficient"}),
            ),
            patch(
                "backend.services.supply_chain_intelligence.company_profile_for_stock",
                return_value={"profile": {}, "themes": [], "source_status": "taxonomy_fallback"},
            ),
        ):
            snapshot = supply_chain_snapshot(None, "1301")
        self.assertEqual(snapshot["primary_segment"]["id"], "unknown")
        self.assertEqual(snapshot["external_reference_candidate_count"], 1)
        candidate_view = snapshot["views"][candidate["id"]]
        self.assertTrue(candidate_view["reference_only"])
        self.assertFalse(candidate_view["signal_eligible"])
        self.assertEqual(candidate_view["metrics"], {})
        self.assertEqual(candidate_view["events"], [])
        self.assertEqual(candidate_view["global_leaders"], [])


if __name__ == "__main__":
    unittest.main()
