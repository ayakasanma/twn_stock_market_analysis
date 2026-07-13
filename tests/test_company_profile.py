from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.company_profile import company_profile_for_stock, rebuild_company_profile_cache
from backend.services.stock_profile_loader import (
    enrich_stock_profiles_from_twse_openapi,
    ensure_stock_profile_table,
    normalize_official_url,
)
from backend.services.stock_profile_web_loader import enrich_stock_profiles_from_websites, ensure_stock_profile_web_table
from backend.services.stock_theme import rebuild_stock_theme_cache


class CompanyProfileCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as conn:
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
                    INSERT INTO stock_basic VALUES
                      ('3481', '群創', '光電業', 'twse'),
                      ('9999', '測試公司', '資訊服務業', 'tpex')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache VALUES
                      ('3481', '群創', '光電業', '顯示面板', '["TGV玻璃基板"]', '2026-07-13'),
                      ('9999', '測試公司', '資訊服務業', '資訊軟體與數位服務', '["雲端服務"]', '2026-07-13')
                    """
                )
            )

    def test_every_stock_gets_profile_and_unverified_tags_remain_narrative(self):
        with Session(self.engine) as db:
            result = rebuild_company_profile_cache(db)
            fallback = company_profile_for_stock(db, "9999")
            innolux = company_profile_for_stock(db, "3481")

        self.assertEqual(result["stocks"], 2)
        self.assertEqual(fallback["source_status"], "taxonomy_fallback")
        self.assertIn("資訊軟體與數位服務", fallback["profile"]["summary"])
        self.assertEqual(fallback["themes"][0]["status"], "market_narrative_watch")
        self.assertIn("不代表", fallback["themes"][0]["note"])
        self.assertEqual(innolux["source_status"], "curated")
        self.assertTrue(any(theme["name"] == "TGV 玻璃基板" for theme in innolux["themes"]))

    def test_unchanged_theme_rebuild_preserves_timestamp_for_static_cache(self):
        with Session(self.engine) as db:
            # Use a single non-curated row whose inferred content is stable.
            db.execute(text("DELETE FROM stock_basic WHERE stock_id='3481'"))
            db.execute(text("DELETE FROM stock_theme_cache"))
            db.commit()
            rebuild_stock_theme_cache(db)
            db.execute(text("UPDATE stock_theme_cache SET updated_at='2000-01-01T00:00:00'"))
            db.commit()
            rebuild_stock_theme_cache(db)
            timestamp = db.execute(text("SELECT updated_at FROM stock_theme_cache WHERE stock_id='9999'" )).scalar()

        self.assertEqual(timestamp, "2000-01-01T00:00:00")


class OfficialProfileLoaderTests(unittest.TestCase):
    def test_bare_official_domain_is_normalized_and_placeholders_are_rejected(self):
        self.assertEqual(normalize_official_url("www.acc.com.tw"), "https://www.acc.com.tw")
        self.assertEqual(normalize_official_url("HTTP://example.com"), "HTTP://example.com")
        self.assertEqual(normalize_official_url("無"), "")

    def test_tpex_english_company_fields_are_loaded_for_website_enrichment(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, list_date TEXT)"))
            conn.execute(text("INSERT INTO stock_basic(stock_id) VALUES ('6830')"))

        responses = [
            SimpleNamespace(status_code=200, json=lambda: []),
            SimpleNamespace(status_code=200, json=lambda: []),
            SimpleNamespace(
                status_code=200,
                json=lambda: [
                    {
                        "SecuritiesCompanyCode": "6830",
                        "CompanyName": "汎銓科技股份有限公司",
                        "CompanyAbbreviation": "汎銓",
                        "Symbol": "MSSCORPS",
                        "WebAddress": "https://www.msscorps.com/",
                        "DateOfListing": "20220831",
                    }
                ],
            ),
        ]
        with Session(engine) as db, patch(
            "backend.services.stock_profile_loader.requests.get",
            side_effect=responses,
        ):
            result = enrich_stock_profiles_from_twse_openapi(db)
            row = db.execute(
                text("SELECT summary, source, official_url FROM stock_profile WHERE stock_id='6830'")
            ).fetchone()
            listing_date = db.execute(text("SELECT list_date FROM stock_basic WHERE stock_id='6830'")).scalar()

        self.assertEqual(result["sources"]["tpex_openapi"], 1)
        self.assertIn("https://www.msscorps.com/", row[0])
        self.assertEqual(row[1], "tpex_openapi")
        self.assertEqual(row[2], "https://www.msscorps.com/")
        self.assertEqual(str(listing_date), "2022-08-31")

    def test_official_url_refresh_preserves_existing_yahoo_business_summary(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        yahoo_summary = "This is a sufficiently detailed Yahoo business summary that should survive an official URL refresh."
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('6830')"))
        responses = [
            SimpleNamespace(status_code=200, json=lambda: []),
            SimpleNamespace(status_code=200, json=lambda: []),
            SimpleNamespace(
                status_code=200,
                json=lambda: [{"SecuritiesCompanyCode": "6830", "WebAddress": "https://www.msscorps.com/"}],
            ),
        ]
        with Session(engine) as db:
            ensure_stock_profile_table(db)
            db.execute(
                text(
                    "INSERT INTO stock_profile(stock_id, symbol, summary, source, updated_at) "
                    "VALUES ('6830', '6830.TW', :summary, 'yahoo', '2026-07-12')"
                ),
                {"summary": yahoo_summary},
            )
            db.commit()
            with patch("backend.services.stock_profile_loader.requests.get", side_effect=responses):
                enrich_stock_profiles_from_twse_openapi(db)
            row = db.execute(
                text("SELECT summary, source, official_url FROM stock_profile WHERE stock_id='6830'")
            ).fetchone()

        self.assertEqual(row[0], yahoo_summary)
        self.assertEqual(row[1], "yahoo")
        self.assertEqual(row[2], "https://www.msscorps.com/")

    def test_official_refresh_without_web_address_preserves_existing_url(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('6830')"))
        responses = [
            SimpleNamespace(
                status_code=200,
                json=lambda: [{"公司代號": "6830", "公司名稱": "汎銓科技股份有限公司"}],
            ),
            SimpleNamespace(status_code=200, json=lambda: []),
            SimpleNamespace(status_code=200, json=lambda: []),
        ]
        with Session(engine) as db:
            ensure_stock_profile_table(db)
            db.execute(
                text(
                    "INSERT INTO stock_profile(stock_id, official_url) "
                    "VALUES ('6830', 'https://www.msscorps.com/')"
                )
            )
            db.commit()
            with patch("backend.services.stock_profile_loader.requests.get", side_effect=responses):
                enrich_stock_profiles_from_twse_openapi(db)
            official_url = db.execute(
                text("SELECT official_url FROM stock_profile WHERE stock_id='6830'")
            ).scalar()

        self.assertEqual(official_url, "https://www.msscorps.com/")

    def test_failed_full_website_refresh_preserves_previous_metadata(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT)"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('6830')"))
            conn.execute(text("INSERT INTO stock_theme_cache VALUES ('6830', '半導體分析與驗證服務')"))
        with Session(engine) as db:
            ensure_stock_profile_table(db)
            ensure_stock_profile_web_table(db)
            db.execute(
                text(
                    "INSERT INTO stock_profile(stock_id, official_url) VALUES "
                    "('6830', 'https://www.msscorps.com/')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO stock_profile_web VALUES "
                    "('6830', 'https://www.msscorps.com/', '汎銓', '既有公司介紹', '既有公司介紹 關鍵字', '2026-07-12')"
                )
            )
            db.commit()
            with patch(
                "backend.services.stock_profile_web_loader._fetch_page_profile",
                return_value=("", "", ""),
            ):
                enrich_stock_profiles_from_websites(db, only_other_group=False, only_missing=False)
            row = db.execute(
                text("SELECT page_title, meta_desc, keywords FROM stock_profile_web WHERE stock_id='6830'")
            ).fetchone()

        self.assertEqual(tuple(row), ("汎銓", "既有公司介紹", "既有公司介紹 關鍵字"))

    def test_partial_website_refresh_preserves_existing_description(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT)"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('6830')"))
            conn.execute(text("INSERT INTO stock_theme_cache VALUES ('6830', '半導體分析與驗證服務')"))
        with Session(engine) as db:
            ensure_stock_profile_table(db)
            ensure_stock_profile_web_table(db)
            db.execute(
                text(
                    "INSERT INTO stock_profile(stock_id, official_url) "
                    "VALUES ('6830', 'https://www.msscorps.com/')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO stock_profile_web VALUES "
                    "('6830', 'https://www.msscorps.com/', '舊標題', '既有公司介紹', '既有關鍵字', '2026-07-12')"
                )
            )
            db.commit()
            with patch(
                "backend.services.stock_profile_web_loader._fetch_page_profile",
                return_value=("新標題", "", "新頁面內文"),
            ):
                enrich_stock_profiles_from_websites(db, only_other_group=False, only_missing=False)
            row = db.execute(
                text("SELECT page_title, meta_desc, keywords FROM stock_profile_web WHERE stock_id='6830'")
            ).fetchone()

        self.assertEqual(row[0], "新標題")
        self.assertEqual(row[1], "既有公司介紹")
        self.assertIn("新頁面內文", row[2])

    def test_incremental_website_refresh_prioritizes_never_attempted_stock(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE stock_theme_cache (stock_id TEXT PRIMARY KEY, precise_group TEXT)"))
            conn.execute(text("INSERT INTO stock_basic VALUES ('1111'), ('2222')"))
            conn.execute(text("INSERT INTO stock_theme_cache VALUES ('1111', '其他'), ('2222', '其他')"))
        with Session(engine) as db:
            ensure_stock_profile_table(db)
            ensure_stock_profile_web_table(db)
            db.execute(
                text(
                    "INSERT INTO stock_profile(stock_id, official_url) VALUES "
                    "('1111', 'https://example.com/old'), ('2222', 'https://example.com/new')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO stock_profile_web VALUES "
                    "('1111', 'https://example.com/old', '', '', '', '2026-07-13')"
                )
            )
            db.commit()
            with patch(
                "backend.services.stock_profile_web_loader._fetch_page_profile",
                return_value=("New", "New description", "New body"),
            ) as fetch:
                enrich_stock_profiles_from_websites(
                    db,
                    only_other_group=False,
                    only_missing=True,
                    limit=1,
                )

        fetch.assert_called_once_with("https://example.com/new")


if __name__ == "__main__":
    unittest.main()
