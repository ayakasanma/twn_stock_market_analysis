from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.services.db_migrations import ensure_etf_tables
from scripts.refresh_etf_stage import persistence_contract, run_refresh


class EtfPersistenceContractTests(unittest.TestCase):
    def test_publishable(self):
        result = persistence_contract(
            errors=[],
            holdings_ok=True,
            dividend_ok=True,
            price_ok=True,
            target_rows_committed=30,
        )
        self.assertEqual(result["persistence_class"], "publishable")
        self.assertFalse(result["safe_partial_persist"])

    def test_keeps_only_safe_price_partial(self):
        result = persistence_contract(
            errors=["ETF target-session price coverage 29/40; required 36"],
            holdings_ok=True,
            dividend_ok=True,
            price_ok=False,
            target_rows_committed=29,
        )
        self.assertEqual(result["persistence_class"], "cacheable_partial")
        self.assertTrue(result["safe_partial_persist"])
        self.assertEqual(result["target_rows_committed"], 29)

    def test_rejects_ambiguous_failure(self):
        result = persistence_contract(
            errors=["dividend source failed"],
            holdings_ok=True,
            dividend_ok=False,
            price_ok=False,
            target_rows_committed=29,
        )
        self.assertEqual(result["persistence_class"], "reject")
        self.assertFalse(result["safe_partial_persist"])


