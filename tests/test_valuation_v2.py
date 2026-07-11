from __future__ import annotations

import json
import unittest
from datetime import date

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.db_migrations import run_migrations
from backend.services.valuation_engine import (
    get_valuation,
    rebuild_valuation_snapshot,
    robust_six_anchors,
    valid_price_anchors,
)
from backend.services.valuation_inputs import approved_consensus, sync_curated_valuation_inputs


class ValuationMathTests(unittest.TestCase):
    def test_robust_six_anchors_accepts_twenty_months(self):
        anchors = robust_six_anchors([10 + idx for idx in range(20)])
        self.assertIsNotNone(anchors)
        self.assertEqual(len(anchors or []), 6)
        self.assertTrue(all((anchors or [])[idx] < (anchors or [])[idx + 1] for idx in range(5)))

    def test_missing_values_never_become_zero_anchors(self):
        self.assertIsNone(robust_six_anchors([None, 0, -3, 10]))

    def test_rounded_zero_or_duplicate_price_anchors_are_rejected(self):
        self.assertFalse(valid_price_anchors([0.0, 0.0, 0.01, 0.01, 0.01, 0.01]))
        self.assertTrue(valid_price_anchors([10, 20, 30, 40, 50, 60]))


class ValuationEngineV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        run_migrations(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE stock_basic (
                      stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT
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
                      date TEXT NOT NULL, stock_id TEXT NOT NULL, close REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
            stocks = [
                {"sid": "2330", "name": "台積電", "industry": "半導體業", "group": "晶圓代工"},
                {"sid": "2465", "name": "麗臺", "industry": "電腦及週邊設備業", "group": "AI伺服器"},
                {"sid": "3363", "name": "上詮", "industry": "通信網路業", "group": "光通訊-CPO"},
            ]
            stocks.extend(
                {"sid": f"8{idx:03d}", "name": f"同業{idx}", "industry": "通信網路業", "group": "光通訊-CPO"}
                for idx in range(1, 9)
            )
            conn.execute(
                text("INSERT INTO stock_basic(stock_id,name,industry) VALUES(:sid,:name,:industry)"),
                stocks,
            )
            conn.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id,name,industry,precise_group,hot_tags,updated_at)
                    VALUES(:sid,:name,:industry,:group,'[]','2026-07-11')
                    """
                ),
                stocks,
            )
            conn.execute(
                text("INSERT INTO kline_technical(date,stock_id,close) VALUES('2026-07-10',:sid,:close)"),
                [
                    {"sid": "2330", "close": 2415},
                    {"sid": "2465", "close": 89.5},
                    {"sid": "3363", "close": 608},
                    *[{"sid": f"8{idx:03d}", "close": 40 + idx * 5} for idx in range(1, 9)],
                ],
            )
            eps_rows = []
            for sid, values in {
                "2330": [16.0, 18.0, 19.0, 22.08],
                "2465": [0.24, 0.27, -0.43, 1.15],
                "3363": [-0.20, -0.25, -0.22, -0.21],
            }.items():
                for idx, eps in enumerate(values, start=1):
                    year = 2025 if idx < 4 else 2026
                    quarter = idx + 1 if idx < 4 else 1
                    eps_rows.append(
                        {
                            "date": f"{year}-{quarter * 3:02d}-28",
                            "sid": sid,
                            "eps": eps,
                            "year": year,
                            "quarter": quarter,
                        }
                    )
            conn.execute(
                text(
                    """
                    INSERT INTO quarterly_eps(date,stock_id,eps_basic,eps_diluted,source,year,quarter,updated_at)
                    VALUES(:date,:sid,:eps,:eps,'fixture',:year,:quarter,'2026-07-11')
                    """
                ),
                eps_rows,
            )
            pe_rows = []
            for idx in range(60):
                pe_rows.append({"ym": f"{2021 + idx // 12}-{idx % 12 + 1:02d}", "sid": "2330", "pe": 15 + idx * 0.25})
            for idx in range(20):
                pe_rows.append({"ym": f"{2024 + idx // 12}-{idx % 12 + 1:02d}", "sid": "2465", "pe": 10 + idx * 0.5})
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_pe(ym,stock_id,close_avg,ttm_eps,pe,updated_at)
                    VALUES(:ym,:sid,100,5,:pe,'2026-07-11')
                    """
                ),
                pe_rows,
            )
            revenue_rows = []
            for idx in range(12):
                revenue_rows.append({"date": f"2025-{idx + 1:02d}-28", "sid": "3363", "revenue": 160_000})
                for peer_idx in range(1, 9):
                    revenue_rows.append(
                        {"date": f"2025-{idx + 1:02d}-28", "sid": f"8{peer_idx:03d}", "revenue": 80_000 + peer_idx * 5_000}
                    )
            conn.execute(
                text(
                    """
                    INSERT INTO monthly_revenue(date,stock_id,revenue,revenue_year,revenue_month,yoy_pct,updated_at)
                    VALUES(:date,:sid,:revenue,2025,1,10,'2026-07-11')
                    """
                ),
                revenue_rows,
            )
            capital_rows = [
                {"sid": "3363", "shares": 113_640_567},
                *[{"sid": f"8{idx:03d}", "shares": 100_000_000} for idx in range(1, 9)],
            ]
            conn.execute(
                text(
                    """
                    INSERT INTO stock_capital_snapshot(
                      date,stock_id,issued_common_shares,diluted_shares,source_name,source_url,updated_at
                    ) VALUES('2026-07-11',:sid,:shares,:shares,'fixture','https://example.test','2026-07-11')
                    """
                ),
                capital_rows,
            )

    def test_consensus_uses_distinct_approved_sources(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            consensus = approved_consensus(db, "2330", date(2026, 7, 11))
        self.assertIsNotNone(consensus)
        self.assertEqual(consensus["source_count"], 3)
        self.assertEqual(consensus["median_eps"], 130.72)
        self.assertTrue(consensus["is_recommended"])

    def test_regression_stocks_use_expected_valuation_path(self):
        with Session(self.engine) as db:
            result = rebuild_valuation_snapshot(db, date(2026, 7, 11))
            self.assertEqual(result["stocks"], 11)
            lite = get_valuation(db, "2465", date(2026, 7, 11))
            wave = get_valuation(db, "3363", date(2026, 7, 11))
            tsmc = get_valuation(db, "2330", date(2026, 7, 11))

        self.assertEqual(lite["snapshot"]["status"], "ok_own_pe")
        self.assertEqual(lite["primary_valuation"]["band_metric"], "pe")
        self.assertTrue(all(value > 0 for value in lite["primary_valuation"]["price_boundaries"]))

        self.assertEqual(wave["snapshot"]["status"], "ok_peer_ps")
        self.assertEqual(wave["primary_valuation"]["band_metric"], "ps")
        self.assertTrue(all(value is None for value in wave["pe_quantiles"]))
        self.assertEqual(len(wave["catalyst_scenarios"]), 1)
        self.assertIn("不影響自動推薦", wave["catalyst_scenarios"][0]["warning"])

        self.assertEqual(tsmc["snapshot"]["forecast_method"], "analyst_consensus")
        self.assertEqual(tsmc["snapshot"]["forecast_eps"], 130.72)
        self.assertIn(tsmc["snapshot"]["tier"], {"特價", "便宜"})

        for payload in (lite, wave, tsmc):
            bounds = payload["primary_valuation"]["price_boundaries"]
            self.assertTrue(all(bounds[idx] < bounds[idx + 1] for idx in range(len(bounds) - 1)))

    def test_expired_consensus_does_not_drive_recommendation(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            db.execute(
                text("UPDATE forward_eps_estimate SET published_at='2025-01-01' WHERE stock_id='2330'")
            )
            db.commit()
            self.assertIsNone(approved_consensus(db, "2330", date(2026, 7, 11)))

    def test_pending_and_small_samples_never_become_recommended(self):
        with Session(self.engine) as db:
            sync_curated_valuation_inputs(db)
            db.execute(
                text("UPDATE forward_eps_estimate SET review_status='pending' WHERE institution='兆豐國際投顧'")
            )
            db.commit()
            consensus = approved_consensus(db, "2330", date(2026, 7, 11))
        self.assertIsNotNone(consensus)
        self.assertEqual(consensus["source_count"], 2)
        self.assertFalse(consensus["is_recommended"])


if __name__ == "__main__":
    unittest.main()
