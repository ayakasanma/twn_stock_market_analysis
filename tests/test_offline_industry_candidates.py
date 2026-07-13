from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.audit_offline_industry_candidates import build_candidate_audit


class OfflineIndustryCandidateAuditTests(unittest.TestCase):
    def test_output_is_candidate_only_and_never_leaks_source_prose_or_market_claims(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "aistockmap.db"
            market = root / "market.db"
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    "CREATE TABLE companies (code TEXT, market TEXT, name TEXT, PRIMARY KEY(code, market))"
                )
                connection.execute(
                    """
                    CREATE TABLE topic_companies_detail (
                      topic_id TEXT, company_code TEXT, market TEXT, role TEXT,
                      exposure TEXT, description TEXT, ai_summary TEXT,
                      market_position_level TEXT, market_position_rationale TEXT
                    )
                    """
                )
                connection.executemany(
                    "INSERT INTO companies VALUES (?, ?, ?)",
                    [("2360", "TW", "舊來源名稱"), ("9999", "TW", "來源測試公司")],
                )
                connection.executemany(
                    "INSERT INTO topic_companies_detail VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            "silicon-photonics",
                            "2360",
                            "TW",
                            "TEST_EQUIPMENT, PIC_RELIABILITY",
                            "高",
                            "機密描述 EPS 10 元、目標價 999、市占九成",
                            "預估量產並貢獻重大營收",
                            "LEADER",
                            "未附來源的市場地位理由",
                        ),
                        (
                            "semiconductor-equipment",
                            "2360",
                            "TW",
                            "AUTOMATION_TEST",
                            "中",
                            "第二段不可輸出的原文",
                            "AI 摘要不可輸出",
                            "TIER_1",
                            "不可輸出的理由",
                        ),
                        (
                            "unknown-topic",
                            "9999",
                            "TW",
                            "這不是ROLE CODE",
                            "低",
                            "不存在主檔的候選原文",
                            "目標價與 EPS",
                            "WATCH",
                            "無來源",
                        ),
                    ],
                )
                connection.commit()
            with closing(sqlite3.connect(market)) as connection:
                connection.execute("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT)")
                connection.execute("INSERT INTO stock_basic VALUES ('2360', '致茂')")
                connection.commit()

            payload = build_candidate_audit(source, market)
            rendered = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["counts"], {"candidates": 2, "matched": 1, "not_in_stock_master": 1})
        matched = next(item for item in payload["candidates"] if item["stock_id"] == "2360")
        missing = next(item for item in payload["candidates"] if item["stock_id"] == "9999")
        self.assertEqual(matched["official_name"], "致茂")
        self.assertEqual(matched["review_status"], "candidate_only")
        self.assertEqual(matched["proposed_segment_ids"], [])
        self.assertEqual(matched["first_party_sources"], [])
        self.assertEqual(matched["review_priority"], "medium")
        self.assertEqual(
            matched["source_topic_ids"],
            ["semiconductor-equipment", "silicon-photonics"],
        )
        self.assertIn("multiple_topics_require_review", matched["conflict_flags"])
        self.assertIn("source_name_differs_from_official", matched["conflict_flags"])
        self.assertEqual(missing["match_status"], "not_in_stock_master")
        self.assertEqual(missing["official_name"], "")
        self.assertIn("invalid_role_code_omitted", missing["conflict_flags"])
        self.assertIn("no_valid_role_code", missing["conflict_flags"])
        self.assertIn("not_in_stock_master", missing["conflict_flags"])
        for forbidden in (
            "機密描述",
            "EPS 10",
            "目標價 999",
            "市占九成",
            "預估量產",
            "重大營收",
            "AI 摘要",
            "市場地位理由",
            "exposure",
            "description",
            "ai_summary",
            "market_position",
        ):
            self.assertNotIn(forbidden, rendered)


if __name__ == "__main__":
    unittest.main()