class RunRefreshTradingSessionFreshnessTests(unittest.TestCase):
    def _seed_stage_db(
        self,
        tmp_dir: str,
        *,
        kline_dates: list[str],
        holding_dates: list[str],
    ):
        db_path = Path(tmp_dir) / "stage_test.db"
        engine = create_engine(f"sqlite:///{db_path}")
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
            basic_rows = []
            holding_rows = []
            for idx in range(10):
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
                for hd in holding_dates:
                    holding_rows.append({"d": hd, "eid": eid, "sid": "2330", "sn": "台積電", "w": 50.0, "sh": 1000})
            for idx in range(10):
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
                for hd in holding_dates:
                    holding_rows.append({"d": hd, "eid": eid, "sid": "2330", "sn": "台積電", "w": 50.0, "sh": 1000})
            conn.execute(
                text(
                    """
                    INSERT INTO etf_basic(
                      etf_id, name, issuer, fund_type, is_active, is_domestic, units_outstanding
                    ) VALUES(:eid, :name, :issuer, :ft, :act, :dom, :u)
                    """
                ),
                basic_rows,
            )
            if holding_rows:
                conn.execute(
                    text(
                        """
                        INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares)
                        VALUES(:d, :eid, :sid, :sn, :w, :sh)
                        """
                    ),
                    holding_rows,
                )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES(:d, '2330', 1000, 1010, 990, 1005, 5000)
                    """
                ),
                [{"d": kd} for kd in kline_dates],
            )
        return engine, sessionmaker(bind=engine)

    def test_run_refresh_accepts_pre_holiday_disclosure_within_two_trading_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, factory = self._seed_stage_db(
                tmp,
                kline_dates=["2026-02-12", "2026-02-13", "2026-02-23"],
                holding_dates=["2026-02-12", "2026-02-13"],
            )
            try:
                with patch("scripts.refresh_etf_stage.SessionLocal", factory), patch(
                    "scripts.refresh_etf_stage.init_database_schema", Mock()
                ), patch(
                    "scripts.refresh_etf_stage.resolve_scheduled_target",
                    return_value=(date(2026, 2, 23), {"is_trading_day": True}),
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_list",
                    return_value={"status": "success", "etf_count": 20},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_holdings",
                    return_value={"etf_requested": 20, "etf_loaded": 20, "holdings_upserted": 20, "failed": []},
                ), patch(
                    "scripts.refresh_etf_stage.refresh_etf_price_history",
                    return_value={"status": "success", "coverage_ok": True, "target_fetch": {"rows_upserted": 20}},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_dividend_calendar",
                    return_value={"status": "success", "covered_etfs": 20},
                ):
                    report = run_refresh(passive_limit=30, max_workers=2, min_loaded_ratio=0.8)
                self.assertEqual(report["recent_disclosure_etfs"], 20)
                self.assertEqual(report["recent_disclosure_max_lag_sessions"], 2)
                self.assertEqual(report["status"], "success")
                self.assertEqual(report["persistence_class"], "publishable")
                self.assertEqual(report["errors"], [])
            finally:
                engine.dispose()

    def test_run_refresh_rejects_disclosures_older_than_two_trading_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, factory = self._seed_stage_db(
                tmp,
                kline_dates=["2026-02-12", "2026-02-13", "2026-02-23", "2026-02-24", "2026-02-25"],
                holding_dates=["2026-02-12", "2026-02-13"],
            )
            try:
                with patch("scripts.refresh_etf_stage.SessionLocal", factory), patch(
                    "scripts.refresh_etf_stage.init_database_schema", Mock()
                ), patch(
                    "scripts.refresh_etf_stage.resolve_scheduled_target",
                    return_value=(date(2026, 2, 25), {"is_trading_day": True}),
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_list",
                    return_value={"status": "success", "etf_count": 20},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_holdings",
                    return_value={"etf_requested": 20, "etf_loaded": 20, "holdings_upserted": 20, "failed": []},
                ), patch(
                    "scripts.refresh_etf_stage.refresh_etf_price_history",
                    return_value={"status": "success", "coverage_ok": True, "target_fetch": {"rows_upserted": 20}},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_dividend_calendar",
                    return_value={"status": "success", "covered_etfs": 20},
                ):
                    report = run_refresh(passive_limit=30, max_workers=2, min_loaded_ratio=0.8)
                self.assertEqual(report["recent_disclosure_etfs"], 0)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["persistence_class"], "reject")
                self.assertTrue(
                    any("two trading sessions" in err for err in report["errors"]),
                    f"expected 'two trading sessions' in errors: {report['errors']}",
                )
            finally:
                engine.dispose()

    def test_run_refresh_cacheable_partial_when_target_kline_missing_after_holiday(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, factory = self._seed_stage_db(
                tmp,
                kline_dates=["2026-02-12", "2026-02-13"],
                holding_dates=["2026-02-12", "2026-02-13"],
            )
            try:
                with patch("scripts.refresh_etf_stage.SessionLocal", factory), patch(
                    "scripts.refresh_etf_stage.init_database_schema", Mock()
                ), patch(
                    "scripts.refresh_etf_stage.resolve_scheduled_target",
                    return_value=(date(2026, 2, 23), {"is_trading_day": True}),
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_list",
                    return_value={"status": "success", "etf_count": 20},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_holdings",
                    return_value={"etf_requested": 20, "etf_loaded": 20, "holdings_upserted": 20, "failed": []},
                ), patch(
                    "scripts.refresh_etf_stage.refresh_etf_price_history",
                    return_value={
                        "status": "failed",
                        "coverage_ok": False,
                        "errors": ["ETF target-session price coverage 10/20; required 18 for 2026-02-23"],
                        "target_fetch": {"rows_upserted": 10},
                    },
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_dividend_calendar",
                    return_value={"status": "success", "covered_etfs": 20},
                ):
                    report = run_refresh(passive_limit=30, max_workers=2, min_loaded_ratio=0.8)
                self.assertEqual(report["recent_disclosure_etfs"], 20)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["persistence_class"], "cacheable_partial")
                self.assertTrue(report["safe_partial_persist"])
                self.assertEqual(report["target_rows_committed"], 10)
            finally:
                engine.dispose()

    def test_run_refresh_retains_passive_etfs_when_loading_explicit_tracked_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, factory = self._seed_stage_db(
                tmp,
                kline_dates=["2026-07-14", "2026-07-15"],
                holding_dates=["2026-07-13", "2026-07-14"],
            )
            try:
                def fake_fetch(eid: str):
                    return (
                        "2026-07-15",
                        [{"stock_id": "2330", "stock_name": "台積電", "weight_pct": 50.0, "shares": 1200.0}],
                    )

                with patch("scripts.refresh_etf_stage.SessionLocal", factory), patch(
                    "scripts.refresh_etf_stage.init_database_schema", Mock()
                ), patch(
                    "scripts.refresh_etf_stage.resolve_scheduled_target",
                    return_value=(date(2026, 7, 15), {"is_trading_day": True}),
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_list",
                    return_value={"status": "success", "etf_count": 20},
                ), patch(
                    "backend.services.etf_holdings_loader.fetch_moneydj_holdings",
                    side_effect=fake_fetch,
                ), patch("backend.services.etf_holdings_loader.time.sleep"), patch(
                    "scripts.refresh_etf_stage.refresh_etf_price_history",
                    return_value={"status": "success", "coverage_ok": True, "target_fetch": {"rows_upserted": 20}},
                ), patch(
                    "scripts.refresh_etf_stage.load_etf_dividend_calendar",
                    return_value={"status": "success", "covered_etfs": 20},
                ):
                    report = run_refresh(passive_limit=30, max_workers=1, min_loaded_ratio=0.8)
                self.assertEqual(report["status"], "success")
                self.assertEqual(report["etf_requested"], 20)
                self.assertEqual(report["etf_loaded"], 20)
                self.assertEqual(report["active_count"], 10)
                self.assertEqual(report["passive_count"], 10)
                self.assertEqual(report["target_date_etfs"], 20)
                with engine.connect() as conn:
                    passive_loaded = conn.execute(
                        text(
                            "SELECT COUNT(DISTINCT etf_id) FROM etf_holdings "
                            "WHERE date='2026-07-15' AND etf_id LIKE '005%'"
                        )
                    ).scalar_one()
                self.assertEqual(passive_loaded, 10)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
