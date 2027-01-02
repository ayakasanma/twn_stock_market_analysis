from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.db_migrations import ensure_etf_tables
from backend.services.etf_holdings_loader import (
    ETF_MASTER_MIN_ROWS,
    _etf_theme,
    _parse_etf_issuer,
    _scoped_etf_ids,
    build_stock_etf_exposure,
    classify_holding_freshness,
    daily_etf_changes,
    empty_etf_exposure_payload,
    etf_holdings_diff,
    etf_overview,
    etf_recommendations,
    etf_top_holdings_ranking,
    fetch_moneydj_holdings,
    load_etf_holdings,
    load_etf_list,
    stock_etf_exposure,
    stock_etf_reverse_lookup,
    stock_flow_ranking,
)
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


class EtfBackendAccuracyTests(unittest.TestCase):
    def _make_full_db(self) -> tuple[Any, Session]:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            ensure_etf_tables(conn)
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical(
                      date TEXT NOT NULL, stock_id TEXT NOT NULL,
                      open REAL, high REAL, low REAL, close REAL, volume REAL,
                      PRIMARY KEY(date, stock_id)
                    )
                    """
                )
            )
        return engine, Session(engine)

    def _insert_kline_series(
        self,
        db: Session,
        stock_id: str,
        dates: list[str],
        closes: list[float],
    ) -> None:
        db.execute(
            text(
                """
                INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                VALUES(:d, :sid, :c, :c, :c, :c, 1000)
                """
            ),
            [{"d": d, "sid": stock_id, "c": c} for d, c in zip(dates, closes)],
        )

    def test_score_breakdown_exact_math_and_bearish_penalty(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00981A', '主動統一科技', '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00982A', '主動重倉測試', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000)
                    """
                )
            )
            # 00981A: top10_weight = 65% -> diversification = 100 - (65-55)*1.5 = 85.0
            # (10 holdings of 6.5% + 10 holdings of 3.5% = 100%)
            holdings_981 = []
            for idx in range(10):
                holdings_981.append(("2026-07-15", "00981A", f"23{idx:02d}", f"S{idx}", 6.5, 1000))
            for idx in range(10, 20):
                holdings_981.append(("2026-07-15", "00981A", f"23{idx:02d}", f"S{idx}", 3.5, 1000))
            # 00982A: top10_weight = 100% -> diversification clamps to floor 35.0
            holdings_982 = [("2026-07-15", "00982A", "2300", "S0", 100.0, 1000)]
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES(:d, :eid, :sid, :sname, :w, :sh)
                    """
                ),
                [
                    {"d": d, "eid": eid, "sid": sid, "sname": sn, "w": w, "sh": sh}
                    for d, eid, sid, sn, w, sh in (holdings_981 + holdings_982)
                ],
            )
            dates = [(date(2026, 6, 25) + timedelta(days=i)).isoformat() for i in range(21)]
            # +10% return on 2300..2319 (100 -> 110)
            for idx in range(20):
                self._insert_kline_series(
                    db,
                    f"23{idx:02d}",
                    dates,
                    [100.0 + i * 0.5 for i in range(21)],
                )
            db.commit()

            # Bullish market context: all 20 stocks score +40 bullish -> market_score = +40 (penalty 0.0)
            bull_decisions = {
                f"23{idx:02d}": {"market_view": {"stance": "bullish", "score": 40.0, "quality_status": "usable"}}
                for idx in range(20)
            }
            bull_payload = etf_recommendations(db, strategy_decisions=bull_decisions)
            bull_by_id = {item["etf_id"]: item for item in bull_payload["items"]}
            bd981 = bull_by_id["00981A"]["score_breakdown"]
            bd982 = bull_by_id["00982A"]["score_breakdown"]

            # Verify exact component math for 00981A:
            # view = 50 + 40*0.5 = 70.0 (w=0.35)
            # momentum = 50 + 10*3.0 = 80.0 (w=0.25)
            # breadth = 100.0 (w=0.15)
            # diversification = 85.0 (w=0.15)
            # freshness = 100.0 (w=0.10, lag=0, current)
            # total = 70*0.35 + 80*0.25 + 100*0.15 + 85*0.15 + 100*0.10 = 24.5+20+15+12.75+10 = 82.25 -> 82.2 (round half to even)
            self.assertEqual(bd981["view"], {"score": 70.0, "weight": 0.35, "raw": 40.0, "available": True})
            self.assertEqual(bd981["momentum"], {"score": 80.0, "weight": 0.25, "raw": 10.0, "available": True})
            self.assertEqual(bd981["breadth"], {"score": 100.0, "weight": 0.15, "raw": 100.0, "available": True})
            self.assertEqual(bd981["diversification"], {"score": 85.0, "weight": 0.15, "raw": 65.0, "available": True})
            self.assertEqual(
                bd981["freshness"],
                {"score": 100.0, "weight": 0.10, "lag_sessions": 0, "status": "current", "available": True},
            )
            self.assertEqual(bd981["bearish_penalty"], 0.0)
            self.assertEqual(bd981["total"], bull_by_id["00981A"]["score"])
            self.assertEqual(bd982["diversification"]["score"], 35.0)
            self.assertEqual(bd982["diversification"]["raw"], 100.0)

            # Bearish market context: add 100 extra bearish decisions so market_score <= -12 while 2300..2319 stay +40
            bear_decisions = dict(bull_decisions)
            for extra in range(100):
                bear_decisions[f"9{extra:03d}"] = {
                    "market_view": {"stance": "bearish", "score": -50.0, "quality_status": "usable"}
                }
            bear_payload = etf_recommendations(db, strategy_decisions=bear_decisions)
            bear_981 = {item["etf_id"]: item for item in bear_payload["items"]}["00981A"]
            self.assertEqual(bear_981["score_breakdown"]["bearish_penalty"], 4.0)
            self.assertAlmostEqual(
                bear_981["score"],
                round(bull_by_id["00981A"]["score"] - 4.0, 1),
                places=1,
            )
            self.assertEqual(bear_981["score_breakdown"]["total"], bear_981["score"])
        finally:
            db.close()
            engine.dispose()

    def test_zero_coverage_returns_none_and_accurate_reasons(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES(
                      '00988A', '主動覆蓋不足', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES('2026-07-15', '00988A', '9999', '無資料股', 100.0, 1000)
                    """
                )
            )
            # Market has valid K-line on 2026-07-15 for an unrelated stock, none for 9999
            self._insert_kline_series(db, "2330", ["2026-07-15"], [1000.0])
            db.commit()

            payload = etf_recommendations(db, strategy_decisions={})
            item = payload["items"][0]
            self.assertIsNone(item["bullish_weight_pct"])
            self.assertIsNone(item["weighted_view_score"])
            self.assertIsNone(item["weighted_return_20d_pct"])
            self.assertEqual(item["strategy_coverage_pct"], 0.0)
            self.assertEqual(item["momentum_coverage_pct"], 0.0)
            bd = item["score_breakdown"]
            self.assertEqual(bd["view"], {"score": 50.0, "weight": 0.35, "raw": None, "available": False})
            self.assertEqual(bd["momentum"], {"score": 50.0, "weight": 0.25, "raw": None, "available": False})
            self.assertEqual(bd["breadth"], {"score": 0.0, "weight": 0.15, "raw": None, "available": False})
            self.assertIn("策略覆蓋不足", item["reasons"][0])
            self.assertIn("覆蓋不足", item["reasons"][1])
            self.assertNotIn("0%", item["reasons"][0])
            self.assertNotIn("+0.0%", item["reasons"][1])
            self.assertNotIn("近 20 日動能為負", item["risk_flags"])
            # Strict finite JSON check
            self.assertIsInstance(json.dumps(payload, allow_nan=False), str)
        finally:
            db.close()
            engine.dispose()

    def test_limit_default_200_and_uncapped_modes(self):
        engine, db = self._make_full_db()
        try:
            # 25 active + 30 passive = 55 tracked ETFs (exceeds old default limit=50!)
            basic_rows = []
            holding_rows = []
            for idx in range(25):
                eid = f"009{idx:02d}A"
                basic_rows.append(
                    {
                        "eid": eid,
                        "name": f"主動測試{idx}",
                        "issuer": "測試",
                        "ft": "國內成分證券指數股票型基金（主動式）",
                        "act": 1,
                        "dom": 1,
                        "u": 1_000_000 + idx,
                    }
                )
                holding_rows.append({"d": "2026-07-15", "eid": eid, "sid": "2330", "sn": "台積電", "w": 50.0, "sh": 1000})
            for idx in range(30):
                eid = f"005{idx:02d}"
                basic_rows.append(
                    {
                        "eid": eid,
                        "name": f"被動測試{idx}",
                        "issuer": "測試",
                        "ft": "國內成分證券指數股票型基金",
                        "act": 0,
                        "dom": 1,
                        "u": 5_000_000 - idx * 1000,
                    }
                )
                holding_rows.append({"d": "2026-07-15", "eid": eid, "sid": "2330", "sn": "台積電", "w": 50.0, "sh": 1000})
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES(:eid, :name, :issuer, :ft, :act, :dom, :u)
                    """
                ),
                basic_rows,
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES(:d, :eid, :sid, :sn, :w, :sh)
                    """
                ),
                holding_rows,
            )
            self._insert_kline_series(db, "2330", ["2026-07-15"], [1000.0])
            db.commit()

            default_res = etf_recommendations(db)
            self.assertEqual(default_res["count"], 55)
            self.assertEqual([it["rank"] for it in default_res["items"]], list(range(1, 56)))

            uncapped_zero = etf_recommendations(db, limit=0)
            self.assertEqual(uncapped_zero["count"], 55)

            uncapped_none = etf_recommendations(db, limit=None)
            self.assertEqual(uncapped_none["count"], 55)

            capped_ten = etf_recommendations(db, limit=10)
            self.assertEqual(capped_ten["count"], 10)
            self.assertEqual([it["rank"] for it in capped_ten["items"]], list(range(1, 11)))
        finally:
            db.close()
            engine.dispose()

    def test_trading_session_freshness_across_taiwan_holidays_and_pit_isolation(self):
        engine, db = self._make_full_db()
        try:
            # Pre-LNY (2026-02-11, 02-12, 02-13) + 10-calendar-day holiday + post-LNY (02-23, 02-24, 02-25)
            session_list = [
                "2026-02-11",
                "2026-02-12",
                "2026-02-13",
                "2026-02-23",
                "2026-02-24",
                "2026-02-25",
            ]
            self._insert_kline_series(db, "2330", session_list, [100.0 + i for i in range(len(session_list))])
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00901A', '當日揭露', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00902A', '節前一日', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00903A', '節前二日', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00904A', '節前三日', '測試', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-02-23', '00901A', '2330', '台積電', 50, 1000),
                      ('2026-02-13', '00902A', '2330', '台積電', 50, 1000),
                      ('2026-02-12', '00903A', '2330', '台積電', 50, 1000),
                      ('2026-02-11', '00904A', '2330', '台積電', 50, 1000)
                    """
                )
            )
            db.commit()

            # PIT as_of=2026-02-23 ignores 2026-02-24 and 2026-02-25!
            res = etf_recommendations(db, as_of="2026-02-23")
            by_id = {item["etf_id"]: item for item in res["items"]}
            self.assertEqual(by_id["00901A"]["holding_lag_sessions"], 0)
            self.assertEqual(by_id["00901A"]["freshness"], "current")
            self.assertEqual(by_id["00902A"]["holding_lag_sessions"], 1)
            self.assertEqual(by_id["00902A"]["freshness"], "recent")
            self.assertEqual(by_id["00903A"]["holding_lag_sessions"], 2)
            self.assertEqual(by_id["00903A"]["freshness"], "recent")
            self.assertEqual(by_id["00904A"]["holding_lag_sessions"], 3)
            self.assertEqual(by_id["00904A"]["freshness"], "stale")
            self.assertIn("個交易日", by_id["00904A"]["risk_flags"][0])

            # Direct helper boundary checks:
            # 1) Empty kline fallback uses calendar days
            self.assertEqual(classify_holding_freshness("2026-02-23", "2026-02-23", session_dates=[]), (0, "current", False))
            self.assertEqual(classify_holding_freshness("2026-02-21", "2026-02-23", session_dates=[]), (2, "recent", False))
            self.assertEqual(classify_holding_freshness("2026-02-20", "2026-02-23", session_dates=[]), (3, "stale", False))
            # 2) Future holding_date clamps to 0 / current
            self.assertEqual(classify_holding_freshness("2026-02-25", "2026-02-23", session_dates=session_list[:4]), (0, "current", True))
            # 3) Corrupt holding date never crashes
            self.assertEqual(classify_holding_freshness("2025-02-30", "2026-02-23", session_dates=session_list[:4]), (None, "stale", False))
            # 4) Lower-bound tiny-DB guard: 6-month-old holding predates tiny 2-bar DB -> stale (not recent!)
            lag_tiny, status_tiny, used_cal = classify_holding_freshness(
                "2026-01-01",
                "2026-07-15",
                session_dates=["2026-07-14", "2026-07-15"],
            )
            self.assertEqual(status_tiny, "stale")
            self.assertFalse(used_cal)
            self.assertGreater(lag_tiny, 100)
        finally:
            db.close()
            engine.dispose()

    def test_stock_etf_reverse_lookup_and_exposure_full_exits_and_signals(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, issuer, is_active, is_domestic) VALUES
                      ('00981A', '主動統一', '統一', 1, 1),
                      ('00982A', '主動群益', '群益', 1, 1),
                      ('00983A', '主動單日', '國泰', 1, 1),
                      ('0050',   '元大台灣50', '元大', 0, 1)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      -- 8358: full-exit only by 00981A between 2026-07-09 and 2026-07-10
                      ('2026-07-09', '00981A', '8358', '金居', 2.5, 50000),
                      ('2026-07-10', '00981A', '2330', '台積電', 10.0, 120000),

                      -- 2317: 1 buyer 0050 (+10k) + 2 full exits 00981A (-60k) & 00982A (-40k)
                      ('2026-07-09', '0050',   '2317', '鴻海', 4.0, 100000),
                      ('2026-07-10', '0050',   '2317', '鴻海', 4.5, 110000),
                      ('2026-07-09', '00981A', '2317', '鴻海', 3.0, 60000),
                      ('2026-07-09', '00982A', '2317', '鴻海', 2.0, 40000),
                      ('2026-07-10', '00982A', '2330', '台積電', 9.0, 90000),

                      -- 2454: 1 single-snapshot holder (00983A) + 1 full exit (00981A -50k)
                      ('2026-07-10', '00983A', '2454', '聯發科', 5.0, 20000),
                      ('2026-07-09', '00981A', '2454', '聯發科', 2.0, 50000),

                      -- 2881: single-snapshot holder only -> insufficient_history, net_change_shares=None
                      ('2026-07-10', '00983A', '2881', '富邦金', 3.0, 30000),

                      -- 3008: stale exit (held on 07-08, absent on 07-09 & 07-10) -> NOT reported
                      ('2026-07-08', '00981A', '3008', '大立光', 1.5, 10000),

                      -- 2303: corrupt prev_shares on exit ('N/A') -> change_shares=None, insufficient_history
                      ('2026-07-09', '00981A', '2303', '聯電', 1.0, 'N/A'),

                      -- 2603: explicit 0.0 prev_shares exit -> no -0.0
                      ('2026-07-09', '00981A', '2603', '長榮', 0.0, 0.0),

                      -- 2308: PIT exit after as_of=2026-07-10 (liquidated on 2026-07-11)
                      ('2026-07-09', '0050', '2308', '台達電', 2.0, 30000),
                      ('2026-07-10', '0050', '2308', '台達電', 2.0, 30000),
                      ('2026-07-11', '0050', '2330', '台積電', 55.0, 500000)
                    """
                )
            )
            db.commit()

            # 1) Full-exit only (8358)
            rev_8358 = stock_etf_reverse_lookup(db, "8358", as_of="2026-07-10")
            self.assertEqual(rev_8358["holder_count"], 0)
            self.assertEqual(rev_8358["items"], [])
            self.assertEqual(rev_8358["exited_etf_count"], 1)
            self.assertEqual(
                rev_8358["recent_exits"][0],
                {
                    "etf_id": "00981A",
                    "etf_name": "主動統一",
                    "is_active": True,
                    "prev_date": "2026-07-09",
                    "cur_date": "2026-07-10",
                    "prev_weight_pct": 2.5,
                    "prev_shares": 50000.0,
                    "change_shares": -50000.0,
                    "change_weight_pct": -2.5,
                },
            )
            exp_8358 = stock_etf_exposure(db, "8358", as_of="2026-07-10")
            self.assertEqual(exp_8358["holder_count"], 0)
            self.assertEqual(exp_8358["exited_etf_count"], 1)
            self.assertEqual(exp_8358["buying_etf_count"], 0)
            self.assertEqual(exp_8358["selling_etf_count"], 1)
            self.assertEqual(exp_8358["net_change_shares"], -50000)
            self.assertEqual(exp_8358["signal"], "net_outflow")
            self.assertEqual(len(exp_8358["top_selling"]), 1)
            self.assertEqual(
                set(exp_8358["top_selling"][0].keys()),
                {"etf_id", "etf_name", "is_active", "as_of", "weight_pct", "shares", "change_shares"},
            )
            self.assertEqual(exp_8358["top_selling"][0]["etf_id"], "00981A")
            self.assertEqual(exp_8358["top_selling"][0]["change_shares"], -50000.0)

            # 2) Mixed buy + multiple exits (2317)
            exp_2317 = stock_etf_exposure(db, "2317", as_of="2026-07-10")
            self.assertEqual(exp_2317["holder_count"], 1)
            self.assertEqual(exp_2317["exited_etf_count"], 2)
            self.assertEqual(exp_2317["buying_etf_count"], 1)
            self.assertEqual(exp_2317["selling_etf_count"], 2)
            self.assertEqual(exp_2317["net_change_shares"], -90000)
            self.assertEqual(exp_2317["signal"], "net_outflow")
            self.assertEqual([e["etf_id"] for e in exp_2317["recent_exits"]], ["00981A", "00982A"])

            # 3) Symmetric 1 buyer + 1 exit test via build_stock_etf_exposure
            sym_out = build_stock_etf_exposure(
                "1101",
                [{"etf_id": "0050", "etf_name": "50", "is_active": False, "as_of": "2026-07-10", "weight_pct": 1.0, "shares": 20000.0, "change_shares": 10000.0}],
                [{"etf_id": "00981A", "etf_name": "981A", "is_active": True, "prev_date": "2026-07-09", "cur_date": "2026-07-10", "prev_weight_pct": 2.0, "prev_shares": 50000.0, "change_shares": -50000.0, "change_weight_pct": -2.0}],
            )
            self.assertEqual(sym_out["signal"], "net_outflow")
            self.assertEqual(sym_out["net_change_shares"], -40000)
            sym_in = build_stock_etf_exposure(
                "1101",
                [{"etf_id": "0050", "etf_name": "50", "is_active": False, "as_of": "2026-07-10", "weight_pct": 1.0, "shares": 60000.0, "change_shares": 50000.0}],
                [{"etf_id": "00981A", "etf_name": "981A", "is_active": True, "prev_date": "2026-07-09", "cur_date": "2026-07-10", "prev_weight_pct": 0.5, "prev_shares": 10000.0, "change_shares": -10000.0, "change_weight_pct": -0.5}],
            )
            self.assertEqual(sym_in["signal"], "net_inflow")
            self.assertEqual(sym_in["net_change_shares"], 40000)

            # 4) 1 single-snapshot holder + 1 full exit (2454)
            exp_2454 = stock_etf_exposure(db, "2454", as_of="2026-07-10")
            self.assertEqual(exp_2454["holder_count"], 1)
            self.assertEqual(exp_2454["exited_etf_count"], 1)
            self.assertEqual(exp_2454["selling_etf_count"], 1)
            self.assertEqual(exp_2454["net_change_shares"], -50000)
            self.assertEqual(exp_2454["signal"], "net_outflow")

            # 5) Single-snapshot holder only -> insufficient_history & net_change_shares=None (2881)
            exp_2881 = stock_etf_exposure(db, "2881", as_of="2026-07-10")
            self.assertEqual(exp_2881["holder_count"], 1)
            self.assertEqual(exp_2881["exited_etf_count"], 0)
            self.assertEqual(exp_2881["signal"], "insufficient_history")
            self.assertIsNone(exp_2881["net_change_shares"])

            # 6) Unheld stock with no exits -> signal="none", net_change_shares=0
            exp_9999 = stock_etf_exposure(db, "9999", as_of="2026-07-10")
            self.assertEqual(exp_9999, empty_etf_exposure_payload("9999"))
            self.assertEqual(exp_9999["signal"], "none")
            self.assertEqual(exp_9999["net_change_shares"], 0)

            # 7) Stale exit 2 snapshots ago NOT reported (3008)
            exp_3008 = stock_etf_exposure(db, "3008", as_of="2026-07-10")
            self.assertEqual(exp_3008["exited_etf_count"], 0)
            self.assertEqual(exp_3008["recent_exits"], [])
            self.assertEqual(exp_3008["signal"], "none")

            # 8) Corrupt prev_shares on exit -> None, insufficient_history, strict JSON passes (2303)
            exp_2303 = stock_etf_exposure(db, "2303", as_of="2026-07-10")
            self.assertEqual(exp_2303["exited_etf_count"], 1)
            self.assertIsNone(exp_2303["recent_exits"][0]["prev_shares"])
            self.assertIsNone(exp_2303["recent_exits"][0]["change_shares"])
            self.assertEqual(exp_2303["signal"], "insufficient_history")
            self.assertIsNone(exp_2303["net_change_shares"])
            self.assertIsInstance(json.dumps(exp_2303, allow_nan=False), str)

            # 9) Zero prev_shares exit never produces -0.0 (2603)
            exp_2603 = stock_etf_exposure(db, "2603", as_of="2026-07-10")
            self.assertEqual(exp_2603["recent_exits"][0]["change_shares"], 0.0)
            self.assertGreater(math.copysign(1.0, exp_2603["recent_exits"][0]["change_shares"]), 0.0)
            self.assertGreater(math.copysign(1.0, exp_2603["recent_exits"][0]["change_weight_pct"]), 0.0)

            # 10) PIT isolation on full exits (2308)
            exp_2308_pit = stock_etf_exposure(db, "2308", as_of="2026-07-10")
            self.assertEqual(exp_2308_pit["holder_count"], 1)
            self.assertEqual(exp_2308_pit["exited_etf_count"], 0)
            exp_2308_live = stock_etf_exposure(db, "2308", as_of="2026-07-11")
            self.assertEqual(exp_2308_live["holder_count"], 0)
            self.assertEqual(exp_2308_live["exited_etf_count"], 1)
            self.assertEqual(exp_2308_live["signal"], "net_outflow")
        finally:
            db.close()
            engine.dispose()

    def test_tracked_universe_scoping_excludes_retired_and_untracked_etfs(self):
        engine, db = self._make_full_db()
        try:
            basic_rows = [
                {
                    "eid": "00981A",
                    "name": "主動統一",
                    "issuer": "統一",
                    "ft": "國內成分證券指數股票型基金（主動式）",
                    "act": 1,
                    "dom": 1,
                    "u": 1_000_000,
                },
                # Bond ETF (untracked)
                {
                    "eid": "00679B",
                    "name": "元大美債20年",
                    "issuer": "元大",
                    "ft": "債券型ETF",
                    "act": 0,
                    "dom": 0,
                    "u": 9_000_000,
                },
            ]
            # 31 passive domestic equity ETFs: #31 (00530) has lowest units and is excluded by passive_limit=30
            for idx in range(31):
                basic_rows.append(
                    {
                        "eid": f"005{idx:02d}",
                        "name": f"被動股{idx}",
                        "issuer": "元大",
                        "ft": "國內成分證券指數股票型基金",
                        "act": 0,
                        "dom": 1,
                        "u": 3100 - idx * 100,
                    }
                )
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES(:eid, :name, :issuer, :ft, :act, :dom, :u)
                    """
                ),
                basic_rows,
            )
            # 2-day holdings for all ETFs + retired '00999' (absent from etf_basic) with newer date 2026-07-20
            all_etfs = ["00981A", "00679B", "00999"] + [f"005{idx:02d}" for idx in range(31)]
            holding_rows = []
            for eid in all_etfs:
                sid = (
                    "2330"
                    if eid == "00981A"
                    else ("9901" if eid in {"00530", "00679B", "00999"} else "2317")
                )
                d1, d2 = ("2026-07-19", "2026-07-20") if eid == "00999" else ("2026-07-14", "2026-07-15")
                holding_rows.append({"d": d1, "eid": eid, "sid": sid, "sn": sid, "w": 10.0, "sh": 1000})
                holding_rows.append({"d": d2, "eid": eid, "sid": sid, "sn": sid, "w": 12.0, "sh": 2000})
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES(:d, :eid, :sid, :sn, :w, :sh)
                    """
                ),
                holding_rows,
            )
            for sid in ("2330", "2317", "9901"):
                self._insert_kline_series(db, sid, ["2026-07-14", "2026-07-15", "2026-07-20"], [100.0, 105.0, 110.0])
            db.commit()

            excluded = {"00530", "00679B", "00999"}
            # 1) etf_overview (tri-state only_active)
            ov_all = {row["etf_id"] for row in etf_overview(db, only_active=None)}
            ov_act = {row["etf_id"] for row in etf_overview(db, only_active=True)}
            ov_pas = {row["etf_id"] for row in etf_overview(db, only_active=False)}
            self.assertEqual(len(ov_all), 31)
            self.assertEqual(ov_act, {"00981A"})
            self.assertEqual(len(ov_pas), 30)
            self.assertTrue(excluded.isdisjoint(ov_all))
            self.assertTrue(excluded.isdisjoint(ov_pas))

            # 2) etf_recommendations (tri-state only_active)
            rec_all = {row["etf_id"] for row in etf_recommendations(db, only_active=None)["items"]}
            rec_act = {row["etf_id"] for row in etf_recommendations(db, only_active=True)["items"]}
            rec_pas = {row["etf_id"] for row in etf_recommendations(db, only_active=False)["items"]}
            self.assertEqual(len(rec_all), 31)
            self.assertEqual(rec_act, {"00981A"})
            self.assertEqual(len(rec_pas), 30)
            self.assertTrue(excluded.isdisjoint(rec_all))

            # 3) stock_flow_ranking (bool only_active: False == ALL active + top-30 passive)
            flow_act = stock_flow_ranking(db, days=1, only_active=True)
            flow_all = stock_flow_ranking(db, days=1, only_active=False)
            self.assertEqual([b["stock_id"] for b in flow_act["buys"]], ["2330"])
            self.assertEqual({b["stock_id"] for b in flow_all["buys"]}, {"2330", "2317"})
            self.assertNotIn("9901", {b["stock_id"] for b in flow_all["buys"]})

            # 4) etf_top_holdings_ranking (scoped as_of ignores retired 00999's 2026-07-20!)
            top_act = etf_top_holdings_ranking(db, only_active=True)
            top_all = etf_top_holdings_ranking(db, only_active=False)
            self.assertEqual(top_act["as_of"], "2026-07-15")
            self.assertEqual(top_all["as_of"], "2026-07-15")
            self.assertEqual([it["stock_id"] for it in top_act["items"]], ["2330"])
            self.assertEqual({it["stock_id"] for it in top_all["items"]}, {"2330", "2317"})

            # 5) daily_etf_changes (bool only_active: False == ALL active + top-30 passive)
            dc_act = daily_etf_changes(db, only_active=True)
            dc_all = daily_etf_changes(db, only_active=False)
            self.assertEqual({it["etf_id"] for it in dc_act["items"]}, {"00981A"})
            dc_all_ids = {it["etf_id"] for it in dc_all["items"]}
            self.assertIn("00981A", dc_all_ids)
            self.assertEqual(len(dc_all_ids), 31)
            self.assertTrue(excluded.isdisjoint(dc_all_ids))
        finally:
            db.close()
            engine.dispose()

    def test_tracked_universe_scoping_falls_back_when_etf_basic_empty_or_minimal(self):
        # Case A: full schema with 0 rows in etf_basic -> graceful LEFT JOIN fallback
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', '0050', '2330', '台積電', 50.0, 1000),
                      ('2026-07-15', '0050', '2330', '台積電', 52.0, 1500)
                    """
                )
            )
            self._insert_kline_series(db, "2330", ["2026-07-14", "2026-07-15"], [1000.0, 1010.0])
            db.commit()

            self.assertEqual(len(etf_overview(db, only_active=None)), 1)
            self.assertEqual(etf_overview(db, only_active=True), [])
            self.assertEqual(etf_recommendations(db, only_active=None)["count"], 1)
            self.assertEqual(len(stock_flow_ranking(db, days=1, only_active=False)["buys"]), 1)
            self.assertEqual(etf_top_holdings_ranking(db, only_active=False)["as_of"], "2026-07-15")
            self.assertEqual(daily_etf_changes(db, only_active=False)["count"], 1)
        finally:
            db.close()
            engine.dispose()

        # Case B: minimal 4-column etf_basic schema (no fund_type/is_domestic/units_outstanding)
        min_engine = create_engine("sqlite:///:memory:")
        min_db = Session(min_engine)
        try:
            min_db.execute(text("CREATE TABLE etf_basic(etf_id TEXT PRIMARY KEY, name TEXT, issuer TEXT, is_active INTEGER)"))
            min_db.execute(text("CREATE TABLE etf_holdings(date TEXT, etf_id TEXT, stock_id TEXT, stock_name TEXT, weight_pct REAL, shares REAL)"))
            min_db.execute(text("CREATE TABLE kline_technical(date TEXT, stock_id TEXT, close REAL, volume REAL)"))
            min_db.execute(text("INSERT INTO etf_basic VALUES('00981A', '主動測試', '統一', 1)"))
            min_db.execute(
                text(
                    """
                    INSERT INTO etf_holdings VALUES
                      ('2026-07-14', '00981A', '2330', '台積電', 50, 1000),
                      ('2026-07-15', '00981A', '2330', '台積電', 55, 1200)
                    """
                )
            )
            min_db.execute(text("INSERT INTO kline_technical VALUES('2026-07-15', '2330', 1000, 1000)"))
            min_db.commit()

            self.assertEqual(len(etf_overview(min_db, only_active=True)), 1)
            self.assertEqual(etf_recommendations(min_db, only_active=True)["count"], 1)
            self.assertEqual(len(stock_flow_ranking(min_db, only_active=True)["buys"]), 1)
            self.assertEqual(etf_top_holdings_ranking(min_db, only_active=True)["as_of"], "2026-07-15")
            self.assertEqual(daily_etf_changes(min_db, only_active=True)["count"], 1)
        finally:
            min_db.close()
            min_engine.dispose()

    def test_tracked_universe_zero_active_does_not_leak_untracked_active(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('0050', '元大台灣50', '元大', '國內成分證券指數股票型基金', 0, 1, 5000000),
                      ('0056', '元大高股息', '元大', '國內成分證券指數股票型基金', 0, 1, 4000000),
                      ('00990A', '主動海外科技', '測試', '國外成分證券指數股票型基金（主動式）', 1, 0, 2000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-15', '0050', '2330', '台積電', 50, 1000),
                      ('2026-07-15', '00990A', '2330', '台積電', 50, 1000)
                    """
                )
            )
            db.commit()
            self.assertEqual(etf_overview(db, only_active=True), [])
            self.assertEqual(etf_recommendations(db, only_active=True)["count"], 0)
        finally:
            db.close()
            engine.dispose()

    def test_etf_holdings_diff_sorts_ties_by_weight_desc_then_stock_id(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', '00981A', '2317', '鴻海',   8.0,  1000),
                      ('2026-07-15', '00981A', '2317', '鴻海',   9.0,  2000),
                      ('2026-07-14', '00981A', '2330', '台積電', 30.0, 5000),
                      ('2026-07-15', '00981A', '2330', '台積電', 30.0, 5000),
                      ('2026-07-14', '00981A', '2454', '聯發科', 10.0, 2000),
                      ('2026-07-15', '00981A', '2454', '聯發科', 10.0, 2000),
                      ('2026-07-14', '00981A', '2882', '國泰金', 5.0,  1000),
                      ('2026-07-15', '00981A', '2882', '國泰金', 5.0,  1000),
                      ('2026-07-14', '00981A', '2881', '富邦金', 5.0,  1000),
                      ('2026-07-15', '00981A', '2881', '富邦金', 5.0,  1000),
                      ('2026-07-14', '00981A', '1101', '台泥',   NULL, 1000),
                      ('2026-07-15', '00981A', '1101', '台泥',   NULL, 1000)
                    """
                )
            )
            self._insert_kline_series(db, "2317", ["2026-07-15"], [200.0])
            db.commit()

            diff = etf_holdings_diff(db, "00981A")
            self.assertEqual(
                [item["stock_id"] for item in diff["items"]],
                ["2317", "2330", "2454", "2881", "2882", "1101"],
            )
        finally:
            db.close()
            engine.dispose()

    def test_etf_holdings_diff_net_buy_value_none_when_changed_items_unpriced(self):
        engine, db = self._make_full_db()
        try:
            self._insert_kline_series(db, "2330", ["2026-07-15"], [1000.0])
            # Case 1: baseline -> None
            db.execute(
                text(
                    "INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) "
                    "VALUES('2026-07-15', 'E1', '2330', '台積電', 50, 1000)"
                )
            )
            # Case 2: non-baseline, changed_count == 0 -> 0
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', 'E2', '2330', '台積電', 50, 1000),
                      ('2026-07-15', 'E2', '2330', '台積電', 50, 1000)
                    """
                )
            )
            # Case 3: non-baseline, 1 unpriced added ('9999') + 1 unchanged priced ('2330') -> None!
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', 'E3', '2330', '台積電', 50, 1000),
                      ('2026-07-15', 'E3', '2330', '台積電', 50, 1000),
                      ('2026-07-15', 'E3', '9999', '未報價', 10, 5000)
                    """
                )
            )
            # Case 4: non-baseline, 1 priced changed (+100 shares * 1000 = +100000) + 1 unpriced added -> 100000
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', 'E4', '2330', '台積電', 50, 1000),
                      ('2026-07-15', 'E4', '2330', '台積電', 55, 1100),
                      ('2026-07-15', 'E4', '9999', '未報價', 10, 5000)
                    """
                )
            )
            db.commit()

            self.assertIsNone(etf_holdings_diff(db, "E1")["net_buy_value"])
            self.assertEqual(etf_holdings_diff(db, "E2")["net_buy_value"], 0)
            self.assertEqual(etf_holdings_diff(db, "E3")["changed_count"], 1)
            self.assertIsNone(etf_holdings_diff(db, "E3")["net_buy_value"])
            self.assertEqual(etf_holdings_diff(db, "E4")["changed_count"], 2)
            self.assertEqual(etf_holdings_diff(db, "E4")["net_buy_value"], 100000)
        finally:
            db.close()
            engine.dispose()

    def test_stock_flow_ranking_preserves_unpriced_share_changes_and_orders_after_priced(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, issuer, is_active, is_domestic) VALUES
                      ('00981A', '主動一', '統一', 1, 1),
                      ('00982A', '主動二', '群益', 1, 1)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      -- Priced buys: 2330 (+200k val), 2317 (+100k val)
                      ('2026-07-14', '00981A', '2330', '台積電', 10, 1000),
                      ('2026-07-15', '00981A', '2330', '台積電', 12, 1200),
                      ('2026-07-14', '00981A', '2317', '鴻海',   10, 1000),
                      ('2026-07-15', '00981A', '2317', '鴻海',   11, 1500),
                      -- Unpriced buys: 9991 (+50k shares), 9992 (+80k shares)
                      ('2026-07-14', '00981A', '9991', '未報價A', 1, 10000),
                      ('2026-07-15', '00981A', '9991', '未報價A', 2, 60000),
                      ('2026-07-14', '00981A', '9992', '未報價B', 1, 10000),
                      ('2026-07-15', '00981A', '9992', '未報價B', 3, 90000),
                      -- Priced sell: 2454 (-50k val)
                      ('2026-07-14', '00981A', '2454', '聯發科', 5, 1000),
                      ('2026-07-15', '00981A', '2454', '聯發科', 4, 950),
                      -- Unpriced sell: 9993 (-30k shares)
                      ('2026-07-14', '00981A', '9993', '未報價C', 1, 40000),
                      ('2026-07-15', '00981A', '9993', '未報價C', 0.5, 10000),
                      -- Offsetting zero-net stock across 2 ETFs: 2881 (+10k and -10k)
                      ('2026-07-14', '00981A', '2881', '富邦金', 2, 10000),
                      ('2026-07-15', '00981A', '2881', '富邦金', 3, 20000),
                      ('2026-07-14', '00982A', '2881', '富邦金', 3, 20000),
                      ('2026-07-15', '00982A', '2881', '富邦金', 2, 10000)
                    """
                )
            )
            self._insert_kline_series(db, "2330", ["2026-07-15"], [1000.0])  # +200 * 1000 = +200,000
            self._insert_kline_series(db, "2317", ["2026-07-15"], [200.0])   # +500 * 200  = +100,000
            self._insert_kline_series(db, "2454", ["2026-07-15"], [1000.0])  # -50  * 1000 = -50,000
            db.commit()

            res = stock_flow_ranking(db, days=1, only_active=True)
            self.assertEqual([b["stock_id"] for b in res["buys"]], ["2330", "2317", "9992", "9991"])
            self.assertTrue(res["buys"][0]["has_price"])
            self.assertEqual(res["buys"][0]["total_value"], 200000)
            self.assertFalse(res["buys"][2]["has_price"])
            self.assertIsNone(res["buys"][2]["total_value"])
            self.assertEqual(res["buys"][2]["total_change_shares"], 80000.0)
            self.assertEqual([s["stock_id"] for s in res["sells"]], ["2454", "9993"])
            self.assertFalse(res["sells"][1]["has_price"])
            self.assertIsNone(res["sells"][1]["total_value"])
            self.assertEqual(res["sells"][1]["total_change_shares"], -30000.0)
            all_ids = {x["stock_id"] for x in res["buys"] + res["sells"]}
            self.assertNotIn("2881", all_ids)
            self.assertIsInstance(json.dumps(res, allow_nan=False), str)
        finally:
            db.close()
            engine.dispose()

    def test_daily_etf_changes_uses_max_as_of_coherent_prev_and_deterministic_ties(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(etf_id, name, issuer, is_active, is_domestic) VALUES
                      ('00403A', '主動落後', '測試', 1, 1),
                      ('00981A', '主動統一', '統一', 1, 1),
                      ('00991A', '主動復華', '復華', 1, 1)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      -- 00403A (alphabetically first) is older: (07-09, 07-10)
                      ('2026-07-09', '00403A', '2330', '台積電', 5, 1000),
                      ('2026-07-10', '00403A', '2330', '台積電', 6, 1100),
                      -- 00991A & 00981A are newer (07-14, 07-15) with equal abs(change_value) = 200000
                      ('2026-07-14', '00991A', '2317', '鴻海', 5, 1000),
                      ('2026-07-15', '00991A', '2317', '鴻海', 6, 2000),
                      ('2026-07-14', '00981A', '2317', '鴻海', 5, 1000),
                      ('2026-07-15', '00981A', '2317', '鴻海', 6, 2000),
                      -- Unpriced change on 00981A sorts after priced changes
                      ('2026-07-14', '00981A', '9999', '未報價', 1, 1000),
                      ('2026-07-15', '00981A', '9999', '未報價', 2, 5000)
                    """
                )
            )
            self._insert_kline_series(db, "2330", ["2026-07-10", "2026-07-15"], [1000.0, 1000.0])
            self._insert_kline_series(db, "2317", ["2026-07-15"], [200.0])
            db.commit()

            res = daily_etf_changes(db, only_active=True)
            self.assertEqual(res["as_of"], "2026-07-15")
            self.assertEqual(res["prev_date"], "2026-07-14")
            order = [(it["etf_id"], it["stock_id"]) for it in res["items"]]
            # Priced 200k ties break by etf_id ASC: 00981A before 00991A, then priced 100k (00403A), then unpriced 9999
            self.assertEqual(
                order,
                [("00981A", "2317"), ("00991A", "2317"), ("00403A", "2330"), ("00981A", "9999")],
            )
        finally:
            db.close()
            engine.dispose()

    def test_parse_etf_issuer_handles_multi_char_and_active_prefix(self):
        cases = {
            "保德信市值動能50": "保德信",
            "主動保德信台灣成長": "保德信",
            "貝萊德iShares台灣": "貝萊德",
            "主動貝萊德科技": "貝萊德",
            "路博邁台灣5G": "路博邁",
            "施羅德台灣樂活中小": "施羅德",
            "第一金工業30": "第一金",
            "大華銀台灣高息": "大華銀",
            "大華優利高填息30": "大華",
            "華南永昌優選50": "華南永昌",
            "中國信託台灣科技": "中國信託",
            "富蘭克林華美": "富蘭克林",
            "鋒裕匯理台股": "鋒裕匯理",
            "主動統一台股增長": "統一",
            "元大台灣50": "元大",
            "FT臺灣Smart": "FT",
            "": "",
        }
        for raw, expected in cases.items():
            self.assertEqual(_parse_etf_issuer(raw), expected, f"failed for {raw!r}")

        # Verify load_etf_list persists multi-char issuers cleanly
        engine, db = self._make_full_db()
        try:
            payload = [
                {
                    "基金代號": "00980A",
                    "基金簡稱": "主動保德信台灣動能",
                    "基金中文名稱": "保德信主動式台灣動能ETF",
                    "基金類型": "國內成分證券指數股票型基金（主動式）",
                    "是否包含國外成分股": "否",
                    "上市日期": "1140101",
                    "發行單位數/轉換數": "1000000",
                }
            ] + [
                {
                    "基金代號": f"T{i:04d}",
                    "基金簡稱": f"元大測試{i}",
                    "基金中文名稱": f"元大測試{i}",
                    "基金類型": "國內成分證券指數股票型基金",
                    "是否包含國外成分股": "否",
                    "上市日期": "1140101",
                    "發行單位數/轉換數": "1000000",
                }
                for i in range(ETF_MASTER_MIN_ROWS)
            ]
            resp = Mock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = payload
            with patch("backend.services.etf_holdings_loader.requests.get", return_value=resp):
                load_etf_list(db)
            issuer = db.execute(
                text("SELECT issuer FROM etf_basic WHERE etf_id='00980A'")
            ).scalar_one()
            self.assertEqual(issuer, "保德信")
        finally:
            db.close()
            engine.dispose()

    def test_etf_theme_rules_expanded_precedence(self):
        self.assertEqual(_etf_theme("富邦台50", {}, is_active=False), "台灣大型權值")
        self.assertEqual(_etf_theme("富邦臺50", {}, is_active=False), "台灣大型權值")
        self.assertEqual(_etf_theme("復華台灣科技優息", {}, is_active=False), "高股息")
        self.assertEqual(_etf_theme("大華優利高填息30", {}, is_active=False), "高股息")
        self.assertEqual(_etf_theme("元大中型100", {}, is_active=False), "台灣中小型")
        self.assertEqual(_etf_theme("台新臺灣永續高息中小型", {}, is_active=False), "高股息")
        self.assertEqual(_etf_theme("主動台灣科技", {}, is_active=True), "科技成長")
        self.assertEqual(_etf_theme("TW50", {"CLEAN_AI": 60.0}, is_active=False), "CLEAN_AI")

    def test_etf_recommendations_returns_20d_excludes_suspended_but_allows_lny_gap(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES(
                      '00981A', '主動統一', '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-02-02', '00981A', '2330', '台積電', 50, 1000),
                      ('2026-02-02', '00981A', '2454', '聯發科', 30, 1000),
                      ('2026-02-02', '00981A', '9998', '停牌股', 20, 1000)
                    """
                )
            )
            # 21 pre-LNY sessions ending 2026-01-22 + 1 post-LNY session 2026-02-02 (11 calendar days, 1 session gap)
            pre_lny = [(date(2026, 1, 2) + timedelta(days=i)).isoformat() for i in range(21)]
            self.assertEqual(pre_lny[-1], "2026-01-22")
            # 2330 trades through 2026-02-02 (+10% over last 20 sessions)
            dates_2330 = pre_lny + ["2026-02-02"]
            closes_2330 = [100.0] * 21 + [110.0]
            self._insert_kline_series(db, "2330", dates_2330, closes_2330)
            # 2454 last traded on 2026-01-22 (1 session before 2026-02-02, 11 cal days) -> INCLUDED (+20%)
            closes_2454 = [100.0] + [110.0] * 19 + [120.0]
            self._insert_kline_series(db, "2454", pre_lny, closes_2454)
            # 9998 suspended 2+ months ago (21 bars ending 2025-11-15) with crazy +500% -> EXCLUDED!
            stale_dates = [(date(2025, 10, 26) + timedelta(days=i)).isoformat() for i in range(21)]
            closes_9998 = [10.0] + [30.0] * 19 + [60.0]
            self._insert_kline_series(db, "9998", stale_dates, closes_9998)
            db.commit()

            res = etf_recommendations(db, as_of="2026-02-02")
            item = res["items"][0]
            # 2330 (50%) + 2454 (30%) included -> momentum_coverage_pct == 80.0% (9998 excluded!)
            self.assertEqual(item["momentum_coverage_pct"], 80.0)
            # Weighted return = (50 * 10.0 + 30 * 20.0) / 80 = 13.75%
            self.assertEqual(item["weighted_return_20d_pct"], 13.75)
        finally:
            db.close()
            engine.dispose()

    def test_fetch_moneydj_holdings_retries_transient_errors_and_fails_fast_on_404_or_parse(self):
        valid_html = (
            "<html><body>資料日期：2026/07/15<table>"
            "<tr><td><a>台積電(2330.TW)</a></td><td>55.5</td><td>100,000</td></tr>"
            "</table></body></html>"
        )
        ok_resp = Mock()
        ok_resp.text = valid_html
        ok_resp.raise_for_status.return_value = None

        err_503 = Mock()
        resp_503 = Mock(status_code=503)
        err_503.raise_for_status.side_effect = requests.HTTPError("503", response=resp_503)

        # 1) Timeout -> 503 -> 200 succeeds on attempt 3 with 2 sleeps
        sleeps: list[float] = []
        with patch(
            "backend.services.etf_holdings_loader.requests.get",
            side_effect=[requests.Timeout("timed out"), err_503, ok_resp],
        ) as get_mock:
            d, rows = fetch_moneydj_holdings("0050", max_attempts=3, retry_backoff_seconds=0.5, sleep_fn=sleeps.append)
        self.assertEqual(d, "2026-07-15")
        self.assertEqual(len(rows), 1)
        self.assertEqual(get_mock.call_count, 3)
        self.assertEqual(sleeps, [0.5, 1.0])

        # 2) 429 -> 200 succeeds on attempt 2
        err_429 = Mock()
        err_429.raise_for_status.side_effect = requests.HTTPError("429", response=Mock(status_code=429))
        sleeps_429: list[float] = []
        with patch(
            "backend.services.etf_holdings_loader.requests.get",
            side_effect=[err_429, ok_resp],
        ) as get_mock_429:
            d2, rows2 = fetch_moneydj_holdings("0050", sleep_fn=sleeps_429.append)
        self.assertEqual(d2, "2026-07-15")
        self.assertEqual(len(rows2), 1)
        self.assertEqual(get_mock_429.call_count, 2)
        self.assertEqual(len(sleeps_429), 1)

        # 3) 404 fails fast on attempt 1
        err_404 = Mock()
        err_404.raise_for_status.side_effect = requests.HTTPError("404", response=Mock(status_code=404))
        sleeps_404: list[float] = []
        with patch("backend.services.etf_holdings_loader.requests.get", return_value=err_404) as get_mock_404:
            with self.assertRaises(requests.HTTPError):
                fetch_moneydj_holdings("0050", sleep_fn=sleeps_404.append)
        self.assertEqual(get_mock_404.call_count, 1)
        self.assertEqual(sleeps_404, [])

        # 4) 200 unparseable HTML fails fast on attempt 1 (ValueError)
        bad_html_resp = Mock()
        bad_html_resp.text = "<html><body>no date or table</body></html>"
        bad_html_resp.raise_for_status.return_value = None
        sleeps_parse: list[float] = []
        with patch("backend.services.etf_holdings_loader.requests.get", return_value=bad_html_resp) as get_mock_bad:
            with self.assertRaises(ValueError):
                fetch_moneydj_holdings("0050", sleep_fn=sleeps_parse.append)
        self.assertEqual(get_mock_bad.call_count, 1)
        self.assertEqual(sleeps_parse, [])

    def test_load_etf_holdings_prunes_same_date_stale_rows_atomically_and_preserves_explicit_ids(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('0050',   '元大台灣50', '元大', '國內成分證券指數股票型基金', 0, 1, 5000000),
                      ('00981A', '主動統一',   '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-15', '0050',   '2330', '台積電', 50.0, 1000),
                      ('2026-07-15', '0050',   '9999', '舊錯列',  5.0,  500),
                      ('2026-07-14', '0050',   '9999', '前日列',  5.0,  500),
                      ('2026-07-15', '00981A', '2454', '聯發科', 10.0,  800)
                    """
                )
            )
            db.commit()

            revised = (
                "2026-07-15",
                [
                    {"stock_id": "2330", "stock_name": "台積電", "weight_pct": 52.0, "shares": 1100.0},
                    {"stock_id": "2317", "stock_name": "鴻海", "weight_pct": 10.0, "shares": 2000.0},
                ],
            )
            with patch(
                "backend.services.etf_holdings_loader.fetch_moneydj_holdings",
                return_value=revised,
            ), patch("backend.services.etf_holdings_loader.time.sleep"):
                report = load_etf_holdings(
                    db,
                    etf_ids=["0050"],
                    include_passive=False,
                    passive_limit=0,
                    max_workers=1,
                )
            # Explicit passive '0050' was NOT filtered out by include_passive=False
            self.assertEqual(report["etf_requested"], 1)
            self.assertEqual(report["etf_loaded"], 1)
            self.assertEqual(report["holdings_upserted"], 2)
            self.assertEqual(report["stale_rows_pruned"], 1)

            rows = db.execute(
                text("SELECT date, etf_id, stock_id FROM etf_holdings ORDER BY date, etf_id, stock_id")
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    ("2026-07-14", "0050", "9999"),
                    ("2026-07-15", "0050", "2317"),
                    ("2026-07-15", "0050", "2330"),
                    ("2026-07-15", "00981A", "2454"),
                ],
            )

            # Empty parsed rows MUST NOT wipe existing same-date snapshot
            with patch(
                "backend.services.etf_holdings_loader.fetch_moneydj_holdings",
                return_value=("2026-07-15", []),
            ), patch("backend.services.etf_holdings_loader.time.sleep"):
                empty_report = load_etf_holdings(db, etf_ids=["0050"], max_workers=1)
            self.assertEqual(empty_report["stale_rows_pruned"], 0)
            remaining_0050 = db.execute(
                text("SELECT COUNT(*) FROM etf_holdings WHERE date='2026-07-15' AND etf_id='0050'")
            ).scalar_one()
            self.assertEqual(remaining_0050, 2)

            # Explicit empty list [] does NOT fall back to select_tracked_etf_ids
            with patch("backend.services.etf_holdings_loader.select_tracked_etf_ids") as sel_mock:
                zero_report = load_etf_holdings(db, etf_ids=[])
            sel_mock.assert_not_called()
            self.assertEqual(zero_report["etf_requested"], 0)
            self.assertEqual(zero_report["etf_loaded"], 0)
        finally:
            db.close()
            engine.dispose()

    def test_stock_flow_ranking_overflow_is_order_independent_and_never_silently_drops_shares(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00981A', '主動A1', '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00982A', '主動A2', '群益', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00983A', '主動A3', '中信', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-15', 'OVF2',       100.0, 101.0, 99.0, 100.0, 1000),
                      ('2026-07-15', 'STK_X',      100.0, 101.0, 99.0, 100.0, 1000),
                      ('2026-07-15', 'STK_Y',      100.0, 101.0, 99.0, 100.0, 1000),
                      ('2026-07-15', 'OVF_PRICED',   0.5,   0.5,  0.5,   0.5, 1000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      -- Ensure every ETF has 2 snapshot dates
                      ('2026-07-14', '00981A', '2330', '台積電', 1.0, 1000.0),
                      ('2026-07-15', '00981A', '2330', '台積電', 1.0, 1000.0),
                      ('2026-07-14', '00982A', '2330', '台積電', 1.0, 1000.0),
                      ('2026-07-15', '00982A', '2330', '台積電', 1.0, 1000.0),
                      ('2026-07-14', '00983A', '2330', '台積電', 1.0, 1000.0),
                      ('2026-07-15', '00983A', '2330', '台積電', 1.0, 1000.0),
                      -- OVF2: +1e308 + +1e308 -> overflows total_change_shares AND total_value
                      ('2026-07-15', '00981A', 'OVF2', '溢位股', 1.0, 1e308),
                      ('2026-07-15', '00982A', 'OVF2', '溢位股', 1.0, 1e308),
                      -- STK_X: {+1e308, +1e308, -1e308} in (+, +, -) order -> exact +1e308
                      ('2026-07-15', '00981A', 'STK_X', '順序股X', 1.0, 1e308),
                      ('2026-07-15', '00982A', 'STK_X', '順序股X', 1.0, 1e308),
                      ('2026-07-14', '00983A', 'STK_X', '順序股X', 1.0, 1e308),
                      -- STK_Y: {-1e308, +1e308, +1e308} in (-, +, +) order -> exact +1e308
                      ('2026-07-14', '00981A', 'STK_Y', '順序股Y', 1.0, 1e308),
                      ('2026-07-15', '00982A', 'STK_Y', '順序股Y', 1.0, 1e308),
                      ('2026-07-15', '00983A', 'STK_Y', '順序股Y', 1.0, 1e308),
                      -- OVF_PRICED: price=0.5 so total_value is finite 1e308 while total_change_shares overflows to None
                      ('2026-07-15', '00981A', 'OVF_PRICED', '低價溢位', 1.0, 1e308),
                      ('2026-07-15', '00982A', 'OVF_PRICED', '低價溢位', 1.0, 1e308)
                    """
                )
            )
            db.commit()

            result = stock_flow_ranking(db, days=1, only_active=True, limit=50)
            self.assertIsInstance(json.dumps(result, allow_nan=False), str)

            buys_by_id = {row["stock_id"]: row for row in result["buys"]}
            sells_by_id = {row["stock_id"]: row for row in result["sells"]}

            # OVF2 overflowed both total_value and total_change_shares -> NEVER silently reported as 1e308
            self.assertNotIn("OVF2", buys_by_id)
            self.assertNotIn("OVF2", sells_by_id)

            # STK_X and STK_Y have identical multiset {+1e308, +1e308, -1e308} -> identical +1e308 net
            self.assertIn("STK_X", buys_by_id)
            self.assertIn("STK_Y", buys_by_id)
            self.assertEqual(buys_by_id["STK_X"]["total_change_shares"], 1e308)
            self.assertEqual(buys_by_id["STK_Y"]["total_change_shares"], 1e308)
            self.assertIsNone(buys_by_id["STK_X"]["total_value"])
            self.assertIsNone(buys_by_id["STK_Y"]["total_value"])

            # OVF_PRICED has finite total_value and None total_change_shares -> cleanly sorted without TypeError
            self.assertIn("OVF_PRICED", buys_by_id)
            self.assertIsNone(buys_by_id["OVF_PRICED"]["total_change_shares"])
            self.assertIs(buys_by_id["OVF_PRICED"]["has_price"], True)
        finally:
            db.close()
            engine.dispose()

    def test_scoped_etf_ids_returns_empty_when_twse_basic_has_only_untracked_etfs(self):
        # Case A: Full TWSE-classified etf_basic with ONLY foreign active + bond ETFs (0 domestic equity)
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00990A', '主動國外ETF', '測試', '國外成分證券指數股票型基金（主動式）', 1, 0, 5000000),
                      ('00679B', '美債20年',    '元大', '債券型ETF',                            0, 0, 9000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-14', '2330', 100.0, 101.0, 99.0, 100.0, 1000),
                      ('2026-07-15', '2330', 100.0, 102.0, 99.0, 101.0, 1000),
                      ('2026-07-14', '2317', 50.0,  51.0,  49.0, 50.0,  1000),
                      ('2026-07-15', '2317', 50.0,  52.0,  49.0, 51.0,  1000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', '00990A', '2330', '台積電', 10.0, 1000.0),
                      ('2026-07-15', '00990A', '2330', '台積電', 12.0, 2000.0),
                      ('2026-07-14', '00679B', '2317', '鴻海',   10.0, 1000.0),
                      ('2026-07-15', '00679B', '2317', '鴻海',   12.0, 2000.0)
                    """
                )
            )
            db.commit()

            self.assertEqual(_scoped_etf_ids(db), [])
            self.assertEqual(etf_overview(db, only_active=None), [])
            self.assertEqual(etf_overview(db, only_active=True), [])

            recs = etf_recommendations(db, only_active=None)
            self.assertEqual(recs["count"], 0)
            self.assertEqual(recs["items"], [])
            self.assertIsNone(recs["as_of"])

            flow = stock_flow_ranking(db, days=1, only_active=False)
            self.assertEqual(flow["buys"], [])
            self.assertEqual(flow["sells"], [])
            self.assertIsNone(flow["as_of"])

            top_h = etf_top_holdings_ranking(db, only_active=False)
            self.assertEqual(top_h, {"as_of": None, "items": []})

            daily = daily_etf_changes(db, only_active=False)
            self.assertEqual(daily["count"], 0)
            self.assertEqual(daily["items"], [])
            self.assertIsNone(daily["as_of"])
            self.assertIsNone(daily["prev_date"])
        finally:
            db.close()
            engine.dispose()

        # Case B: Synthetic English fund_type='equity'/'Equity' (e.g. synthetic_db / test_f1_06)
        # MUST keep unscoped fallback (_scoped_etf_ids returns None) so fixtures never regress
        syn_engine, syn_db = self._make_full_db()
        try:
            syn_db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00999A', '主動AI',   '統一投信', 'equity', 1, 1, 500000000.0),
                      ('0050',   '元大50',   '元大投信', 'Equity', 0, 1, 800000000.0)
                    """
                )
            )
            syn_db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) VALUES
                      ('2026-07-14', '2330', 100.0, 101.0, 99.0, 100.0, 1000),
                      ('2026-07-15', '2330', 100.0, 102.0, 99.0, 101.0, 1000)
                    """
                )
            )
            syn_db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', '00999A', '2330', '台積電', 10.0, 1000.0),
                      ('2026-07-15', '00999A', '2330', '台積電', 12.0, 2000.0),
                      ('2026-07-14', '0050',   '2330', '台積電', 50.0, 5000.0),
                      ('2026-07-15', '0050',   '2330', '台積電', 51.0, 5500.0)
                    """
                )
            )
            syn_db.commit()

            self.assertIsNone(_scoped_etf_ids(syn_db))
            self.assertEqual([x["etf_id"] for x in etf_overview(syn_db, only_active=None)], ["00999A", "0050"])
            self.assertEqual(len(etf_recommendations(syn_db, only_active=None)["items"]), 2)
            self.assertEqual([x["stock_id"] for x in stock_flow_ranking(syn_db, days=1, only_active=False)["buys"]], ["2330"])
            self.assertEqual([x["stock_id"] for x in etf_top_holdings_ranking(syn_db, only_active=False)["items"]], ["2330"])
            self.assertEqual(daily_etf_changes(syn_db, only_active=False)["count"], 2)
        finally:
            syn_db.close()
            syn_engine.dispose()

    def test_classify_holding_freshness_normalizes_unsorted_and_duplicate_session_dates(self):
        # Unsorted middle list (endpoints ordered, interior inverted)
        unsorted = ["2026-04-01", "2026-04-05", "2026-04-04", "2026-04-02", "2026-04-06"]
        self.assertEqual(
            classify_holding_freshness("2026-04-02", "2026-04-06", session_dates=unsorted),
            (3, "stale", True),
        )
        self.assertEqual(
            classify_holding_freshness("2026-04-04", "2026-04-06", session_dates=unsorted),
            (2, "recent", True),
        )

        # Duplicate dates must be deduplicated so 1-session lag is NOT inflated to stale
        dups = ["2026-04-01", "2026-04-02", "2026-04-02", "2026-04-02"]
        self.assertEqual(
            classify_holding_freshness("2026-04-01", "2026-04-02", session_dates=dups),
            (1, "recent", True),
        )

    def test_stock_etf_reverse_lookup_rejects_negative_prev_shares_on_exit(self):
        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00981A', '主動統一', '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000)
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares) VALUES
                      ('2026-07-14', '00981A', '2330', '台積電', -1.5, -5000.0),
                      ('2026-07-15', '00981A', '2317', '鴻海',   10.0,  2000.0)
                    """
                )
            )
            db.commit()

            rev = stock_etf_reverse_lookup(db, "2330")
            self.assertEqual(rev["holder_count"], 0)
            self.assertEqual(rev["exited_etf_count"], 1)
            exit_row = rev["recent_exits"][0]
            self.assertIsNone(exit_row["prev_shares"])
            self.assertIsNone(exit_row["change_shares"])
            self.assertIsNone(exit_row["prev_weight_pct"])
            self.assertIsNone(exit_row["change_weight_pct"])

            exp = stock_etf_exposure(db, "2330")
            self.assertEqual(exp["exited_etf_count"], 1)
            self.assertEqual(exp["selling_etf_count"], 0)
            self.assertEqual(exp["buying_etf_count"], 0)
            self.assertEqual(exp["signal"], "insufficient_history")
            self.assertIsNone(exp["net_change_shares"])
            self.assertEqual(exp["top_selling"], [])
            self.assertIsInstance(json.dumps(exp, allow_nan=False), str)
        finally:
            db.close()
            engine.dispose()

    def test_stock_etf_exposure_multi_period_trend_and_carry_forward(self):
        """Multi-period 1d/5d/10d/20d trend, carry-forward alignment, new entry, window exits, streak, PIT & preload parity."""
        from scripts.export_static_api import preload_etf_exposure_by_stock

        engine, db = self._make_full_db()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES
                      ('00981A', '主動統一', '統一', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00982A', '主動群益', '群益', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('00983A', '主動退場', '國泰', '國內成分證券指數股票型基金（主動式）', 1, 1, 1000000),
                      ('0050',   '元大台灣50', '元大', '國內成分證券指數股票型基金', 0, 1, 5000000)
                    """
                )
            )
            # Build 25 trading dates: 2026-06-01 .. 2026-07-03 (weekdays)
            dates: list[str] = []
            cur = date(2026, 6, 1)
            while len(dates) < 25:
                if cur.weekday() < 5:
                    dates.append(cur.isoformat())
                cur += timedelta(days=1)

            holding_rows: list[dict[str, Any]] = []
            for idx, d in enumerate(dates):
                # 00981A discloses all 25 days:
                #   idx 0..19: flat 100,000 shares (weight 2.0%)
                #   idx 20: 100,000 shares (baseline for 4-day buy streak: idx 21,22,23,24 add +10k each -> 140k)
                sh_981 = 100000.0 + max(0, idx - 20) * 10000.0
                wt_981 = 2.0 + max(0, idx - 20) * 0.25
                holding_rows.append(
                    {"d": d, "eid": "00981A", "sid": "8358", "sn": "金居", "wt": wt_981, "sh": sh_981}
                )
                holding_rows.append(
                    {"d": d, "eid": "00981A", "sid": "2330", "sn": "台積電", "wt": 10.0, "sh": 500000.0}
                )

                # 00982A discloses all 25 days, but ONLY enters 8358 on idx 22..24 (new_entry over 5d/10d/20d!)
                holding_rows.append(
                    {"d": d, "eid": "00982A", "sid": "2330", "sn": "台積電", "wt": 12.0, "sh": 400000.0}
                )
                if idx >= 22:
                    sh_982 = 20000.0 + (idx - 22) * 5000.0  # idx22=20k, idx23=25k, idx24=30k
                    holding_rows.append(
                        {"d": d, "eid": "00982A", "sid": "8358", "sn": "金居", "wt": 1.5, "sh": sh_982}
                    )

                # 00983A discloses all 25 days, holds 8358 (40k) through idx 21, then FULLY EXITS on idx 22..24!
                # -> Not a 1d exit (exited 3 sessions ago), IS a 5d / 10d / 20d window exit!
                holding_rows.append(
                    {"d": d, "eid": "00983A", "sid": "2330", "sn": "台積電", "wt": 8.0, "sh": 300000.0}
                )
                if idx <= 21:
                    holding_rows.append(
                        {"d": d, "eid": "00983A", "sid": "8358", "sn": "金居", "wt": 1.2, "sh": 40000.0}
                    )

                # 0050 (passive) lags by 1 session (discloses idx 0..23 only, constant 200,000 shares of 8358)
                # -> Must carry forward on idx 24 so history[-1] total_shares does NOT drop by 200k!
                if idx <= 23:
                    holding_rows.append(
                        {"d": d, "eid": "0050", "sid": "8358", "sn": "金居", "wt": 0.5, "sh": 200000.0}
                    )

            db.execute(
                text(
                    """
                    INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                    VALUES (:d, :eid, :sid, :sn, :wt, :sh)
                    """
                ),
                holding_rows,
            )
            db.commit()

            exp = stock_etf_exposure(db, "8358")
            preloaded = preload_etf_exposure_by_stock(db)
            self.assertIsNotNone(preloaded)
            self.assertEqual(preloaded["8358"], exp)
            self.assertEqual(preloaded["2330"], stock_etf_exposure(db, "2330"))
            self.assertIsInstance(json.dumps(exp, allow_nan=False), str)

            # Top-level 1d contract: 3 current holders (00981A +10k, 00982A +5k, 0050 0), 0 recent 1d exits
            self.assertEqual(exp["holder_count"], 3)
            self.assertEqual(exp["exited_etf_count"], 0)
            self.assertEqual(exp["net_change_shares"], 15000)
            self.assertEqual(exp["signal"], "net_inflow")

            trend = exp["trend"]
            self.assertEqual(trend["default_window"], "5d")
            self.assertEqual(trend["direction"], "accumulating")
            self.assertEqual(trend["available_sessions"], 25)
            self.assertEqual(trend["first_date"], dates[0])
            self.assertEqual(trend["last_date"], dates[-1])

            # Carry-forward check on final day (idx 24): 0050 lagged, still counted in total_shares!
            # 00981A (140k) + 00982A (30k) + carried-forward 0050 (200k) = 370,000
            last_pt = trend["history"][-1]
            self.assertEqual(last_pt["date"], dates[-1])
            self.assertEqual(last_pt["total_shares"], 370000)
            self.assertEqual(last_pt["active_shares"], 170000)
            self.assertEqual(last_pt["passive_shares"], 200000)
            self.assertEqual(last_pt["holder_count"], 3)
            self.assertEqual(last_pt["active_holder_count"], 2)
            self.assertEqual(last_pt["passive_holder_count"], 1)
            self.assertEqual(last_pt["net_change_shares"], 15000)
            self.assertEqual(last_pt["active_net_change_shares"], 15000)
            self.assertEqual(last_pt["passive_net_change_shares"], 0)

            # 1d window matches top-level 1-to-1
            w1 = trend["windows"]["1d"]
            self.assertEqual(w1["net_change_shares"], 15000)
            self.assertEqual(w1["exited_etf_count"], 0)
            self.assertEqual(w1["buying_etf_count"], 2)
            self.assertEqual(w1["selling_etf_count"], 0)

            # 5d window (idx 24 vs idx 19 for 981A/982A/983A; idx 23 vs idx 18 for 0050):
            #   00981A: 140k - 100k = +40k (added)
            #   00982A: 30k - 0 = +30k (new_entry!)
            #   00983A: 0 - 40k = -40k (exit! last_held_date=dates[21], cur_date=dates[22])
            #   0050:   200k - 200k = 0 (unchanged)
            #   Total 5d net = +40k + 30k - 40k + 0 = +30,000!
            w5 = trend["windows"]["5d"]
            self.assertEqual(w5["net_change_shares"], 30000)
            self.assertEqual(w5["active_net_change_shares"], 30000)
            self.assertEqual(w5["passive_net_change_shares"], 0)
            self.assertEqual(w5["buying_etf_count"], 2)
            self.assertEqual(w5["selling_etf_count"], 1)
            self.assertEqual(w5["new_entry_count"], 1)
            self.assertEqual(w5["exited_etf_count"], 1)
            self.assertEqual(w5["signal"], "net_inflow")
            self.assertEqual(w5["exits"][0]["etf_id"], "00983A")
            self.assertEqual(w5["exits"][0]["last_held_date"], dates[21])
            self.assertEqual(w5["exits"][0]["cur_date"], dates[22])
            self.assertEqual(w5["exits"][0]["change_shares"], -40000.0)

            # 20d window matches exact +30k net as well
            w20 = trend["windows"]["20d"]
            self.assertEqual(w20["net_change_shares"], 30000)
            self.assertEqual(w20["new_entry_count"], 1)
            self.assertEqual(w20["exited_etf_count"], 1)

            # Per-ETF by_etf streak & 20d cadence
            b981 = trend["by_etf"]["00981A"]
            self.assertEqual(b981["change_1d"], 10000.0)
            self.assertEqual(b981["change_5d"], 40000.0)
            self.assertEqual(b981["change_20d"], 40000.0)
            self.assertEqual(b981["weight_change_5d"], 1.0)
            self.assertEqual(b981["status_5d"], "added")
            self.assertEqual(b981["streak_days"], 4)
            self.assertEqual(b981["buy_days_20d"], 4)
            self.assertEqual(b981["sell_days_20d"], 0)

            b982 = trend["by_etf"]["00982A"]
            self.assertEqual(b982["status_5d"], "new_entry")
            self.assertEqual(b982["status_20d"], "new_entry")
            self.assertEqual(b982["streak_days"], 3)
            self.assertEqual(b982["buy_days_20d"], 3)

            # PIT isolation: as_of=dates[21] must NOT see 00982A entry or 00983A exit!
            pit = stock_etf_exposure(db, "8358", as_of=dates[21])
            self.assertEqual(pit["trend"]["last_date"], dates[21])
            self.assertEqual(pit["trend"]["available_sessions"], 22)
            self.assertNotIn("00982A", pit["trend"]["by_etf"])
            self.assertIn("00983A", pit["trend"]["by_etf"])
            self.assertEqual(pit["trend"]["windows"]["5d"]["exited_etf_count"], 0)
            self.assertEqual(pit["trend"]["windows"]["5d"]["net_change_shares"], 10000)
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
