"""Tier 4 Scenario 3 — Live FastAPI (`uvicorn --loop asyncio`) vs Static Export JSON Parity.

Launches a real isolated `uvicorn backend.main:app --loop asyncio` subprocess against a
combined ETF + Valuation temporary SQLite database, runs `scripts/export_static_api.py` against
the exact same database, and asserts strict JSON parity across `/api/etf/*`, `/api/valuation*`,
and `/api/stocks/8358/analysis` over real HTTP (with gzip handling).
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests_e2e.etf_valuation_opt.helpers.runtime_harness import LiveFastApiServer
from tests_e2e.etf_valuation_opt.helpers.synthetic_db import build_combined_export_db
from tests_e2e.helpers.contracts import (
    assert_all_finite,
    load_strict_json,
    run_python_cli_or_fail,
)


class TestT4S3LiveFastApiVsStaticParity(unittest.TestCase):
    """End-to-end live uvicorn HTTP vs static-api JSON export parity."""

    _tmp: tempfile.TemporaryDirectory[str]
    _tmp_dir: Path
    _db_path: Path
    _static_dir: Path
    _server: LiveFastApiServer
    _manifest_by_url: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="t4_s3_live_vs_static_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls._tmp_dir = Path(cls._tmp.name)
        cls._db_path = cls._tmp_dir / "parity.db"
        build_combined_export_db(cls._db_path)

        cls._static_dir = cls._tmp_dir / "site" / "static-api"
        proc = run_python_cli_or_fail(
            unittest.TestCase(),
            "scripts/export_static_api.py",
            [
                "--out", str(cls._static_dir),
                "--refresh-mode", "none",
                "--skip-refresh",
                "--min-stock-count", "0",
                "--required-stock-id", "8358",
                "--stock-workers", "1",
            ],
            env_overrides={"DATABASE_URL": f"sqlite:///{cls._db_path}"},
            context="T4S3 export_static_api",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"export_static_api failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

        manifest = load_strict_json(cls._static_dir / "_manifest.json")
        cls._manifest_by_url = {e["url"]: e["file"] for e in manifest["urls"]}

        cls._server = LiveFastApiServer(cls._db_path)
        cls.addClassCleanup(cls._server.stop)
        cls._server.start()

    def _load_static(self, url: str) -> dict:
        self.assertIn(url, self._manifest_by_url, f"Expected URL missing from static manifest: {url}")
        return load_strict_json(self._static_dir / self._manifest_by_url[url])

    def test_live_vs_static_etf_endpoints_parity(self) -> None:
        # 1. /api/etf/recommendations (52 tracked ETFs + score_breakdown)
        st, live_recs = self._server.request_json("GET", "/api/etf/recommendations")
        self.assertEqual(st, 200)
        static_recs = self._load_static("/api/etf/recommendations")
        assert_all_finite(self, live_recs)
        assert_all_finite(self, static_recs)
        self.assertEqual(len(live_recs["items"]), 52, "ETF-F3: Live /api/etf/recommendations must return all 52 tracked ETFs")
        self.assertEqual(len(static_recs["items"]), 52, "ETF-F3: Static /api/etf/recommendations must export all 52 tracked ETFs")
        self.assertEqual(
            [x["etf_id"] for x in live_recs["items"]],
            [x["etf_id"] for x in static_recs["items"]],
        )
        self.assertIn("score_breakdown", live_recs["items"][0])
        self.assertEqual(live_recs["items"][0]["score_breakdown"], static_recs["items"][0]["score_breakdown"])

        # 2. /api/etf/toolkit availability & 0056 5y return parity
        st_tk, live_tk = self._server.request_json("GET", "/api/etf/toolkit")
        self.assertEqual(st_tk, 200)
        static_tk = self._load_static("/api/etf/toolkit")
        self.assertEqual(live_tk["availability"], static_tk["availability"])
        live_0056 = next(x for x in live_tk["performance"]["items"] if x["etf_id"] == "0056")
        static_0056 = next(x for x in static_tk["performance"]["items"] if x["etf_id"] == "0056")
        self.assertEqual(live_0056["returns"], static_0056["returns"])
        self.assertIsNotNone(live_0056["returns"]["5y"]["price_pct"])

        # 3. /api/etf/top-holdings (active-only AND all ETFs)
        for url in ("/api/etf/top-holdings", "/api/etf/top-holdings?only_active=false"):
            st_th, live_th = self._server.request_json("GET", url)
            self.assertEqual(st_th, 200)
            static_th = self._load_static(url)
            self.assertEqual(live_th, static_th, f"Live vs static mismatch for {url}")

    def test_live_vs_static_valuation_endpoints_parity(self) -> None:
        # 1. /api/valuation?sort=stock_id&direction=asc&limit=5000
        url_val = "/api/valuation?sort=stock_id&direction=asc&limit=5000"
        st_v, live_val = self._server.request_json("GET", url_val)
        self.assertEqual(st_v, 200)
        static_val = self._load_static(url_val)
        assert_all_finite(self, live_val)
        assert_all_finite(self, static_val)
        self.assertEqual(live_val["count"], static_val["count"])
        live_8358 = next(x for x in live_val["items"] if x["stock_id"] == "8358")
        static_8358 = next(x for x in static_val["items"] if x["stock_id"] == "8358")
        for key in ("fair_price", "upside_to_fair_pct", "pb_ratio", "dividend_yield", "quality_flags"):
            self.assertIn(key, live_8358)
            self.assertEqual(live_8358[key], static_8358[key])

        # 2. /api/valuation/detail-index?quarters=8
        url_di = "/api/valuation/detail-index?quarters=8"
        st_di, live_di = self._server.request_json("GET", url_di)
        self.assertEqual(st_di, 200)
        static_di = self._load_static(url_di)
        self.assertEqual(live_di, static_di)

        # 3. /api/valuation/review-queue
        st_rq, live_rq = self._server.request_json("GET", "/api/valuation/review-queue")
        self.assertEqual(st_rq, 200)
        static_rq = self._load_static("/api/valuation/review-queue")
        self.assertEqual(live_rq["items"], static_rq["items"])

    def test_live_vs_static_stock_8358_analysis_etf_and_valuation_parity(self) -> None:
        st_a, live_ana = self._server.request_json("GET", "/api/stocks/8358/analysis")
        self.assertEqual(st_a, 200)
        static_ana = self._load_static("/api/stocks/8358/analysis")
        assert_all_finite(self, live_ana)
        assert_all_finite(self, static_ana)

        self.assertEqual(live_ana["etf"], static_ana["etf"])
        self.assertIn("recent_exits", live_ana["etf"])
        self.assertEqual(live_ana["valuation"]["snapshot"]["fair_price"], static_ana["valuation"]["snapshot"]["fair_price"])
        self.assertEqual(live_ana["valuation"]["snapshot"]["tier"], static_ana["valuation"]["snapshot"]["tier"])


if __name__ == "__main__":
    unittest.main()
