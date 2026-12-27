from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.industry_taxonomy import (
    alias_to_segment_id,
    audit_industry_taxonomy,
    build_stock_segment_map,
    industry_topics,
    load_industry_chain,
    load_stock_segments,
    normalized_relations,
    segment_capital_flows,
    segment_by_id,
)
from backend.services.industry_sources import automation_source_allowed, is_forbidden_automation_source
from backend.services.price_transmission import (
    _leader_trend_summary,
    compute_chokepoint_score,
    compute_transmission,
    latest_segment_signal,
    refresh_segment_signals,
)
from backend.services.supply_chain_intelligence import SupplyChainExportCache, classify_trend
from backend.services.stock_theme import secondary_refine_theme_cache


class TaxonomyLoadingTests(unittest.TestCase):
    def test_export_cache_reads_shared_segment_data_once(self):
        cache = SupplyChainExportCache()
        with (
            patch(
                "backend.services.supply_chain_intelligence.get_segment_stocks",
                return_value=[{"stock_id": "2330"}],
            ) as peers,
            patch(
                "backend.services.supply_chain_intelligence._latest_leaders",
                return_value=[{"symbol": "TSM"}],
            ) as leaders,
            patch(
                "backend.services.supply_chain_intelligence.latest_segment_observation",
                return_value={"date": "2026-07-14"},
            ) as metrics,
            patch(
                "backend.services.supply_chain_intelligence.latest_industry_events",
                return_value=[{"event_id": "one"}],
            ) as events,
        ):
            first = cache.segment_common(object(), "semiconductor_foundry")
            second = cache.segment_common(object(), "semiconductor_foundry")

        self.assertIs(first, second)
        peers.assert_called_once()
        leaders.assert_called_once()
        metrics.assert_called_once()
        events.assert_called_once()

    def test_industry_chain_has_segments(self):
        chain = load_industry_chain()
        segments = chain.get("segments") or []
        self.assertGreaterEqual(len(segments), 40)
        sample = segment_by_id().get("mlcc")
        self.assertIsNotNone(sample)
        self.assertIn("upstream", sample)
        self.assertIn("leaders", sample)
        for segment_id in (
            "iii_v_optical_epitaxy",
            "optical_active_components",
            "silicon_photonics_pic",
            "optical_engine_packaging",
        ):
            self.assertIn(segment_id, segment_by_id())

    def test_alias_mapping_contains_mlcc(self):
        mapping = alias_to_segment_id()
        self.assertEqual(mapping.get("MLCC"), "mlcc")
        self.assertEqual(mapping.get("被動元件-MLCC"), "mlcc")
        self.assertEqual(mapping.get("CPO測試"), "silicon_photonics_test_metrology")
        self.assertEqual(mapping.get("金融保險"), "financial_services")

    def test_stock_segments_file_exists(self):
        path = Path(__file__).resolve().parents[1] / "backend" / "data" / "stock_segments.json"
        self.assertTrue(path.exists())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(payload.get("stocks") or {}), 150)

    def test_v2_topics_relations_and_pricing_levels_are_valid(self):
        self.assertGreaterEqual(len(industry_topics()), 5)
        relations = normalized_relations()
        self.assertGreaterEqual(len(relations), 170)
        segment_ids = set(segment_by_id())
        self.assertTrue(all(row["source"] in segment_ids and row["target"] in segment_ids for row in relations))
        self.assertTrue(all(row["source"] != row["target"] for row in relations))
        self.assertTrue(all(seg.get("pricing_power_level") in {"strong", "medium", "weak"} for seg in segment_by_id().values()))
        relation_pairs = {(row["source"], row["target"]) for row in relations}
        required_cpo_pairs = {
            ("silicon_photonics_pic", "cpo_optical"),
            ("iii_v_optical_epitaxy", "compound_semiconductor_foundry"),
            ("optical_active_components", "optical_transceiver"),
            ("optical_active_components", "cpo_optical"),
            ("semiconductor_fabless", "silicon_photonics_pic"),
            ("semiconductor_osat", "optical_engine_packaging"),
            ("cpo_optical", "networking_equipment"),
            ("cpo_optical", "ai_accelerator"),
        }
        self.assertTrue(required_cpo_pairs.issubset(relation_pairs))
        evidenced_edge = next(
            row
            for row in relations
            if row["source"] == "iii_v_optical_epitaxy"
            and row["target"] == "optical_active_components"
        )
        self.assertEqual(evidenced_edge["confidence"], 0.95)
        self.assertEqual(evidenced_edge["review_status"], "curated_primary_evidence")

    def test_high_impact_bottleneck_profiles_are_calibrated_and_sourced(self):
        segments = segment_by_id()
        required = {
            "semiconductor_foundry", "semiconductor_equipment", "advanced_packaging",
            "abf_substrate", "dram", "nand_flash", "glass_fiber", "ccl",
            "hdi_pcb", "optical_transceiver", "cpo_optical", "networking_ic",
        }
        factor_ids = {"supplier_concentration", "qualification_barrier", "capacity_expansion_lead_time", "substitution_difficulty"}
        for segment_id in required:
            segment = segments[segment_id]
            self.assertEqual(set(segment.get("bottleneck_factors") or {}), factor_ids)
            self.assertTrue(segment.get("bottleneck_evidence"), segment_id)
            self.assertTrue(all(source.get("url") for source in segment["bottleneck_evidence"]))
            self.assertEqual(segment.get("bottleneck_method"), "structural_bottleneck_ordinal_v1")

    def test_taxonomy_audit_reports_bottleneck_coverage(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_segment_map (
                      stock_id TEXT, segment_id TEXT, source TEXT, confidence REAL,
                      review_status TEXT, sources_json TEXT
                    )
                    """
                )
            )
        with Session(engine) as db:
            result = audit_industry_taxonomy(db)
        coverage = result["bottleneck_coverage"]
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(coverage["eligible_segments"], 69)
        self.assertGreaterEqual(coverage["calibrated_segments"], 39)
        self.assertGreaterEqual(coverage["evidenced_segments"], 25)
        self.assertGreaterEqual(coverage["fully_evidenced_segments"], 15)
        self.assertIn("mlcc", coverage["missing_factor_segment_ids"])
        self.assertIn("supplier_concentration", coverage["missing_factor_evidence"]["semiconductor_osat"])

    def test_known_multi_segment_examples_remain_curated(self):
        stocks = load_stock_segments().get("stocks") or {}
        self.assertEqual([row["id"] for row in stocks["1303"]["segments"]], ["ccl", "glass_fiber", "resin_materials"])
        self.assertEqual([row["id"] for row in stocks["2327"]["segments"]], ["mlcc", "chip_resistor"])
        self.assertEqual(stocks["2330"]["segments"][0]["id"], "semiconductor_foundry")
        self.assertEqual(stocks["2379"]["segments"][0]["id"], "networking_ic")
        self.assertEqual(stocks["3163"]["segments"][0]["id"], "fiber_optic_components")
        self.assertEqual(stocks["3228"]["segments"][0]["id"], "mcu_embedded_ic")
        self.assertEqual(stocks["3558"]["segments"][0]["id"], "networking_equipment")
        self.assertEqual(stocks["8086"]["segments"][0]["id"], "compound_semiconductor_foundry")
        self.assertEqual(stocks["6217"]["segments"][0]["id"], "connector")
        self.assertEqual(stocks["8210"]["segments"][0]["id"], "server_chassis")
        self.assertEqual(stocks["2059"]["segments"][0]["id"], "server_chassis")
        self.assertEqual(stocks["2397"]["segments"][0]["id"], "industrial_pc")
        self.assertEqual([row["id"] for row in stocks["2413"]["segments"]], ["inductor", "power_supply"])
        self.assertEqual(stocks["6139"]["segments"][0]["id"], "cleanroom_facility_engineering")
        self.assertEqual(stocks["6277"]["segments"][0]["id"], "kvm_datacenter_management")
        self.assertTrue(all(stocks[stock_id].get("profile") for stock_id in ("2059", "2397", "2413", "3023", "6139", "6217", "6277", "8210")))
        self.assertEqual(
            [row["id"] for row in stocks["3481"]["segments"]],
            ["display_panel", "advanced_packaging", "glass_substrate_packaging"],
        )
        self.assertTrue(stocks["3163"]["segments"][0].get("sources"))
        self.assertTrue(stocks["3481"].get("themes"))
        self.assertNotIn("4904", stocks)
        self.assertEqual(stocks["2455"]["segments"][0]["id"], "iii_v_optical_epitaxy")
        self.assertEqual(
            [row["id"] for row in stocks["6442"]["segments"]],
            ["fiber_optic_components", "optical_active_components", "cpo_optical"],
        )
        self.assertEqual([row["id"] for row in stocks["3374"]["segments"]], ["advanced_packaging", "semiconductor_osat"])
        self.assertEqual([row["id"] for row in stocks["3044"]["segments"]], ["pcb", "hdi_pcb"])
        self.assertNotIn("emi_shielding", [row["id"] for row in stocks["3044"]["segments"]])
        self.assertEqual(stocks["3535"]["segments"][0]["id"], "inspection_metrology_equipment")
        self.assertEqual(stocks["2302"]["segments"][0]["id"], "discrete_power_semiconductor")
        self.assertEqual(stocks["2342"]["segments"][0]["id"], "power_semiconductor_foundry")
        self.assertEqual(stocks["3105"]["segments"][0]["id"], "compound_semiconductor_foundry")
        self.assertEqual(stocks["6789"]["segments"][0]["id"], "image_sensor_wafer_services")
        self.assertEqual(stocks["6937"]["segments"][0]["id"], "semiconductor_equipment")
        self.assertTrue(all(stocks[stock_id]["segments"][0]["id"] == "asic_design_service" for stock_id in ("3035", "3443", "3661")))
        self.assertTrue(all(stocks[stock_id]["segments"][0]["id"] == "display_driver_ic" for stock_id in ("3034", "3592", "8016")))
        self.assertFalse(any(row["id"] == "semiconductor_fabless" for stock in stocks.values() for row in stock.get("segments", [])))
        camera_stocks = {stock_id for stock_id, stock in stocks.items() if any(row["id"] == "camera_optics" for row in stock.get("segments", []))}
        self.assertEqual(camera_stocks, {"3008", "3406"})

    def test_cpo_test_and_analysis_profiles_are_primary_sourced(self):
        stocks = load_stock_segments().get("stocks") or {}
        expected = {
            "2360": ("semiconductor_equipment", "silicon_photonics_test_metrology"),
            "3289": ("semiconductor_analysis_verification", "silicon_photonics_test_metrology"),
            "3587": ("semiconductor_analysis_verification", "silicon_photonics_test_metrology"),
            "3711": ("semiconductor_osat", "advanced_packaging", "cpo_optical", "silicon_photonics_test_metrology"),
            "6223": ("semiconductor_equipment", "silicon_photonics_test_metrology"),
            "6515": ("semiconductor_equipment", "silicon_photonics_test_metrology"),
            "6830": ("semiconductor_analysis_verification", "silicon_photonics_test_metrology"),
        }
        for stock_id, segment_ids in expected.items():
            stock = stocks[stock_id]
            self.assertEqual(tuple(row["id"] for row in stock["segments"]), segment_ids)
            self.assertEqual(sum(bool(row.get("is_primary")) for row in stock["segments"]), 1)
            self.assertTrue(stock.get("profile", {}).get("sources"), stock_id)
            for segment in stock["segments"]:
                self.assertGreaterEqual(segment.get("confidence", 0), 0.8, stock_id)
                self.assertTrue(str(segment.get("review_status") or "").startswith("verified"), stock_id)
                self.assertTrue(segment.get("product_role"), stock_id)
                self.assertTrue(segment.get("sources"), stock_id)

        foci = stocks["3363"]
        self.assertEqual([row["id"] for row in foci["segments"]], ["fiber_optic_components", "cpo_optical"])
        self.assertEqual(foci["themes"][0]["status"], "qualification_and_ramp_watch")
        self.assertEqual(foci["segments"][1]["review_status"], "verified_theme_not_revenue")
        self.assertGreaterEqual(foci["segments"][1]["confidence"], 0.8)

        confirmed_theme_stocks = ("2360", "3289", "3587", "3711", "6223", "6515", "6830")
        self.assertTrue(
            all(stocks[stock_id]["themes"][0]["status"] == "confirmed_product_exposure" for stock_id in confirmed_theme_stocks)
        )

        detailed_optics = {
            "3081": ("iii_v_optical_epitaxy",),
            "3234": ("optical_active_components", "optical_transceiver", "optical_engine_packaging"),
            "3265": ("semiconductor_osat", "optical_engine_packaging"),
            "3450": ("semiconductor_osat", "optical_transceiver", "optical_engine_packaging"),
            "4971": ("iii_v_optical_epitaxy", "cpo_optical"),
            "4977": ("optical_transceiver", "cpo_optical"),
            "4991": ("compound_semiconductor_foundry", "optical_active_components"),
            "6257": ("semiconductor_osat", "silicon_photonics_test_metrology"),
            "6442": ("fiber_optic_components", "optical_active_components", "cpo_optical"),
            "6451": ("optical_transceiver", "optical_engine_packaging"),
            "6588": ("fiber_optic_components", "cpo_optical"),
            "6715": ("connector", "optical_transceiver"),
        }
        for stock_id, expected_segments in detailed_optics.items():
            stock = stocks[stock_id]
            self.assertEqual(tuple(row["id"] for row in stock["segments"]), expected_segments, stock_id)
            self.assertEqual(sum(bool(row.get("is_primary")) for row in stock["segments"]), 1, stock_id)
            self.assertTrue(stock.get("profile", {}).get("sources"), stock_id)
            for segment in stock["segments"]:
                self.assertGreaterEqual(float(segment.get("confidence") or 0), 0.7, stock_id)
                self.assertTrue(segment.get("sources"), stock_id)
        self.assertNotIn("optical_transceiver", [row["id"] for row in stocks["6257"]["segments"]])
        self.assertEqual(stocks["4977"]["segments"][1]["review_status"], "verified_theme_not_revenue")
        pcl_urls = [
            str(source.get("url") or "").lower()
            for source in (
                stocks["4977"]["profile"].get("sources", [])
                + [s for seg in stocks["4977"]["segments"] for s in seg.get("sources", [])]
            )
        ]
        self.assertTrue(any("pcltech.com" in url for url in pcl_urls))
        self.assertFalse(any("centera-photonics.com" in url for url in pcl_urls))

    def test_all_curated_stocks_are_verified_primary_sourced_and_sanitized(self):
        stocks = load_stock_segments().get("stocks") or {}
        segments = segment_by_id()
        non_abstract = {seg_id for seg_id, seg in segments.items() if not seg.get("is_abstract")}
        forbidden_domains = ("aistockmap.com", "ic.tpex.org.tw", "statementdog.com", "centera-photonics.com")
        forbidden_review_terms = ("未覆核", "待覆核", "待補", "外部參考", "暫定", "未逐檔")
        lower_conf_exceptions = {("5483", "silicon_wafer"), ("6588", "cpo_optical")}

        self.assertNotIn("1101", stocks)
        self.assertNotIn("4904", stocks)
        self.assertNotIn("2428", stocks)
        self.assertNotIn("6281", stocks)
        self.assertEqual(list(stocks.keys()), sorted(stocks.keys()))

        covered_segments: set[str] = set()
        for stock_id, stock in stocks.items():
            profile = stock.get("profile") or {}
            self.assertTrue(profile.get("positioning"), stock_id)
            self.assertTrue(profile.get("summary"), stock_id)
            products = profile.get("products") or []
            self.assertTrue(3 <= len(products) <= 5, stock_id)
            profile_sources = profile.get("sources") or []
            self.assertTrue(any(str(s.get("url") or "").startswith("https://") for s in profile_sources), stock_id)
            for term in forbidden_review_terms:
                self.assertNotIn(term, str(profile.get("positioning") or ""), stock_id)
                self.assertNotIn(term, str(profile.get("summary") or ""), stock_id)

            stock_segments = stock.get("segments") or []
            self.assertTrue(stock_segments, stock_id)
            self.assertEqual(sum(bool(row.get("is_primary")) for row in stock_segments), 1, stock_id)
            for seg in stock_segments:
                seg_id = str(seg.get("id") or "")
                self.assertIn(seg_id, non_abstract, (stock_id, seg_id))
                covered_segments.add(seg_id)
                self.assertTrue(str(seg.get("review_status") or "").startswith("verified"), (stock_id, seg_id))
                role = str(seg.get("product_role") or "")
                self.assertTrue(role, (stock_id, seg_id))
                for term in forbidden_review_terms:
                    self.assertNotIn(term, role, (stock_id, seg_id))
                conf = float(seg.get("confidence") or 0)
                if (stock_id, seg_id) in lower_conf_exceptions:
                    self.assertGreaterEqual(conf, 0.7, (stock_id, seg_id))
                else:
                    self.assertGreaterEqual(conf, 0.8, (stock_id, seg_id))
                seg_sources = seg.get("sources") or []
                self.assertTrue(any(str(s.get("url") or "").startswith("https://") for s in seg_sources), (stock_id, seg_id))
                for src in profile_sources + seg_sources:
                    url = str(src.get("url") or "").lower()
                    self.assertFalse(any(domain in url for domain in forbidden_domains), (stock_id, url))

        for topic in industry_topics():
            topic_segs = {
                seg_id
                for seg_id, seg in segments.items()
                if not seg.get("is_abstract") and topic["id"] in (seg.get("topic_ids") or [])
            }
            self.assertTrue(topic_segs & covered_segments, topic["id"])

    def test_high_impact_legacy_mappings_have_traceable_sources(self):
        stocks = load_stock_segments().get("stocks") or {}
        expected = {
            "2303": ["semiconductor_foundry"],
            "2308": ["power_supply"],
            "2317": ["server_odm"],
            "2327": ["mlcc", "chip_resistor"],
            "2330": ["semiconductor_foundry", "advanced_packaging"],
            "2408": ["dram"],
            "3044": ["pcb", "hdi_pcb"],
            "4958": ["pcb", "hdi_pcb"],
        }
        for stock_id, segment_ids in expected.items():
            stock = stocks[stock_id]
            self.assertEqual([row["id"] for row in stock["segments"]], segment_ids)
            self.assertTrue(stock.get("profile", {}).get("sources"), stock_id)
            for segment in stock["segments"]:
                self.assertEqual(segment.get("review_status"), "verified_primary", stock_id)
                self.assertGreaterEqual(segment.get("confidence", 0), 0.95, stock_id)
                self.assertTrue(segment.get("product_role"), stock_id)
                self.assertTrue(segment.get("sources"), stock_id)

    def test_reference_dataset_reconciliation_is_primary_sourced(self):
        stocks = load_stock_segments().get("stocks") or {}
        expected = {
            "1303": {"glass_fiber"},
            "1802": {"glass_fiber"},
            "1815": {"glass_fiber"},
            "2351": {"wire_bonding"},
            "3016": {"silicon_wafer"},
            "3189": {"abf_substrate", "bt_substrate"},
            "3532": {"silicon_wafer"},
            "5285": {"wire_bonding"},
            "5340": {"glass_fiber"},
            "5475": {"glass_fiber"},
            "6182": {"silicon_wafer"},
            "6488": {"silicon_wafer"},
            "6548": {"wire_bonding"},
            "8046": {"abf_substrate", "bt_substrate"},
        }
        forbidden_reference_domains = ("aistockmap.com", "ic.tpex.org.tw", "statementdog.com")
        for stock_id, segment_ids in expected.items():
            stock = stocks[stock_id]
            self.assertTrue(stock.get("profile", {}).get("sources"), stock_id)
            matched = [row for row in stock["segments"] if row["id"] in segment_ids]
            self.assertEqual({row["id"] for row in matched}, segment_ids, stock_id)
            for segment in matched:
                self.assertEqual(segment.get("review_status"), "verified_primary", stock_id)
                self.assertGreaterEqual(segment.get("confidence", 0), 0.9, stock_id)
                self.assertTrue(segment.get("product_role"), stock_id)
                self.assertTrue(segment.get("sources"), stock_id)
                urls = [str(source.get("url") or "").lower() for source in segment["sources"]]
                self.assertFalse(any(domain in url for domain in forbidden_reference_domains for url in urls), stock_id)

        holding = stocks["5483"]
        self.assertEqual(holding.get("profile", {}).get("status"), "holding_exposure_only")
        self.assertEqual(holding["segments"][0].get("review_status"), "verified_secondary")
        self.assertLess(holding["segments"][0].get("confidence", 1), 0.8)

    def test_automation_source_policy_blocks_reference_sites(self):
        self.assertTrue(is_forbidden_automation_source("https://statementdog.com/taiex"))
        self.assertTrue(is_forbidden_automation_source("https://ic.tpex.org.tw/introduce.php"))
        self.assertTrue(is_forbidden_automation_source("https://aistockmap.com/"))
        self.assertFalse(automation_source_allowed("https://statementdog.com/taiex"))
        self.assertTrue(automation_source_allowed("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"))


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
            self.assertTrue(row.get("path"))
            self.assertIn("confidence", row)

    def test_chokepoint_score_bounded(self):
        with Session(self.engine) as db:
            score = compute_chokepoint_score(db, ["advanced_packaging"])
        self.assertGreaterEqual(score["score"], 0)
        self.assertLessEqual(score["score"], 100)
        self.assertTrue(score["evidence"])
        self.assertTrue(score["sources"])
        self.assertEqual(score["method"], "structural_bottleneck_ordinal_v1")
        self.assertEqual(score["evidence_coverage"], 1.0)
        self.assertEqual(score["supported_factor_count"], 4)


class TaxonomyBuildTests(unittest.TestCase):
    def test_generic_optical_page_text_does_not_create_transceiver_mapping(self):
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
                    CREATE TABLE stock_profile_web (
                      stock_id TEXT PRIMARY KEY, meta_desc TEXT, keywords TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache VALUES
                      ('1597', '直得', '電機機械', '電機機械-其他', '[]', '2026-07-13'),
                      ('6209', '今國光', '光電業', '光電-其他', '[]', '2026-07-13'),
                      ('4979', '華星光', '通信網路業', '通信網路-其他', '[]', '2026-07-13')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_profile_web VALUES
                      ('1597', '精密線性滑軌與自動化元件', 'footer optical solutions'),
                      ('6209', '光學鏡頭與相機模組 optical lens', 'generic optical navigation'),
                      ('4979', '800G 光通訊 optical transceiver modules', 'products')
                    """
                )
            )
        with Session(engine) as db:
            secondary_refine_theme_cache(db)
            groups = dict(
                db.execute(text("SELECT stock_id, precise_group FROM stock_theme_cache")).fetchall()
            )
            build_stock_segment_map(db)
            mapped_rows = db.execute(
                text(
                    """
                    SELECT stock_id, segment_id, source, is_primary
                    FROM stock_segment_map
                    """
                )
            ).mappings().all()

        self.assertNotEqual(groups["1597"], "光通訊")
        self.assertEqual(groups["6209"], "光學鏡頭/模組")
        self.assertEqual(groups["4979"], "光通訊")
        mapped = {
            stock_id: [row for row in mapped_rows if row["stock_id"] == stock_id]
            for stock_id in ("1597", "6209", "4979")
        }
        self.assertNotIn("optical_transceiver", {row["segment_id"] for row in mapped["1597"]})
        self.assertNotIn("optical_transceiver", {row["segment_id"] for row in mapped["6209"]})
        self.assertTrue(
            any(
                row["segment_id"] == "optical_transceiver"
                and row["source"] == "curated"
                and row["is_primary"] == 1
                for row in mapped["4979"]
            )
        )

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
                    VALUES
                      ('2327', '國巨', '電子零組件業', '被動元件-MLCC', '[]', '2026-07-10'),
                      ('4904', '遠傳', '通信網路業', '網通設備', '[]', '2026-07-10')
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
            excluded = db.execute(
                text("SELECT COUNT(*) FROM stock_segment_map WHERE stock_id='4904'")
            ).scalar()
            self.assertEqual(excluded, 0)

    def test_unchanged_primary_segment_does_not_churn_theme_timestamp(self):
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
                    VALUES ('2327', '國巨', '電子零組件業', '被動元件-MLCC', '[]', '2026-07-10')
                    """
                )
            )
        with Session(engine) as db:
            build_stock_segment_map(db)
            db.execute(
                text("UPDATE stock_theme_cache SET updated_at='2000-01-01T00:00:00' WHERE stock_id='2327'")
            )
            db.commit()
            build_stock_segment_map(db)
            timestamp = db.execute(
                text("SELECT updated_at FROM stock_theme_cache WHERE stock_id='2327'")
            ).scalar()

        self.assertEqual(timestamp, "2000-01-01T00:00:00")


class SegmentCapitalFlowTests(unittest.TestCase):
    def test_five_day_flow_uses_shares_and_lot_turnover_units(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_segment_map (stock_id TEXT, segment_id TEXT, source TEXT, confidence REAL, review_status TEXT, sources_json TEXT)"))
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
            conn.execute(text("INSERT INTO stock_segment_map VALUES ('3163', 'fiber_optic_components', 'curated', 0.95, 'verified_primary', '[{\"url\":\"https://example.com\"}]')"))
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-07-10', '3163', 100, 1000),
                      ('2026-07-09', '3163', 90, 2000)
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO institutional_daily VALUES
                      ('2026-07-10', '3163', 'Foreign_Investor', 120000, 20000),
                      ('2026-07-09', '3163', 'Investment_Trust', 10000, 60000)
                    """
                )
            )
        with Session(engine) as db:
            result = segment_capital_flows(db, days=5)["fiber_optic_components"]
        self.assertEqual(result["as_of"], "2026-07-10")
        self.assertEqual(result["days"], 2)
        self.assertAlmostEqual(result["institutional_net_million"], 5.5)
        self.assertAlmostEqual(result["turnover_million"], 280.0)
        self.assertEqual(result["stock_count_with_data"], 1)

    def test_contiguous_share_volume_run_is_normalized_from_history(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_segment_map (stock_id TEXT, segment_id TEXT, source TEXT, confidence REAL, review_status TEXT, sources_json TEXT)"))
            conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume INTEGER)"))
            conn.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER)"))
            conn.execute(text("INSERT INTO stock_segment_map VALUES ('2408', 'dram', 'curated', 0.95, 'verified_primary', '[{\"url\":\"https://example.com\"}]')"))
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical VALUES
                      ('2026-07-01', '2408', 100, 1000),
                      ('2026-07-02', '2408', 100, 1100),
                      ('2026-07-03', '2408', 100, 900),
                      ('2026-07-04', '2408', 100, 1050),
                      ('2026-07-05', '2408', 100, 950),
                      ('2026-07-06', '2408', 100, 1000000),
                      ('2026-07-07', '2408', 100, 1100000),
                      ('2026-07-08', '2408', 100, 900000)
                    """
                )
            )
        with Session(engine) as db:
            result = segment_capital_flows(db, days=3)["dram"]
        self.assertAlmostEqual(result["turnover_million"], 300.0)
        self.assertEqual(result["flow_intensity_pct"], 0.0)


class SegmentSignalTests(unittest.TestCase):
    def test_overseas_leader_join_uses_unambiguous_columns(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE global_indicator_kline (
                      symbol TEXT, date TEXT, trend TEXT,
                      PRIMARY KEY(symbol, date)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO global_indicator_kline VALUES
                      ('tsm', '2026-07-10', 'strong_up'),
                      ('005930.ks', '2026-07-10', 'up')
                    """
                )
            )
        with Session(engine) as db:
            self.assertEqual(_leader_trend_summary(db, "semiconductor_foundry"), "bullish")

    def test_database_signal_combines_capital_momentum_revenue_and_leader(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_segment_map (stock_id TEXT, segment_id TEXT, source TEXT, confidence REAL, review_status TEXT, sources_json TEXT)"))
            conn.execute(text("CREATE TABLE kline_technical (date TEXT, stock_id TEXT, close REAL, volume INTEGER)"))
            conn.execute(text("CREATE TABLE institutional_daily (date TEXT, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER)"))
            conn.execute(
                text(
                    """
                    CREATE TABLE segment_metrics (
                      segment_id TEXT, date TEXT, revenue_yoy_median REAL, revenue_yoy_accel REAL,
                      tw_momentum_20d REAL, leader_trend_summary TEXT, updated_at TEXT,
                      PRIMARY KEY(segment_id, date)
                    )
                    """
                )
            )
            conn.execute(text("INSERT INTO stock_segment_map VALUES ('2383', 'ccl', 'curated', 0.95, 'verified_primary', '[{\"url\":\"https://example.com\"}]')"))
            for day in range(1, 6):
                conn.execute(
                    text("INSERT INTO kline_technical VALUES (:date, '2383', 100, 1000)"),
                    {"date": f"2026-07-0{day}"},
                )
                conn.execute(
                    text("INSERT INTO institutional_daily VALUES (:date, '2383', 'Foreign_Investor', 12000, 2000)"),
                    {"date": f"2026-07-0{day}"},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO segment_metrics VALUES
                      ('ccl', '2026-07-05', 30, 10, 12, 'bullish', '2026-07-05')
                    """
                )
            )
        with Session(engine) as db:
            result = refresh_segment_signals(db, snapshot_date="2026-07-05")
            signal = latest_segment_signal(db, "ccl")
        self.assertGreaterEqual(result["signals_upserted"], 70)
        self.assertEqual(signal["direction"], "bullish")
        self.assertIn("capital_inflow", signal["types"])
        self.assertGreater(signal["score"], 18)
        self.assertGreaterEqual(len(signal["drivers"]), 4)


if __name__ == "__main__":
    unittest.main()
