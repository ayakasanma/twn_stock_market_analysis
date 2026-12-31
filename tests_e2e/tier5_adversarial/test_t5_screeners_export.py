"""Tier 5 Adversarial E2E Tests: ETF NaN Safety, Pattern Determinism, Read-Only Export, Slug Parity, Bulk & Backtest Hardening.

Covers GAP-C1-04, GAP-C1-05, GAP-C1-06, GAP-C1-07/C2-G9, GAP-C1-09, GAP-C1-11 exclusively via public interfaces.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.backtest import backtest_strong_buy
from backend.services.etf_holdings_loader import etf_recommendations
from backend.services.pattern_ranker import compute_pattern_rankings_pit
from backend.services.screening_bulk import (
    bulk_branch_factors,
    bulk_custodian_structure,
    bulk_kd_cross,
    bulk_kline_on_date,
    bulk_price_change_pct,
)
from backend.services.screening_engine import (
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.valuation_engine import evaluate_valuation_pit
from scripts.export_static_api import api_slug_strict
from scripts.export_strategy_research import export_strategy_research
from tests_e2e.helpers.contracts import (
    REPO_ROOT,
    assert_all_finite,
    load_strict_json,
    run_node_eval,
    snapshot_sqlite_hashes,
)
from tests_e2e.helpers.synthetic_db import create_empty_schema_db


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class TestTier5ScreenersAndExportAdversarial(unittest.TestCase):
    def test_t5_c1_04_etf_recommendations_nonfinite_close_no_nan_leak_or_score_inflation(self) -> None:
        """GAP-C1-04: SQLite text 'NaN'/'Infinity'/'N/A' closes must not leak NaN or inflate ETF score via _clamp(nan)."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c1_04_etf_nan.db")
            days = _trading_days(date(2025, 1, 2), 25)
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('0050', 'TW50', 'Yuanta', 0, 1)")
                conn.execute("INSERT INTO etf_basic (etf_id, name, issuer, is_active, is_domestic) VALUES ('0056', 'HighDiv', 'Yuanta', 0, 1)")
                for sid in ("2330", "2317", "2454"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    # Poisoned latest close with SQLite text 'NaN', 'Infinity', 'N/A'
                    c_2330 = "NaN" if idx == len(days) - 1 else 100.0
                    c_2317 = "Infinity" if idx == len(days) - 1 else 100.0
                    c_2454 = "N/A" if idx == len(days) - 1 else 100.0
                    for sid, c_val in (("2330", c_2330), ("2317", c_2317), ("2454", c_2454)):
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,100.0,101.0,99.0,?,1500)",
                            (di, sid, c_val),
                        )
                d_last = days[-1].isoformat()
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0050','2330','2330',40.0,100000)",
                    (d_last,),
                )
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0050','2317','2317',30.0,100000)",
                    (d_last,),
                )
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0050','2454','2454',30.0,100000)",
                    (d_last,),
                )
                # Control ETF with flat 0% valid close for score ceiling comparison
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2881', 'Fubon', 'Fin', 'twse')")
                for d_obj in days:
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,'2881',100.0,101.0,99.0,100.0,1500)",
                        (d_obj.isoformat(),),
                    )
                conn.execute(
                    "INSERT INTO etf_holdings (date,etf_id,stock_id,stock_name,weight_pct,shares) VALUES (?,'0056','2881','2881',100.0,100000)",
                    (d_last,),
                )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    payload = etf_recommendations(db, as_of=days[-1])
            finally:
                eng.dispose()

            assert_all_finite(self, payload, path="etf_recommendations")
            json.dumps(payload, allow_nan=False)
            by_id = {it["etf_id"]: it for it in payload["items"]}
            self.assertEqual(by_id["0050"]["momentum_coverage_pct"], 0.0)
            self.assertIsNone(by_id["0050"]["weighted_return_20d_pct"])
            self.assertFalse(by_id["0050"]["score_breakdown"]["momentum"]["available"])
            self.assertEqual(by_id["0056"]["weighted_return_20d_pct"], 0.0)
            # Score of poisoned 0050 must NOT be inflated above neutral 0%-return 0056!
            self.assertLessEqual(by_id["0050"]["score"], by_id["0056"]["score"])

    def test_t5_c1_05_pattern_rankings_tie_breaking_deterministic_across_universe_permutations(self) -> None:
        """GAP-C1-05: Shuffling identical-OHLCV stocks in universe must produce identical rankings ordered by ascending stock_id."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = create_empty_schema_db(tmp, filename="c1_05_pattern_tie.db")
            days = _trading_days(date(2025, 1, 2), 65)
            with closing(sqlite3.connect(str(db_path))) as conn:
                for sid, nm in (("2330", "A"), ("2317", "B")):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, nm))
                for idx, d_obj in enumerate(days):
                    if idx < 20:
                        c = 120.0 - idx * 1.0
                    elif idx < 30:
                        c = 100.0 + (idx - 20) * 1.2
                    elif idx < 42:
                        c = 112.0 - (idx - 30) * 1.0
                    else:
                        c = 100.0 + (idx - 42) * 1.0
                    for sid in ("2330", "2317"):
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES (?,?,?,?,?,?,2000)",
                            (d_obj.isoformat(), sid, c - 0.5, c + 1.0, c - 1.0, c),
                        )
                conn.commit()

            eng = create_engine(f"sqlite:///{db_path}")
            try:
                with Session(eng) as db:
                    for top_n in (1, 10):
                        r_a = compute_pattern_rankings_pit(
                            db, days[-1], top_n=top_n, min_volume=0, universe=[("2330", "A"), ("2317", "B")]
                        )
                        r_b = compute_pattern_rankings_pit(
                            db, days[-1], top_n=top_n, min_volume=0, universe=[("2317", "B"), ("2330", "A")]
                        )
                        self.assertEqual(r_a, r_b)
                        non_empty_sections = [s for s in r_a["sections"] if s["items"]]
                        self.assertGreater(len(non_empty_sections), 0)
                        for sec in non_empty_sections:
                            self.assertEqual(sec["items"][0]["stock_id"], "2317")
                        non_empty_wr = [w for w in r_a["weighted_rankings"] if w["items"]]
                        self.assertGreater(len(non_empty_wr), 0)
                        for wr in non_empty_wr:
                            self.assertEqual(wr["items"][0]["stock_id"], "2317")
            finally:
                eng.dispose()

    def test_t5_c1_06_export_strategy_research_shm_mutation_guard_and_active_wal(self) -> None:
        """GAP-C1-06: export_strategy_research must catch -shm creation on checkpointed DBs and accurately report open_mode on active WAL."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # Case A: Checkpointed DB -> immutable=1; sneaky -shm creation MUST raise RuntimeError
            db_cp = create_empty_schema_db(tmp_p, filename="cp.db")
            with closing(sqlite3.connect(str(db_cp))) as conn:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')")
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES ('2025-01-02','2330',100,101,99,100,1000)")
                conn.commit()
            shm_cp = db_cp.with_name(f"{db_cp.name}-shm")
            out_a = tmp_p / "out_a"

            def _sneaky_builder(_db, _as_of):
                shm_cp.write_bytes(b"sneaky-shm-mutation")
                return {"status": "ready", "model_version": "open-data-strategy-research-v9", "as_of": "2025-01-02"}

            with self.assertRaisesRegex(RuntimeError, "sidecar|changed"):
                export_strategy_research(
                    db_cp,
                    out_a,
                    min_stock_count=1,
                    payload_builder=_sneaky_builder,
                    payload_validator=lambda _p, _n, _s: {"strategy_lab_status": "ready"},
                )
            summary_a = load_strict_json(out_a / "strategy-research-summary.json")
            self.assertEqual(summary_a["status"], "failed")
            self.assertIs(summary_a["database"]["unchanged"], False)
            self.assertIs(summary_a["database"]["shm_unchanged"], False)
            self.assertIs(summary_a["database"]["has_nonempty_wal"], False)
            self.assertEqual(summary_a["database"]["open_mode"], "mode=ro&immutable=1 + PRAGMA query_only=ON")

            # Case B: Active non-empty WAL with uncommitted-to-main-DB stock 2317 -> reads WAL, leaves DB+WAL unchanged
            db_wal = create_empty_schema_db(tmp_p, filename="active_wal.db")
            with closing(sqlite3.connect(str(db_wal))) as conn:
                conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')")
                conn.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES ('2025-01-02','2330',100,101,99,100,1000)")
                conn.commit()
            conn_w = sqlite3.connect(str(db_wal))
            try:
                conn_w.execute("PRAGMA journal_mode=WAL")
                conn_w.execute("PRAGMA wal_autocheckpoint=0")
                conn_w.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2317', 'HonHai', 'Elec', 'twse')")
                conn_w.execute("INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume) VALUES ('2025-01-02','2317',150,151,149,150,2000)")
                conn_w.commit()
                wal_file = db_wal.with_name(f"{db_wal.name}-wal")
                self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
                before_wal = snapshot_sqlite_hashes(db_wal)
                out_b = tmp_p / "out_b"
                summary_b = export_strategy_research(
                    db_wal,
                    out_b,
                    min_stock_count=2,
                    payload_builder=lambda _db, _a: {"status": "ready", "model_version": "open-data-strategy-research-v9", "as_of": "2025-01-02"},
                    payload_validator=lambda _p, _n, _s: {"strategy_lab_status": "ready"},
                )
                after_wal = snapshot_sqlite_hashes(db_wal)
            finally:
                conn_w.close()
            self.assertEqual(summary_b["status"], "passed")
            self.assertEqual(summary_b["universe"]["stock_count"], 2)
            self.assertIs(summary_b["database"]["unchanged"], True)
            self.assertIs(summary_b["database"]["has_nonempty_wal"], True)
            self.assertIs(summary_b["database"]["wal_unchanged"], True)
            self.assertEqual(summary_b["database"]["open_mode"], "mode=ro + PRAGMA query_only=ON")
            self.assertEqual(before_wal["db"], after_wal["db"])
            self.assertEqual(before_wal["wal"], after_wal["wal"])

    def test_t5_c1_07_c2_g9_api_slug_strict_and_js_static_api_slug_adversarial_parity(self) -> None:
        """GAP-C1-07/C2-G9: Python api_slug_strict and JS staticApiSlug must match 100% on canonical and adversarial URLs."""
        test_urls = [
            "/api/health",
            "/api/market/strategy-lab",
            "/api/stocks/8358/kline?limit=360&tf=D",
            "/api/stocks/8358/analysis",
            "/api/screen/foo__bar",
            "/api/strategy__lab",
            "/api/foo_/bar",
            "/api/foo_?x=1",
            "https://example.com",
            "HTTPS://example.com/api/health",
            "HTTP://example.com/api/a",
            "https://twn-stock-market-analysis.pages.dev/api/market/strategy-lab",
            "/api/valuation?tier=特價",
            "/api/themes/stocks?q=半導體&limit=300",
            "/api/theme/半導體",
            "///api//health///",
            "/",
            "",
            None,
        ]
        js_path = (REPO_ROOT / "frontend" / "src" / "stores" / "apiCache.js").as_uri()
        js_code = (
            f"import {{ staticApiSlug }} from {json.dumps(js_path)};\n"
            f"const urls = {json.dumps(test_urls)};\n"
            "console.log(JSON.stringify(urls.map((u) => staticApiSlug(u))));\n"
        )
        proc = run_node_eval(js_code)
        self.assertEqual(proc.returncode, 0, msg=f"Node stderr:\n{proc.stderr}")
        js_slugs = json.loads(proc.stdout.strip())
        py_slugs = [api_slug_strict(u) for u in test_urls]
        self.assertEqual(py_slugs, js_slugs)
        ascii_safe = re.compile(r"^[0-9A-Za-z._-]+$")
        for url, slug in zip(test_urls, py_slugs):
            self.assertTrue(ascii_safe.fullmatch(slug), f"Non-ASCII/unsafe slug {slug!r} for {url!r}")
            self.assertNotIn("__", slug, f"Uncollapsed underscore in slug {slug!r} for {url!r}")

    def test_t5_c1_09_screening_bulk_close_only_placeholder_minimal_schema_and_infinity(self) -> None:
        """GAP-C1-09: Full schemas exclude NULL/0 OHLC placeholders, minimal schemas stay compatible, and 'Infinity' never raises OverflowError."""
        with tempfile.TemporaryDirectory() as tmp:
            # Part A + C: Full schema with close-only placeholders + 'Infinity' in people/volume
            db_full = create_empty_schema_db(tmp, filename="c1_09_full.db")
            days = _trading_days(date(2025, 1, 2), 15)
            with closing(sqlite3.connect(str(db_full))) as conn:
                for sid in ("2330", "2317", "2454", "2881"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                for idx, d_obj in enumerate(days):
                    di = d_obj.isoformat()
                    k_val = 65.0 if idx == len(days) - 1 else 45.0
                    d_val = 55.0
                    # 2330: valid OHLCV
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,'2330',100,102,99,?,2500,?,?)",
                        (di, 100.0 + idx, k_val, d_val),
                    )
                    # 2317: close-only placeholder (open=NULL, high=NULL, low=NULL)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,'2317',NULL,NULL,NULL,?,2500,?,?)",
                        (di, 100.0 + idx, k_val, d_val),
                    )
                    # 2454: zero-OHLC placeholder (open=0, high=0, low=0)
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,'2454',0,0,0,?,2500,?,?)",
                        (di, 100.0 + idx, k_val, d_val),
                    )
                    # 2881: SQLite text 'Infinity' volume + daily_chip
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) VALUES (?,'2881',100,101,99,100,'Infinity',50,50)",
                        (di,),
                    )
                    for sid in ("2330", "2317", "2454"):
                        conn.execute(
                            "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Foreign_Investor',2500000,0)",
                            (di, sid),
                        )
                        conn.execute(
                            "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,?,'Investment_Trust',1500000,0)",
                            (di, sid),
                        )
                d_last = days[-1].isoformat()
                conn.execute(
                    "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) VALUES (?,'2881','1020','B1',100,500,10)",
                    (d_last,),
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,'2881','1','Infinity',10.0,1000)",
                    (days[-3].isoformat(),),
                )
                conn.execute(
                    "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) VALUES (?,'2881','1','Infinity',12.0,1200)",
                    (days[-2].isoformat(),),
                )
                conn.commit()

            eng_full = create_engine(f"sqlite:///{db_full}")
            try:
                with Session(eng_full) as db:
                    d_as_of = days[-1]
                    kdf = bulk_kline_on_date(db, d_as_of)
                    self.assertEqual(kdf["stock_id"].tolist(), ["2330"])
                    chg = bulk_price_change_pct(db, d_as_of, lookback=5)
                    self.assertEqual(set(chg.keys()), {"2330"})
                    kd = bulk_kd_cross(db, d_as_of)
                    self.assertEqual(set(kd.keys()), {"2330"})
                    self.assertEqual(kd["2330"], "golden")

                    rs = screening_rising_storm(db, d_as_of, min_volume=1000)
                    hr = screening_high_risk(db, d_as_of, min_volume=1000)
                    sf = screening_seven_factors(db, d_as_of, min_volume=1000)
                    for rows_out in (rs, hr, sf):
                        sids_out = {r["stock_id"] for r in rows_out}
                        self.assertNotIn("2317", sids_out)
                        self.assertNotIn("2454", sids_out)
                        self.assertNotIn("2881", sids_out)

                    bf = bulk_branch_factors(db, d_as_of)
                    cs = bulk_custodian_structure(db, d_as_of, strict_pit=True)
                    assert_all_finite(self, bf, path="bulk_branch_factors")
                    assert_all_finite(self, cs, path="bulk_custodian_structure")
                    self.assertEqual(bf["2881"]["market_volume"], 0)
                    self.assertEqual(cs["2881"]["small_people"], 0)
            finally:
                eng_full.dispose()

            # Part B: Minimal kline_technical schema without open/high/low columns stays 100% compatible
            db_min = Path(tmp) / "c1_09_minimal.db"
            with closing(sqlite3.connect(str(db_min))) as conn:
                conn.execute(
                    "CREATE TABLE kline_technical (stock_id TEXT, date TEXT, close REAL, volume REAL, kd_k REAL, kd_d REAL)"
                )
                conn.execute("INSERT INTO kline_technical VALUES ('2330','2025-01-02',100.0,1500,40.0,50.0)")
                conn.execute("INSERT INTO kline_technical VALUES ('2330','2025-01-03',105.0,1600,60.0,50.0)")
                conn.commit()
            eng_min = create_engine(f"sqlite:///{db_min}")
            try:
                with Session(eng_min) as db:
                    k_min = bulk_kline_on_date(db, date(2025, 1, 3))
                    self.assertEqual(k_min["stock_id"].tolist(), ["2330"])
                    self.assertAlmostEqual(bulk_price_change_pct(db, date(2025, 1, 3), 5)["2330"], 5.0, places=6)
                    self.assertEqual(bulk_kd_cross(db, date(2025, 1, 3))["2330"], "golden")
            finally:
                eng_min.dispose()

    def test_t5_c1_11_sqlite_text_affinity_and_backtest_prev_row_discontinuity_quarantine(self) -> None:
        """GAP-C1-11: SQLite text 'N/A'/'Infinity' degrades without ValueError and malformed prev_row is quarantined in backtest_strong_buy."""
        with tempfile.TemporaryDirectory() as tmp:
            # Part A: SQLite text affinity in valuation_engine & screening_triple_confirmation
            db_txt = create_empty_schema_db(tmp, filename="c1_11_text.db")
            days = _trading_days(date(2025, 1, 2), 25)
            with closing(sqlite3.connect(str(db_txt))) as conn:
                for sid in ("2330", "2317"):
                    conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES (?, ?, 'Semi', 'twse')", (sid, sid))
                for d_obj in days:
                    di = d_obj.isoformat()
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct) "
                        "VALUES (?,'2330',100,101,99,'N/A',2000,100,0.5)",
                        (di,),
                    )
                    conn.execute(
                        "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,ma20,ma20_slope_pct) "
                        "VALUES (?,'2317',100,101,99,100,2000,98,0.5)",
                        (di,),
                    )
                conn.execute(
                    "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) VALUES ('2024-12-01','2317','N/A',2024,12,'N/A')"
                )
                conn.execute(
                    "INSERT INTO monthly_revenue (date,stock_id,revenue,revenue_year,revenue_month,yoy_pct) VALUES ('2024-11-01','2317','Infinity',2024,11,'Infinity')"
                )
                conn.execute(
                    "INSERT INTO quarterly_eps (date,stock_id,eps_basic,eps_diluted,source,year,quarter) VALUES ('2024-09-30','2317','N/A','Infinity','t',2024,3)"
                )
                conn.commit()
            eng_txt = create_engine(f"sqlite:///{db_txt}")
            try:
                with Session(eng_txt) as db:
                    val = evaluate_valuation_pit(db, days[-1])
                    self.assertIsInstance(val, dict)
                    tc_pit = screening_triple_confirmation(db, as_of=days[-1], pit_strict=True)
                    tc_leg = screening_triple_confirmation(db, as_of=days[-1], pit_strict=False)
                    self.assertIsInstance(tc_pit, list)
                    self.assertIsInstance(tc_leg, list)
            finally:
                eng_txt.dispose()

            # Part B: backtest_strong_buy(execution_mode='next_open') quarantines malformed prev_row (open=NULL, close='NaN')
            for case_name, prior_valid_d, bad_prev_bar in (
                ("standalone_bad_prev", date(2025, 5, 13), True),
                ("gap20_with_bad_prev", date(2025, 4, 22), True),
                ("clean_prev_control", date(2025, 5, 13), False),
            ):
                with self.subTest(case=case_name):
                    db_bt = create_empty_schema_db(tmp, filename=f"c1_11_bt_{case_name}.db")
                    # Signal on 2025-05-15, entry 2025-05-16, exit 2025-05-19 (hold_days=2)
                    sig_d = date(2025, 5, 15)
                    prev_d = date(2025, 5, 14)
                    entry_d = date(2025, 5, 16)
                    exit_d = date(2025, 5, 19)
                    with closing(sqlite3.connect(str(db_bt))) as conn:
                        conn.execute("INSERT INTO stock_basic (stock_id, name, industry, type) VALUES ('2330', 'TSMC', 'Semi', 'twse')")
                        # Prior valid bar with kd_k <= kd_d so KD golden cross triggers on sig_d (count_bull=5 -> strong_buy)
                        conn.execute(
                            "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                            "VALUES (?,'2330',98,99,97,98,2000,40,50)",
                            (prior_valid_d.isoformat(),),
                        )
                        if bad_prev_bar:
                            # Malformed prev_row right before signal date
                            conn.execute(
                                "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                                "VALUES (?,'2330',NULL,NULL,NULL,'NaN',2000,40,50)",
                                (prev_d.isoformat(),),
                            )
                        else:
                            conn.execute(
                                "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                                "VALUES (?,'2330',99,100,98,99,2000,45,50)",
                                (prev_d.isoformat(),),
                            )
                        # Valid signal, entry, exit bars
                        for d_o, c_v, kk, kd in (
                            (sig_d, 100.0, 65.0, 50.0),
                            (entry_d, 101.0, 68.0, 55.0),
                            (exit_d, 105.0, 70.0, 58.0),
                        ):
                            conn.execute(
                                "INSERT INTO kline_technical (date,stock_id,open,high,low,close,volume,kd_k,kd_d) "
                                "VALUES (?,'2330',?,?,?,?,2500,?,?)",
                                (d_o.isoformat(), c_v, c_v + 1.0, c_v - 1.0, c_v, kk, kd),
                            )
                        # Seed institutional & chip days so f1+f2+f3+f4+f7 == 5 -> strong_buy on sig_d
                        flow_days = _trading_days(date(2025, 5, 1), 11)
                        for fd in flow_days:
                            if fd <= sig_d:
                                conn.execute(
                                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'2330','Foreign_Investor',3000000,0)",
                                    (fd.isoformat(),),
                                )
                                conn.execute(
                                    "INSERT INTO institutional_daily (date,stock_id,name,buy,sell) VALUES (?,'2330','Investment_Trust',2000000,0)",
                                    (fd.isoformat(),),
                                )
                                conn.execute(
                                    "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) "
                                    "VALUES (?,'2330','1020','B1',100,800,10)",
                                    (fd.isoformat(),),
                                )
                                conn.execute(
                                    "INSERT INTO daily_chip (date,stock_id,securities_trader_id,securities_trader,price,buy,sell) "
                                    "VALUES (?,'2330','1021','B2',100,0,100)",
                                    (fd.isoformat(),),
                                )
                        conn.execute(
                            "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                            "VALUES ('2025-05-02','2330','17',10000,100,100000)"
                        )
                        conn.execute(
                            "INSERT INTO custodian_shareholders (date,stock_id,holding_shares_level,people,percent,unit) "
                            "VALUES ('2025-05-09','2330','17',9000,100,100000)"
                        )
                        conn.commit()
                    eng_bt = create_engine(f"sqlite:///{db_bt}")
                    try:
                        with Session(eng_bt) as db:
                            skipped: dict[str, int] = {}
                            trades = backtest_strong_buy(
                                db,
                                sig_d,
                                exit_d,
                                hold_days=2,
                                min_volume=1000,
                                execution_mode="next_open",
                                apply_costs=True,
                                skipped_out=skipped,
                            )
                    finally:
                        eng_bt.dispose()
                    if bad_prev_bar:
                        self.assertEqual(trades, [])
                        self.assertGreaterEqual(skipped.get("discontinuity_quarantine", 0), 1)
                    else:
                        self.assertEqual(len(trades), 1)
                        self.assertEqual(skipped.get("discontinuity_quarantine", 0), 0)


if __name__ == "__main__":
    unittest.main()
