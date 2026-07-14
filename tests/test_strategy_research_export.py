import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from scripts.export_strategy_research import (
    _markdown_summary,
    create_read_only_engine,
    export_strategy_research,
    summarize_strategy_payload,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fixture_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE stock_basic(stock_id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE kline_technical(
              stock_id TEXT, date TEXT, open REAL, high REAL,
              low REAL, close REAL, volume REAL
            );
            INSERT INTO stock_basic VALUES('2330', '台積電');
            INSERT INTO kline_technical
            VALUES('2330', '2026-07-13', 100, 101, 99, 100, 1000);
            """
        )
        connection.commit()
    finally:
        connection.close()


class StrategyResearchExportTests(unittest.TestCase):
    def test_read_only_engine_rejects_a_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "market.db"
            _fixture_database(database)
            before = _sha256(database)
            engine = create_read_only_engine(database)
            try:
                with Session(engine) as db:
                    self.assertEqual(db.execute(text("PRAGMA query_only")).scalar_one(), 1)
                    self.assertEqual(db.execute(text("SELECT COUNT(*) FROM stock_basic")).scalar_one(), 1)
                    with self.assertRaises(DBAPIError):
                        db.execute(text("INSERT INTO stock_basic VALUES('2317', '鴻海')"))
                        db.commit()
            finally:
                engine.dispose()
            self.assertEqual(_sha256(database), before)

    def test_summary_reports_direction_and_evidence_distribution(self):
        payload = {
            "status": "ready",
            "model_version": "test-v1",
            "as_of": "2026-07-13",
            "current_count": 1,
            "evidence_policy": {
                "actionable_family_count": 1,
                "actionable_long_family_count": 1,
                "actionable_avoid_family_count": 0,
                "family_gates": {"breakout": {"actionable": True}},
            },
            "families": [
                {
                    "family": "breakout",
                    "direction": "long",
                    "status": "ready",
                    "metrics": {"sample_count": 40},
                    "horizons": {"20d": {"sample_count": 40, "avg_return_pct": 1.2}},
                    "selections": [{"test_year": 2026, "selected_strategy_id": "breakout_base"}],
                }
            ],
            "stock_decisions": [
                {
                    "stock_id": "2330",
                    "decision": "buy_on_confirmation",
                    "market_view": {"stance": "bullish", "confidence": "high"},
                },
                {
                    "stock_id": "2317",
                    "decision": "wait_for_signal",
                    "market_view": {"stance": "bearish", "confidence": "low"},
                },
            ],
        }
        summary = summarize_strategy_payload(
            payload,
            stock_ids=["2330", "2317"],
            validation={"strategy_lab_status": "ready"},
            database_name="market.db",
            database_size_bytes=123,
            database_sha256="abc",
            database_unchanged=True,
        )
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(summary["decisions"]["by_stance"], {"bearish": 1, "bullish": 1})
        self.assertEqual(summary["decisions"]["by_decision"]["buy_on_confirmation"], 1)
        self.assertEqual(summary["families"][0]["latest_selected_strategy_id"], "breakout_base")
        self.assertEqual(summary["families"][0]["horizons"]["20d"]["avg_return_pct"], 1.2)
        markdown = _markdown_summary(summary)
        self.assertIn("Actionable long / avoid families: `1` / `0`", markdown)

    def test_export_writes_both_artifacts_without_changing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "market.db"
            output = root / "artifacts"
            _fixture_database(database)
            before = _sha256(database)
            payload = {
                "status": "ready",
                "model_version": "test-v1",
                "as_of": "2026-07-13",
                "stock_decisions": [],
            }

            summary = export_strategy_research(
                database,
                output,
                min_stock_count=0,
                payload_builder=lambda _db, _as_of: payload,
            )

            self.assertEqual(summary["status"], "passed")
            self.assertTrue(summary["database"]["unchanged"])
            self.assertTrue((output / "strategy-research-full.json").is_file())
            self.assertTrue((output / "strategy-research-summary.json").is_file())
            self.assertEqual(_sha256(database), before)

    def test_failed_validation_still_writes_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "market.db"
            output = root / "artifacts"
            _fixture_database(database)
            payload = {
                "status": "ready",
                "model_version": "test-v1",
                "as_of": "2026-07-13",
                "stock_decisions": [],
            }

            def reject(_payload, _stock_count, _stock_ids):
                raise RuntimeError("production strategy gate rejected fixture")

            with self.assertRaisesRegex(RuntimeError, "production strategy gate rejected"):
                export_strategy_research(
                    database,
                    output,
                    min_stock_count=0,
                    payload_builder=lambda _db, _as_of: payload,
                    payload_validator=reject,
                )

            summary = json.loads(
                (output / "strategy-research-summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(summary["status"], "failed")
            self.assertTrue(summary["database"]["unchanged"])
            self.assertIn("production strategy gate rejected", summary["validation_error"])
            self.assertTrue((output / "strategy-research-full.json").is_file())


if __name__ == "__main__":
    unittest.main()
