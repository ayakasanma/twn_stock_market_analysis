from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.public_data_loader import (
    _KLINE_UPSERT_SQL,
    _http_get_json_with_retry,
    _probe_market_close_sources_with_cache,
    load_twse_public_data,
    probe_market_close_sources,
)
from backend.services.refresh_pipeline import (
    catch_up_market_data,
    run_refresh_pipeline,
    selective_market_target_fetch,
)
from backend.services.scheduled_refresh import validate_mainforce_snapshot
from backend.services.sinotrade_chip_loader import (
    SNAPSHOT_ROW_FLOOR_POLICY,
    load_sinotrade_daily_chip,
    probe_sinotrade_mainforce_date,
    resolve_mainforce_probe_stocks,
)
from scripts.export_static_api import write_export_checkpoint_report
from scripts.refresh_daily_stage import (
    evaluate_stage_db_checkpoint,
    should_retry_mainforce_attempt,
)


def _valid_branch_rows(count: int = 8) -> list[dict]:
    return [
        {
            "securities_trader_id": f"B{idx:03d}",
            "securities_trader": f"測試分點 {idx}",
            "buy": 10 + idx,
            "sell": idx,
        }
        for idx in range(count)
    ]


def _make_daily_chip_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE daily_chip (
                  date DATE, stock_id TEXT, securities_trader_id TEXT,
                  securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER,
                  PRIMARY KEY(date, stock_id, securities_trader_id)
                )
                """
            )
        )
    return engine


def _make_market_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE stock_basic (stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, type TEXT)"))
        conn.execute(
            text(
                """
                CREATE TABLE kline_technical (
                  date DATE, stock_id TEXT,
                  open REAL, high REAL, low REAL, close REAL, volume INTEGER,
                  kd_k REAL, kd_d REAL, boll_upper REAL, boll_mid REAL, boll_lower REAL,
                  ma20 REAL, ma20_slope_pct REAL,
                  PRIMARY KEY(date, stock_id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE institutional_daily (
                  date DATE, stock_id TEXT, name TEXT, buy INTEGER, sell INTEGER,
                  PRIMARY KEY(date, stock_id, name)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE daily_chip (
                  date DATE, stock_id TEXT, securities_trader_id TEXT,
                  securities_trader TEXT, price REAL, buy INTEGER, sell INTEGER,
                  PRIMARY KEY(date, stock_id, securities_trader_id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE data_quality_audit (
                  audit_id TEXT PRIMARY KEY,
                  run_at TEXT,
                  check_type TEXT,
                  rows_checked INTEGER,
                  affected_count INTEGER,
                  fixed_count INTEGER,
                  details_json TEXT
                )
                """
            )
        )
        conn.execute(text("CREATE TABLE screen_result_cache (cache_key TEXT PRIMARY KEY, as_of DATE, payload TEXT)"))
        conn.execute(text("CREATE TABLE etf_basic (etf_id TEXT PRIMARY KEY)"))
    return engine


class SinotradeMainforceProbeTests(unittest.TestCase):
    target_date = date(2026, 12, 28)
    stale_date = date(2026, 12, 24)

    def test_resolve_mainforce_probe_stocks_uses_defaults_candidates_and_env_override(self):
        candidates = ["9999", "2317", "1101", "8358", "2330", "1102", "1103"]
        selected = resolve_mainforce_probe_stocks(candidates, max_sentinels=5)
        # Default sentinels present in candidates come first in deterministic order, then padded.
        self.assertEqual(selected, ["2330", "2317", "8358", "9999", "1101"])

        with patch.dict(os.environ, {"DATA_REFRESH_MAINFORCE_PROBE_STOCKS": "1102, 1103"}):
            env_selected = resolve_mainforce_probe_stocks(candidates, max_sentinels=4)
        self.assertEqual(env_selected, ["1102", "1103", "9999", "2317"])

        explicit = resolve_mainforce_probe_stocks(
            candidates,
            sentinel_stock_ids=["1103", "1101"],
            max_sentinels=3,
        )
        self.assertEqual(explicit, ["1103", "1101", "9999"])

    def test_probe_aborts_full_batch_when_upstream_serves_stale_date(self):
        # Reproduce 2026-12-28 16:45 Taipei incident: Sinotrade still returned 12/24.
        engine = _make_daily_chip_engine()
        stock_ids = ["2330", "2317", "2454", "2308", "8358", "3293"] + [
            f"{3000 + i:04d}" for i in range(94)
        ]
        calls: list[str] = []

        def fake_fetch(sid: str):
            calls.append(sid)
            return self.stale_date, _valid_branch_rows()

        with Session(engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=fake_fetch,
        ):
            result = load_sinotrade_daily_chip(
                db,
                stock_ids,
                max_workers=4,
                expected_trade_date=self.target_date,
                include_details=False,
            )
            stored_count = db.execute(text("SELECT COUNT(*) FROM daily_chip")).scalar()

        # Must stop after probing ONLY the 6 sentinel stocks, never launching 100 requests.
        self.assertEqual(len(calls), 6)
        self.assertEqual(set(calls), {"2330", "2317", "2454", "2308", "8358", "3293"})
        self.assertTrue(result["aborted_before_batch"])
        self.assertEqual(result["status"], "source_not_ready")
        self.assertEqual(result["stocks_requested"], 100)
        self.assertEqual(result["stocks_loaded"], 0)
        self.assertEqual(result["source_date_counts"], {})
        self.assertEqual(result["probe_source_date_counts"], {"2026-12-24": 6})
        self.assertFalse(result["source_probe"]["ready"])
        self.assertEqual(result["source_probe"]["reason"], "upstream_stale_date")
        self.assertEqual(result["source_probe"]["observed_dates"], ["2026-12-24"])
        self.assertEqual(stored_count, 0)

        # Must never weaken mainforce validation gate.
        snapshot = {
            "target_date": "2026-12-28",
            "stock_count": 2000,
            "target_kline_stocks": 1955,
            "latest_mainforce_date": "2026-12-24",
            "target_mainforce_stocks": 0,
            "target_mainforce_below_required_stocks": 0,
        }
        self.assertFalse(validate_mainforce_snapshot(snapshot, current_run=result)["ok"])

    def test_probe_aborts_on_partial_rollover_and_unreachable_upstream(self):
        # Partial rollover: 2 fresh, 4 stale -> not ready yet.
        def partial_fetch(sid: str):
            if sid in {"2330", "2317"}:
                return self.target_date, _valid_branch_rows()
            return self.stale_date, _valid_branch_rows()

        with patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=partial_fetch,
        ):
            probe = probe_sinotrade_mainforce_date(self.target_date, max_workers=2)
        self.assertFalse(probe["ready"])
        self.assertEqual(probe["reason"], "upstream_partial_rollover")
        self.assertEqual(probe["observed_date_counts"], {"2026-12-24": 4, "2026-12-28": 2})

        # Unreachable upstream: all sentinels timeout.
        with patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=requests.Timeout("read timed out"),
        ), patch("backend.services.sinotrade_chip_loader.time.sleep"):
            unreachable = probe_sinotrade_mainforce_date(self.target_date, max_workers=2, network_attempts=1)
        self.assertFalse(unreachable["ready"])
        self.assertEqual(unreachable["reason"], "upstream_unreachable")
        self.assertEqual(len(unreachable["failed_stocks"]), 6)

        # Header rolled to target_date but table is still empty -> not ready.
        with patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            return_value=(self.target_date, []),
        ):
            empty_probe = probe_sinotrade_mainforce_date(self.target_date, max_workers=2)
        self.assertFalse(empty_probe["ready"])
        self.assertEqual(empty_probe["reason"], "upstream_empty_or_untrusted")
        self.assertEqual(len(empty_probe["empty_or_untrusted_stocks"]), 6)

    def test_probe_pass_reuses_sentinel_fetches_with_zero_duplicate_http_calls(self):
        engine = _make_daily_chip_engine()
        stock_ids = ["2330", "2317", "2454", "2308", "8358", "3293"] + [
            f"{3000 + i:04d}" for i in range(24)
        ]
        calls: list[str] = []

        def fake_fetch(sid: str):
            calls.append(sid)
            # Simulate 1 suspended sentinel returning prior date while 5 match target.
            if sid == "3293":
                return self.stale_date, _valid_branch_rows()
            return self.target_date, _valid_branch_rows()

        with Session(engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=fake_fetch,
        ):
            result = load_sinotrade_daily_chip(
                db,
                stock_ids,
                max_workers=4,
                expected_trade_date=self.target_date,
                include_details=False,
            )

        # Exactly 30 total HTTP calls (6 probe + 24 remaining), zero double-fetching.
        self.assertEqual(len(calls), 30)
        self.assertEqual(len(set(calls)), 30)
        self.assertFalse(result["aborted_before_batch"])
        self.assertTrue(result["source_probe"]["ready"])
        self.assertEqual(result["stocks_requested"], 30)
        self.assertEqual(result["stocks_loaded"], 29)
        self.assertEqual(result["stocks_empty_or_untrusted"], 1)
        self.assertEqual(result["source_date_counts"], {"2026-12-28": 29})

    def test_probe_abort_after_timeout_retry_preserves_retry_accounting_invariant(self):
        engine = _make_daily_chip_engine()
        stock_ids = ["2330", "2317", "2454", "2308", "8358", "3293"] + [
            f"{3000 + i:04d}" for i in range(24)
        ]
        attempts: dict[str, int] = {}

        def fake_fetch(sid: str):
            attempts[sid] = attempts.get(sid, 0) + 1
            if sid == "2330" and attempts[sid] == 1:
                raise requests.Timeout("transient timeout")
            if sid == "2330":
                return self.target_date, _valid_branch_rows()
            return self.stale_date, _valid_branch_rows()

        with Session(engine) as db, patch(
            "backend.services.sinotrade_chip_loader._fetch_sinotrade_mainforce",
            side_effect=fake_fetch,
        ), patch("backend.services.sinotrade_chip_loader.time.sleep"):
            result = load_sinotrade_daily_chip(
                db,
                stock_ids,
                max_workers=2,
                expected_trade_date=self.target_date,
                network_attempts=2,
                include_details=False,
            )

        self.assertTrue(result["aborted_before_batch"])
        self.assertEqual(result["source_probe"]["reason"], "upstream_partial_rollover")
        self.assertEqual(result["stocks_loaded"], 0)
        self.assertEqual(result["stocks_retried"], 1)
        self.assertEqual(result["retry_recovered_stocks"], 0)
        self.assertEqual(result["retry_failed_stocks"], 1)
        self.assertEqual(
            result["stocks_retried"],
            result["retry_recovered_stocks"] + result["retry_failed_stocks"],
        )


class MarketCloseProbeAndUpsertProtectionTests(unittest.TestCase):
    target_date = date(2026, 12, 28)

    def test_kline_upsert_protects_valid_positive_ohlcv_from_null_or_zero_downgrade(self):
        engine = _make_market_engine()
        with Session(engine) as db:
            # 1. Insert a valid positive bar.
            db.execute(
                text(_KLINE_UPSERT_SQL),
                {
                    "date": "2026-12-28",
                    "stock_id": "2330",
                    "open": 1000.0,
                    "high": 1010.0,
                    "low": 995.0,
                    "close": 1005.0,
                    "volume": 35000,
                },
            )
            # 2. Degraded NULL/zero payload must NOT overwrite the valid bar.
            db.execute(
                text(_KLINE_UPSERT_SQL),
                {
                    "date": "2026-12-28",
                    "stock_id": "2330",
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": 0,
                },
            )
            db.commit()
            row = db.execute(
                text("SELECT open, high, low, close, volume FROM kline_technical WHERE stock_id='2330' AND date='2026-12-28'")
            ).fetchone()
            self.assertEqual(tuple(row), (1000.0, 1010.0, 995.0, 1005.0, 35000))

            # 3. Legitimate positive official correction (e.g. shares->lots fix) MUST overwrite.
            db.execute(
                text(_KLINE_UPSERT_SQL),
                {
                    "date": "2026-12-28",
                    "stock_id": "2330",
                    "open": 1000.0,
                    "high": 1015.0,
                    "low": 995.0,
                    "close": 1010.0,
                    "volume": 35,
                },
            )
            # 4. Placeholder row for a stock with NO existing bar still inserts normally.
            db.execute(
                text(_KLINE_UPSERT_SQL),
                {
                    "date": "2026-12-28",
                    "stock_id": "9999",
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": 0,
                },
            )
            db.commit()
            corrected = db.execute(
                text("SELECT close, volume FROM kline_technical WHERE stock_id='2330' AND date='2026-12-28'")
            ).fetchone()
            placeholder = db.execute(
                text("SELECT close, volume FROM kline_technical WHERE stock_id='9999' AND date='2026-12-28'")
            ).fetchone()
            self.assertEqual(tuple(corrected), (1010.0, 35))
            self.assertEqual(tuple(placeholder), (None, 0))

    def test_market_close_probe_detects_stale_tpex_and_aborts_before_35d_batch(self):
        # Reproduce 2026-12-28 13:56 Taipei (run 52235328488): TWSE ready, TPEx still on 12/24.
        twse_rows = [
            {
                "date": self.target_date,
                "stock_id": f"{1100 + i:04d}",
                "open": 50.0,
                "high": 51.0,
                "low": 49.0,
                "close": 50.5,
                "volume": 100,
            }
            for i in range(600)
        ]
        tpex_stale_parsed = [
            (
                date(2026, 12, 24),
                {
                    "Date": "1151224",
                    "SecuritiesCompanyCode": f"{5000 + i:04d}",
                    "Open": "30",
                    "High": "31",
                    "Low": "29",
                    "Close": "30.5",
                    "TradingShares": "50000",
                },
            )
            for i in range(500)
        ]

        with patch(
            "backend.services.public_data_loader._fetch_twse_daily_ohlcv",
            return_value=twse_rows,
        ), patch(
            "backend.services.public_data_loader._fetch_tpex_daily_ohlcv_parsed",
            return_value=tpex_stale_parsed,
        ):
            probe = probe_market_close_sources(self.target_date, require_institutional=False)

        self.assertFalse(probe["ready"])
        self.assertTrue(probe["sources"]["twse_kline"]["ready"])
        self.assertFalse(probe["sources"]["tpex_kline"]["ready"])
        self.assertEqual(probe["sources"]["tpex_kline"]["status"], "stale_date")
        self.assertEqual(probe["sources"]["tpex_kline"]["latest_date"], "2026-12-24")

        # catch_up_market_data with probe_target_sources=True must abort before load_twse_public_data.
        engine = _make_market_engine()
        with Session(engine) as db:
            db.execute(
                text("INSERT INTO stock_basic VALUES ('2330', '台積電', '半導體', 'twse'), ('8358', '金居', '電子', 'tpex')")
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-12-24', '2330', 100, 101, 99, 100, 1000)"
                )
            )
            db.commit()
            with patch(
                "backend.services.refresh_pipeline._probe_market_close_sources_with_cache",
                return_value=(probe, {}),
            ), patch(
                "backend.services.refresh_pipeline.load_twse_public_data"
            ) as mocked_batch:
                res = catch_up_market_data(
                    db,
                    expected_target=self.target_date,
                    probe_target_sources=True,
                )

        mocked_batch.assert_not_called()
        self.assertTrue(res["aborted_before_batch"])
        self.assertEqual(res["status"], "source_not_ready")

    def test_passing_market_probe_reuses_prefetched_target_payloads_without_duplicate_fetches(self):
        twse_rows = [
            {
                "date": self.target_date,
                "stock_id": f"{1100 + i:04d}",
                "open": 50.0,
                "high": 51.0,
                "low": 49.0,
                "close": 50.5,
                "volume": 100,
            }
            for i in range(520)
        ]
        tpex_ready_parsed = [
            (
                self.target_date,
                {
                    "Date": "1151228",
                    "SecuritiesCompanyCode": f"{5000 + i:04d}",
                    "Open": "30",
                    "High": "31",
                    "Low": "29",
                    "Close": "30.5",
                    "TradingShares": "50000",
                },
            )
            for i in range(420)
        ]
        with patch(
            "backend.services.public_data_loader._fetch_twse_daily_ohlcv",
            return_value=twse_rows,
        ) as twse_fetch, patch(
            "backend.services.public_data_loader._fetch_tpex_daily_ohlcv_parsed",
            return_value=tpex_ready_parsed,
        ) as tpex_fetch:
            probe, prefetched = _probe_market_close_sources_with_cache(
                self.target_date,
                require_institutional=False,
            )
            self.assertTrue(probe["ready"])
            self.assertEqual(twse_fetch.call_count, 1)
            self.assertEqual(tpex_fetch.call_count, 1)

            engine = _make_market_engine()
            with Session(engine) as db, patch(
                "backend.services.public_data_loader._fetch_twse_institutional",
                return_value=[],
            ), patch(
                "backend.services.public_data_loader._fetch_tpex_institutional",
                return_value=[],
            ):
                loaded = load_twse_public_data(
                    db,
                    self.target_date,
                    self.target_date,
                    max_workers=1,
                    prefetched_twse_kline=prefetched["twse_kline"],
                    prefetched_tpex_parsed=prefetched["tpex_parsed"],
                )
            # Zero additional TWSE OHLCV or TPEx OpenAPI calls for target_date!
            self.assertEqual(twse_fetch.call_count, 1)
            self.assertEqual(tpex_fetch.call_count, 1)
            self.assertEqual(loaded["target_twse_kline_stocks"], 520)
            self.assertEqual(loaded["target_tpex_kline_stocks"], 420)
            self.assertEqual(loaded["tpex_latest_date"], "2026-12-28")

    def test_http_get_json_with_retry_recovers_from_transient_timeout_and_json_error(self):
        attempts = {"n": 0}

        def fake_get(*_args, **_kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise requests.Timeout("read timed out")
            return SimpleNamespace(json=lambda: {"stat": "OK"})

        with patch("backend.services.public_data_loader.requests.get", side_effect=fake_get), patch(
            "backend.services.public_data_loader.time.sleep"
        ) as mocked_sleep:
            payload = _http_get_json_with_retry("https://example.invalid/api", retries=2)

        self.assertEqual(payload, {"stat": "OK"})
        self.assertEqual(attempts["n"], 2)
        mocked_sleep.assert_called_once()

    def test_catch_up_short_overlap_respects_expected_target_on_overnight_delayed_run(self):
        engine = _make_market_engine()
        session_day = date(2026, 12, 28)
        next_morning = date(2026, 12, 29)
        with Session(engine) as db:
            db.execute(
                text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (:s, :n, '半導體', 'twse')"),
                [{"s": f"{1000 + i:04d}", "n": f"S{i}"} for i in range(1800)],
            )
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES (:d, :s, 10, 11, 9, 10.5, 500)"
                ),
                [{"d": session_day.isoformat(), "s": f"{1000 + i:04d}"} for i in range(1800)],
            )
            db.execute(
                text(
                    "INSERT INTO data_quality_audit(audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json) "
                    "VALUES ('a1', '2026-12-28T22:54:00', 'kline', 1800, 0, 0, '{}')"
                )
            )
            db.commit()
            with patch("backend.services.scheduled_refresh.taipei_today", return_value=next_morning), patch(
                "backend.services.refresh_pipeline.load_twse_public_data",
                return_value={"kline_upserted": 0},
            ) as mocked_load:
                res = catch_up_market_data(
                    db,
                    prefer_short_overlap=True,
                    expected_target=session_day,
                )

        self.assertEqual(res["overlap_days"], 5)
        self.assertEqual(res["status"], "market_short_overlap_refresh")
        self.assertEqual(mocked_load.call_args.args[1], session_day - timedelta(days=5))
        self.assertEqual(mocked_load.call_args.args[2], session_day)


class SelectiveFetchFailFastAndCheckpointTests(unittest.TestCase):
    target_date = date(2026, 12, 28)

    def _seed_market_db(self, db: Session, *, twse_k=1050, tpex_k=850, twse_i=1000, tpex_i=750):
        stocks = [
            {"s": f"{1100 + i:04d}", "n": f"TW{i}", "t": "twse"} for i in range(max(twse_k, 1050))
        ] + [
            {"s": f"{5000 + i:04d}", "n": f"OTC{i}", "t": "tpex"} for i in range(max(tpex_k, 850))
        ]
        db.execute(
            text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES (:s, :n, '電子', :t)"),
            stocks,
        )
        klines = [
            {"d": self.target_date.isoformat(), "s": f"{1100 + i:04d}"} for i in range(twse_k)
        ] + [
            {"d": self.target_date.isoformat(), "s": f"{5000 + i:04d}"} for i in range(tpex_k)
        ]
        if klines:
            db.execute(
                text(
                    "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES (:d, :s, 50, 51, 49, 50, 100)"
                ),
                klines,
            )
        insts = [
            {"d": self.target_date.isoformat(), "s": f"{1100 + i:04d}"} for i in range(twse_i)
        ] + [
            {"d": self.target_date.isoformat(), "s": f"{5000 + i:04d}"} for i in range(tpex_i)
        ]
        if insts:
            db.execute(
                text(
                    "INSERT INTO institutional_daily(date, stock_id, name, buy, sell) "
                    "VALUES (:d, :s, 'Foreign_Investor', 1000, 500)"
                ),
                insts,
            )
        db.commit()

    def test_selective_market_target_fetch_reuses_validated_and_fetches_only_missing_feed(self):
        # Case A: Both K-line and institutional already validated -> zero HTTP calls.
        engine_full = _make_market_engine()
        with Session(engine_full) as db:
            self._seed_market_db(db, twse_k=1050, tpex_k=850, twse_i=1000, tpex_i=750)
            with patch("backend.services.refresh_pipeline.load_twse_public_data") as mocked_load:
                res = selective_market_target_fetch(db, self.target_date, require_institutional=True)
        mocked_load.assert_not_called()
        self.assertTrue(res["reused_validated_snapshot"])
        self.assertEqual(res["status"], "reused_validated_snapshot")

        # Case B: Reproduce 52256401451 Attempt 1->2: K-lines & TWSE inst present, ONLY TPEx inst missing.
        engine_missing_tpex_inst = _make_market_engine()
        with Session(engine_missing_tpex_inst) as db:
            self._seed_market_db(db, twse_k=1050, tpex_k=850, twse_i=1000, tpex_i=0)
            with patch(
                "backend.services.refresh_pipeline.load_twse_public_data",
                return_value={"kline_upserted": 0, "kline_tpex_upserted": 0, "institutional_upserted": 2968},
            ) as mocked_load:
                res = selective_market_target_fetch(db, self.target_date, require_institutional=True)

        mocked_load.assert_called_once()
        kwargs = mocked_load.call_args.kwargs
        self.assertFalse(kwargs["fetch_twse_kline"])
        self.assertFalse(kwargs["fetch_tpex_kline"])
        self.assertFalse(kwargs["fetch_twse_institutional"])
        self.assertTrue(kwargs["fetch_tpex_institutional"])
        self.assertEqual(res["feeds_requested"]["tpex_institutional"], True)

    def test_run_refresh_pipeline_fail_fast_stops_before_mainforce_and_etf_on_market_gap(self):
        # Reproduce 2026-12-28 17:15-17:29 (run 52264096152): K-line coverage stuck at 1081 < 1861.
        engine = _make_market_engine()
        with Session(engine) as db:
            self._seed_market_db(db, twse_k=1050, tpex_k=0, twse_i=0, tpex_i=0)
            with patch("backend.services.refresh_pipeline.ensure_base_dataset", return_value={}), patch(
                "backend.services.refresh_pipeline.load_stock_list_free",
                return_value={"twse_tpex_total": 1900},
            ), patch(
                "backend.services.refresh_pipeline.catch_up_market_data",
                return_value={"status": "market_overlap_refresh", "kline_upserted": 1050},
            ), patch(
                "backend.services.refresh_pipeline.audit_and_repair_kline_data",
                return_value={"status": "completed"},
            ), patch(
                "backend.services.refresh_pipeline.selective_market_target_fetch",
                return_value={"status": "selective_target_refresh", "kline_upserted": 0, "kline_tpex_upserted": 0},
            ) as mocked_recovery, patch(
                "backend.services.refresh_pipeline.refresh_mainforce"
            ) as mocked_mf, patch(
                "backend.services.refresh_pipeline.refresh_etf_holdings"
            ) as mocked_etf, patch(
                "backend.services.refresh_pipeline.warm_screen_cache"
            ) as mocked_warm:
                res = run_refresh_pipeline(
                    db,
                    mode="daily",
                    fail_fast_on_production_freshness=True,
                    expected_target=self.target_date,
                )

        mocked_recovery.assert_called_once()
        mocked_mf.assert_not_called()
        mocked_etf.assert_not_called()
        mocked_warm.assert_not_called()
        self.assertEqual(res["aborted_stage"], "market_freshness_gate")
        self.assertFalse(res["market_freshness_gate"]["ok"])

    def test_run_refresh_pipeline_fail_fast_stops_before_etf_on_stale_mainforce_probe(self):
        engine = _make_market_engine()
        with Session(engine) as db:
            self._seed_market_db(db, twse_k=1050, tpex_k=850, twse_i=1000, tpex_i=750)
            with patch("backend.services.refresh_pipeline.ensure_base_dataset", return_value={}), patch(
                "backend.services.refresh_pipeline.load_stock_list_free",
                return_value={"twse_tpex_total": 1900},
            ), patch(
                "backend.services.refresh_pipeline.catch_up_market_data",
                return_value={"status": "market_short_overlap_refresh"},
            ), patch(
                "backend.services.refresh_pipeline.audit_and_repair_kline_data",
                return_value={"status": "completed"},
            ), patch(
                "backend.services.refresh_pipeline.refresh_mainforce",
                return_value={
                    "latest": {
                        "status": "source_not_ready",
                        "aborted_before_batch": True,
                        "source_probe": {"ready": False, "reason": "upstream_stale_date"},
                        "stocks_requested": 1900,
                        "stocks_loaded": 0,
                    }
                },
            ), patch(
                "backend.services.refresh_pipeline.refresh_etf_holdings"
            ) as mocked_etf:
                res = run_refresh_pipeline(
                    db,
                    mode="daily",
                    fail_fast_on_production_freshness=True,
                    expected_target=self.target_date,
                )

        mocked_etf.assert_not_called()
        self.assertEqual(res["aborted_stage"], "mainforce_source_probe")
        self.assertTrue(res["market_freshness_gate"]["ok"])

    def test_should_retry_mainforce_attempt_retries_after_source_probe_abort(self):
        aborted = {
            "status": "source_not_ready",
            "aborted_before_batch": True,
            "source_probe": {"ready": False, "reason": "upstream_stale_date"},
            "stocks_requested": 1955,
            "stocks_loaded": 0,
            "failed_count": 0,
            "source_date_counts": {},
        }
        self.assertEqual(
            should_retry_mainforce_attempt(aborted, "2026-12-28"),
            (True, "upstream_source_probe:upstream_stale_date"),
        )

    def test_evaluate_stage_db_checkpoint_preserves_validated_progress_and_rejects_unvalidated(self):
        engine = _make_market_engine()
        before_stale = {
            "target_date": "2026-12-28",
            "stock_count": 2001,
            "latest_valid_kline_date": "2026-12-24",
            "target_kline_stocks": 0,
            "latest_institutional_date": "2026-12-24",
            "target_institutional_stocks": 0,
            "latest_mainforce_date": "2026-12-24",
            "target_mainforce_stocks": 0,
            "target_mainforce_below_required_stocks": 0,
            "baseline_kline_median": 1958.0,
            "baseline_institutional_median": 1816.0,
            "baseline_mainforce_median": 1871.0,
        }
        after_validated_market = {
            **before_stale,
            "latest_valid_kline_date": "2026-12-28",
            "target_kline_stocks": 1955,
            "latest_institutional_date": "2026-12-28",
            "target_institutional_stocks": 1791,
        }
        after_partial_kline = {
            **before_stale,
            "latest_valid_kline_date": "2026-12-28",
            "target_kline_stocks": 1081,
        }

        with Session(engine) as db:
            # 1. Mainforce stage failed (Sinotrade stale), but K-line + institutional newly validated -> SAVE checkpoint!
            cp_progressed = evaluate_stage_db_checkpoint(
                db,
                stage="mainforce",
                before_snapshot=before_stale,
                after_snapshot=after_validated_market,
                stage_succeeded=False,
            )
            self.assertTrue(cp_progressed["database_checkpoint_ready"])
            self.assertEqual(cp_progressed["reason"], "validated_market_prerequisite_checkpoint")

            # 2. Mainforce stage failed with unchanged already-validated market prerequisite -> DO NOT re-upload cache!
            cp_unchanged = evaluate_stage_db_checkpoint(
                db,
                stage="mainforce",
                before_snapshot=after_validated_market,
                after_snapshot=after_validated_market,
                stage_succeeded=False,
            )
            self.assertFalse(cp_unchanged["database_checkpoint_ready"])
            self.assertEqual(cp_unchanged["reason"], "market_prerequisite_unchanged")

            # 3. Market-close failed with partial K-lines (1081 < 1861) -> NEVER save!
            cp_partial = evaluate_stage_db_checkpoint(
                db,
                stage="market-close",
                before_snapshot=before_stale,
                after_snapshot=after_partial_kline,
                stage_succeeded=False,
            )
            self.assertFalse(cp_partial["database_checkpoint_ready"])
            self.assertEqual(cp_partial["reason"], "kline_coverage_not_validated")

            # 4. Low-density mainforce rows present -> NEVER save!
            cp_low_density = evaluate_stage_db_checkpoint(
                db,
                stage="mainforce",
                before_snapshot=before_stale,
                after_snapshot={**after_validated_market, "target_mainforce_below_required_stocks": 2},
                stage_succeeded=False,
            )
            self.assertFalse(cp_low_density["database_checkpoint_ready"])
            self.assertEqual(cp_low_density["reason"], "low_density_mainforce_rows_present")

            # 5. Read-only final-validate -> NEVER save!
            cp_readonly = evaluate_stage_db_checkpoint(
                db,
                stage="final-validate",
                before_snapshot=after_validated_market,
                after_snapshot=after_validated_market,
                stage_succeeded=True,
            )
            self.assertFalse(cp_readonly["database_checkpoint_ready"])
            self.assertEqual(cp_readonly["reason"], "read_only_stage")

    def test_write_export_checkpoint_report_validates_progress_strictly(self):
        engine = _make_market_engine()
        preflight = {
            "ok": False,
            "target_date": "2026-12-28",
            "market": {"ok": False},
            "mainforce": {"ok": False},
            "snapshot": {"target_kline_stocks": 0, "target_institutional_stocks": 0, "target_mainforce_stocks": 0},
        }
        freshness_market_ok = {
            "ok": False,
            "target_date": "2026-12-28",
            "market": {"ok": True},
            "mainforce": {"ok": False},
            "snapshot": {
                "target_kline_stocks": 1955,
                "target_institutional_stocks": 1791,
                "target_mainforce_stocks": 0,
                "target_mainforce_below_required_stocks": 0,
            },
        }
        freshness_market_bad = {
            "ok": False,
            "target_date": "2026-12-28",
            "market": {"ok": False},
            "mainforce": {"ok": False},
            "snapshot": {
                "target_kline_stocks": 1081,
                "target_institutional_stocks": 0,
                "target_mainforce_stocks": 0,
                "target_mainforce_below_required_stocks": 0,
            },
        }
        with tempfile.TemporaryDirectory() as tmp, Session(engine) as db:
            p1 = Path(tmp) / "cp1.json"
            r1 = write_export_checkpoint_report(
                db,
                p1,
                refresh_mode="daily",
                status="failed",
                preflight=preflight,
                freshness=freshness_market_ok,
                refresh_result={"aborted_stage": "mainforce_source_probe"},
                error="stale mainforce",
            )
            self.assertTrue(r1["database_checkpoint_ready"])
            self.assertEqual(r1["database_checkpoint_reason"], "validated_market_checkpoint")
            self.assertEqual(json.loads(p1.read_text(encoding="utf-8"))["database_checkpoint_ready"], True)

            p2 = Path(tmp) / "cp2.json"
            r2 = write_export_checkpoint_report(
                db,
                p2,
                refresh_mode="daily",
                status="failed",
                preflight=preflight,
                freshness=freshness_market_bad,
                refresh_result={"aborted_stage": "market_freshness_gate"},
                error="insufficient klines",
            )
            self.assertFalse(r2["database_checkpoint_ready"])
            self.assertEqual(r2["database_checkpoint_reason"], "market_freshness_not_validated")


if __name__ == "__main__":
    unittest.main()
